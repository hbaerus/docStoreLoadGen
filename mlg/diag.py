"""Client-side error log for diagnosis: one JSON line per failed operation and per failed driver command,
written to reports/diag/errors-<UTC date>.jsonl. On disk only - nothing here is printed or shown in the UI.

OFF by default. On with MLG_DIAG=1 at run time (.env), or baked into the image with
MLG_DIAG=1 ./mlg.sh build. Not documented on purpose.

Why it exists (2026-10-06, not pursued further): under load, pymongo in load-balanced mode (the only mode
the ADB MongoDB API accepts) occasionally lets two threads use the same connection. Seen ~2 times per
~5 million operations, both in the background and in scenarios, no effect on the demo:
* pymongo 4.18.2: ProtocolError "Got response id X but expected Y". One logged event showed thread A
  receiving the reply header of thread B's request (X = B's request id) and thread B then reading the
  next 16 bytes - the start of that reply's BSON body ("\x00\x01ok" = 1802436864) - as its header.
  The same 1802436864 appeared in two unrelated runs: one reply stream read by two threads.
* pymongo 4.8.0 (before the async rework): RuntimeError "concurrent poll() invocation" and ValueError
  "file descriptor cannot be a negative integer (-1)" - the same thing seen from the socket layer.
* Once, earlier: a worker process died with "double free or corruption (out)" (native memory) - likely
  the same cause (two threads on one TLS connection).
Not a recent driver regression (both versions). Untested lead: in load-balanced mode pymongo pins a
connection to a cursor until the cursor is exhausted or killed; if the API returns a non-zero cursor id
for small finds (find_one, find().limit(n)), cursor cleanup could race with a new checkout.
Next steps if it ever matters: reproduce with MLG_DIAG=1, a minimal pymongo script (threads + finds with
limit, loadBalanced=true) against ADB, then a report to the pymongo maintainers. Driver version for tests:
MLG_PYMONGO=<version> ./mlg.sh build (default: the pin in requirements.txt).

Two record kinds:
* "op"      - from the workload worker: run label (background / scenario stream), operation, exception
              type and full message, latency, error code and labels if the server sent them.
* "command" - from pymongo's command monitoring: the wire-level view of the same failure - request id,
              server address, server-side connection id, service id (load-balanced mode), duration.
For a ProtocolError ("Got response id X but expected Y") both ids are also stored as numbers.

Command monitoring costs ~30 us of client CPU per operation (pymongo builds an event for every command,
measured against a local test server), i.e. a few percent of the ~500 us budget per operation - one more
reason it is off by default. With MLG_DIAG=1, MLG_DIAG_COMMANDS=0 keeps only the "op" records.

Logging must never disturb the workload: every write swallows its own errors, and each process stops
after MAX_RECORDS lines (a scenario that fails on every call would otherwise fill the disk).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading

import pymongo
from pymongo import monitoring

ENABLED = os.environ.get("MLG_DIAG", "0") == "1"
DIAG_DIR = os.path.join(os.environ.get("MLG_REPORTS", "reports"), "diag")
MAX_RECORDS = 5000
_RESPONSE_ID = re.compile(r"Got response id (-?\d+) but expected (-?\d+)")

_lock = threading.Lock()
_written = 0


def _ids(msg: str) -> dict:
    m = _RESPONSE_ID.search(msg or "")
    return {"response_to": int(m.group(1)), "expected_request_id": int(m.group(2))} if m else {}


def log(kind: str, **fields) -> None:
    global _written
    now = dt.datetime.now(dt.timezone.utc)
    rec = {"ts_utc": now.isoformat(timespec="milliseconds"), "pid": os.getpid(),
           "thread": threading.current_thread().name, "driver": pymongo.version, "kind": kind, **fields}
    try:
        line = json.dumps(rec, default=str) + "\n"
        with _lock:
            if _written >= MAX_RECORDS:
                return
            _written += 1
            os.makedirs(DIAG_DIR, exist_ok=True)
            # one write() per line in append mode: lines of concurrent processes do not interleave
            fd = os.open(os.path.join(DIAG_DIR, f"errors-{now:%Y%m%d}.jsonl"),
                         os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, line.encode())
            finally:
                os.close(fd)
    except Exception:  # noqa: BLE001 - diagnostics must never break the run
        pass


def op_failed(label: str, op: str, exc: BaseException, ms: float) -> None:
    if not ENABLED:
        return
    msg = str(exc)
    log("op", label=label, op=op, errtype=f"{type(exc).__module__}.{type(exc).__name__}",
        errmsg=msg[:2000], ms=round(ms, 2), code=getattr(exc, "code", None),
        error_labels=sorted(getattr(exc, "_error_labels", None) or []), **_ids(msg))


class FailureListener(monitoring.CommandListener):
    """Logs failed commands only; started/succeeded do nothing."""

    def started(self, event: monitoring.CommandStartedEvent) -> None:
        pass

    def succeeded(self, event: monitoring.CommandSucceededEvent) -> None:
        pass

    def failed(self, event: monitoring.CommandFailedEvent) -> None:
        try:
            f = dict(event.failure or {})
            msg = str(f.get("errmsg", ""))
            log("command", command=event.command_name, database=event.database_name,
                request_id=event.request_id, operation_id=event.operation_id,
                address=":".join(map(str, event.connection_id)) if event.connection_id else None,
                server_connection_id=event.server_connection_id,
                service_id=event.service_id, duration_ms=round(event.duration_micros / 1000, 2),
                errtype=f.get("errtype"), code=f.get("code"), code_name=f.get("codeName"),
                errmsg=msg[:2000], **_ids(msg))
        except Exception:  # noqa: BLE001
            pass


def listeners() -> list:
    if not ENABLED or os.environ.get("MLG_DIAG_COMMANDS", "1") == "0":
        return []
    return [FailureListener()]
