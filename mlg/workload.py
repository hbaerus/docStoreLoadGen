"""Weighted-mix workload runner (threads) with live and final statistics.

The background workload is the healthy OLTP mix on `orders`; the problem scenarios
(scenarios.py) plug in additional mixes through the same runner.
"""
from __future__ import annotations

import bisect
import datetime as dt
import json
import math
import multiprocessing as mp
import queue as _queue
import signal
import os
import random
import re
import statistics
import threading
import time
import zlib
from dataclasses import dataclass, field
from typing import Callable

from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import PyMongoError

from . import datagen, diag

INSERT_RING = 1000          # new orders kept per worker; the oldest is archived (deleted) first
INSERT_BAND_BASE = 1_000_000_000   # inserted _ids live far above the seeded range
INSERT_BAND = 10_000_000           # id band per runner label

STATUS_NEXT = {"OPEN": "SHIPPED", "SHIPPED": "CLOSED", "CLOSED": "CLOSED", "CANCELLED": "CANCELLED"}


@dataclass
class Ctx:
    """Per-worker context handed to every operation."""
    db: Database
    rng: random.Random
    worker: int
    workers: int
    seeded_docs: int
    insert_base: int
    seed: int
    inserted: int = 0
    marker: str | None = None   # tag for the SQL text (scenario streams): /*+ ... <marker> */

    def h(self) -> dict:
        """hint kwargs that put the marker into the generated SQL (an unknown hint word: ignored by
        the optimizer, visible in SQL text, AWR and SQL Monitor). Empty for the background."""
        return {"hint": {"$native": self.marker}} if self.marker else {}

    def any_order_id(self) -> int:
        return self.rng.randint(1, self.seeded_docs)

    def customer(self) -> str:
        # same skew as the generator: heavy customers get most traffic
        return f"C{int(datagen.N_CUSTOMERS * self.rng.random() ** 2):06d}"

    def next_insert_id(self) -> int:
        """Ids cycle through a ring of INSERT_RING slots per worker, so `orders` reaches a steady
        size instead of growing for as long as the workload runs."""
        self.inserted += 1
        return self.insert_base + self.worker + 1 + ((self.inserted - 1) % INSERT_RING) * self.workers


Op = Callable[[Ctx], None]


# --- healthy OLTP operations on `orders` (every access path is indexed) ------------

def op_get_order(c: Ctx) -> None:
    c.db.orders.find_one({"_id": c.any_order_id()}, **c.h())


def op_customer_recent(c: Ctx) -> None:
    list(c.db.orders.find({"customerId": c.customer()}, **c.h()).sort("orderDate", -1).limit(10))


def op_get_by_order_no(c: Ctx) -> None:
    c.db.orders.find_one({"orderNo": f"O{c.any_order_id():010d}"}, **c.h())


def op_advance_status(c: Ctx) -> None:
    oid = c.any_order_id()
    doc = c.db.orders.find_one({"_id": oid}, {"status": 1}, **c.h())
    if doc:
        c.db.orders.update_one({"_id": oid}, {"$set": {"status": STATUS_NEXT[doc["status"]]},
                                              "$currentDate": {"updatedAt": True}}, **c.h())


def op_new_order(c: Ctx) -> None:
    """Insert a new order; once the worker's ring is full, archive (delete) the order in that slot first."""
    oid = c.next_insert_id()
    if c.inserted > INSERT_RING:
        c.db.orders.delete_one({"_id": oid}, **c.h())
    doc = datagen.order(c.seed, (oid - 1) % c.seeded_docs)  # content from the seeded range
    doc["_id"], doc["orderNo"], doc["status"] = oid, f"O{oid:010d}", "OPEN"
    doc["orderDate"] = dt.datetime.now(dt.timezone.utc)
    c.db.orders.insert_one(doc)


def op_customer_history(c: Ctx) -> None:
    """Order-history page: per-status totals for one customer (indexed $match + $group, ~1-2 ms DB)."""
    list(c.db.orders.aggregate([{"$match": {"customerId": c.customer()}},
                                {"$group": {"_id": "$status", "orders": {"$sum": 1}, "revenue": {"$sum": "$total"}}}],
                               **c.h()))


def op_add_item(c: Ctx) -> None:
    price = round(5 + c.rng.randrange(500) * 0.37, 2)
    c.db.orders.find_one_and_update(
        {"_id": c.any_order_id()},
        {"$push": {"items": {"sku": f"SKU{c.rng.randrange(datagen.N_SKUS):05d}", "qty": 1, "price": price}},
         "$inc": {"total": price}},
        projection={"_id": 1}, return_document=ReturnDocument.AFTER, **c.h())


# Background intensity presets, scaled by the database's cpu_count (1 ECPU = 0.5 cpu_count on ADB).
# Measured at ~10 ms client RTT with the DB otherwise idle; CPU = time-model (v$con_sysmetric),
# PH = what Performance Hub shows (ASH-sampled AAS, undersamples sub-ms calls):
#   cpu_count 2 (4 ECPU): 1,000/s per CPU = 2,000 ops/s -> ~0.9 CPU (44%), PH ~0.55
#   cpu_count 4 (8 ECPU): 1,000/s per CPU = 4,000 ops/s -> ~1.7 CPU (43%), PH ~1.4
#                          1,250/s per CPU = 5,000 ops/s -> ~2.2 CPU (54%), PH ~1.8
# normal leaves room for the scenarios on top; high is a thick band with less headroom.
INTENSITY = {"low": 700, "normal": 1000, "high": 1250}   # ops/s per CPU
# Always Free (cpu_count 2): at most 30 simultaneous database sessions (documented limit), and the
# client latency (~12 ms) makes concurrency = workers. Measured: 16 workers reach ~870 ops/s
# (ASH ~0.6: CPU + log file sync), 32 workers ~1,450 ops/s; 48 workers exceed the
# session limit and fail. The background leaves room for the scenario streams (total <= ~30 workers).
# normal measured: 800/s target, 16 workers -> ~800 ops/s, CPU ~0.45, ASH ~0.6-1.0 (CPU + log file sync).
# low / high: not measured separately (same latency bound: ~50 ops/s per worker).
FREE_INTENSITY = {"low": (550, 12), "normal": (800, 16), "high": (1000, 20)}   # (ops/s, workers)
PROC_RATE = 2000      # ops/s one Python process drives comfortably (GIL-bound near ~3,000)
WORKERS_PER_1000 = 24  # ~12 ms per op at the client -> ~80 ops/s per worker, with margin
# A paced worker does at most one operation per round trip, so the presets only hold close to the database.
# The kit does not add workers for distant databases (hundreds of sessions break the database's session
# limits - measured: 400 workers at 115 ms -> ORA-03113 / ORA-12523); it measures the latency and warns.
CALIBRATED_LATENCY_MS = 30   # presets and scenarios were measured at ~10-12 ms client latency
SHORTFALL_MIN_RATE = 20  # ops/s: below that, 15 s windows are too coarse to judge a shortfall
# While scenario streams run, they refresh this file in reports/ every SCENARIO_BEAT_S. The background's
# below-target warning stays quiet while it is fresh: a scenario that slows the database is the point of the
# demo, not a problem. reports/ is shared by the UI's jobs and by separate ./mlg.sh runs (bind mount); a
# file left behind by a killed scenario goes stale after SCENARIO_FRESH_S.
SCENARIO_MARKER = os.path.join("reports", ".scenario-active")
SCENARIO_BEAT_S, SCENARIO_FRESH_S = 15, 45


def scenario_active() -> bool:
    try:
        return time.time() - os.path.getmtime(SCENARIO_MARKER) < SCENARIO_FRESH_S
    except OSError:
        return False


class ScenarioBeat:
    """Context manager for the duration of scenario streams: keeps SCENARIO_MARKER fresh, removes it at the end."""

    def __enter__(self) -> "ScenarioBeat":
        self._stop = threading.Event()
        self._touch()
        threading.Thread(target=self._beat, daemon=True).start()
        return self

    def _touch(self) -> None:
        try:
            os.makedirs(os.path.dirname(SCENARIO_MARKER), exist_ok=True)
            with open(SCENARIO_MARKER, "w") as f:
                f.write(f"{os.getpid()}\n")
        except OSError:
            pass                                  # best effort: worst case the background warns

    def _beat(self) -> None:
        while not self._stop.wait(SCENARIO_BEAT_S):
            self._touch()

    def __exit__(self, *exc) -> None:
        self._stop.set()
        try:
            os.remove(SCENARIO_MARKER)
        except OSError:
            pass

MIXES: dict[str, list[tuple[str, int, Op]]] = {
    "oltp": [
        ("get_order", 30, op_get_order),
        ("customer_recent", 25, op_customer_recent),
        ("customer_history", 5, op_customer_history),
        ("get_by_order_no", 10, op_get_by_order_no),
        ("advance_status", 15, op_advance_status),
        ("new_order", 10, op_new_order),
        ("add_item", 5, op_add_item),
    ],
}


def db_size(db: Database) -> tuple[int, bool]:
    """(cpu_count, Always Free?) of the database (via $sql). Raises if it cannot be read."""
    from .config import SIZE_SQL, is_free
    r = list(db.aggregate([{"$sql": SIZE_SQL}]))[0]
    return max(1, int(r["CPUS"])), is_free(r.get("INST"))


def db_cpu_count(db: Database) -> int:
    return db_size(db)[0]


def require_supported_size(db: Database) -> tuple[int, bool]:
    """(cpu_count, free), or SystemExit if the database is not one of the supported sizes
    (4 or 8 ECPU, or Always Free): the presets and scenarios were measured on exactly these."""
    from .config import ecpu_check
    try:
        cpus, free = db_size(db)
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"ERROR: cannot read the database's cpu_count ({str(e)[:200]}) - "
                         "run setup (diagnostics grants) and doctor") from None
    ok, msg = ecpu_check(cpus, "f" if free else None)
    if not ok:
        raise SystemExit(f"ERROR: database size {msg}")
    return cpus, free


def procs_for(rate: float) -> int:
    return max(1, math.ceil(rate / PROC_RATE)) if rate > 0 else 1


def measure_latency(db: Database, n: int = 15) -> float | None:
    """Median client round trip in ms of a cheap indexed read through the MongoDB API (network + ORDS +
    database), after 3 warm-up calls. None if it cannot be measured."""
    try:
        for _ in range(3):
            db.orders.find_one({"_id": 1}, {"_id": 1})
        xs = []
        for _ in range(n):
            t = time.perf_counter()
            db.orders.find_one({"_id": 1}, {"_id": 1})
            xs.append((time.perf_counter() - t) * 1000)
        return statistics.median(xs)
    except Exception:  # noqa: BLE001 - informational only
        return None


def background_params(intensity: str, workers: int | None, rate: float | None,
                      cpus: int = 2, free: bool = False) -> tuple[int, float]:
    """Preset x cpu_count -> (total workers, total rate); Always Free: its own fixed presets.
    Explicit values and MLG_WORKERS / MLG_RATE override the preset."""
    if free:
        fr, fw = FREE_INTENSITY.get(intensity, FREE_INTENSITY["normal"])
        r = rate if rate is not None else float(os.environ.get("MLG_RATE") or fr)
        return workers or int(os.environ.get("MLG_WORKERS") or fw), r
    per_cpu = INTENSITY.get(intensity, INTENSITY["normal"])
    r = rate if rate is not None else float(os.environ.get("MLG_RATE") or per_cpu * cpus)
    w = workers or int(os.environ.get("MLG_WORKERS") or max(16, math.ceil(r / 1000 * WORKERS_PER_1000)))
    return w, r


def latency_note(latency_ms: float | None, workers: int = 0, rate: float = 0.0) -> str:
    """Console lines: the measured client latency and, if it is far above the calibration, what that costs."""
    if latency_ms is None:
        return "client latency: not measured"
    s = f"client latency to the MongoDB API: {latency_ms:.0f} ms (median of 15 round trips)"
    if latency_ms <= CALIBRATED_LATENCY_MS:
        return s
    s += (f"\nWARN  the kit was measured at ~10 ms client latency; at {latency_ms:.0f} ms the workload and "
          "scenarios are weaker than described in RUNBOOK.md")
    reach = workers / (latency_ms / 1000)
    if rate and reach < 0.9 * rate:
        s += f" - {workers} workers reach at most ~{reach:,.0f}/s of the {rate:,.0f}/s target"
    return s + ". Use a database in a region close to this client"


class Shortfall:
    """Warns once when a paced run stays below 80% of its target for 30 s, with the likely cause."""

    def __init__(self, label: str, rate: float, workers: int, enabled: bool = True) -> None:
        self.label, self.rate, self.workers = label, rate, workers
        self.low_s, self.best_p50, self.done = 0.0, None, not enabled or rate < SHORTFALL_MIN_RATE
        self.errors = 0                       # failed operations during the current shortfall

    def window(self, ops_s: float, p50: float, secs: float, errors: int = 0) -> None:
        if self.done:
            return
        if scenario_active():                    # scenario running: its effect on the background is intended
            self.low_s, self.errors = 0.0, 0
            return
        if p50:
            self.best_p50 = p50 if self.best_p50 is None else min(self.best_p50, p50)
        if ops_s >= 0.8 * self.rate:
            self.low_s, self.errors = 0.0, 0
            return
        self.low_s += secs
        self.errors += errors
        if self.low_s < 30:
            return
        self.done = True
        reach = self.workers / (p50 / 1000) if p50 else 0.0
        if self.errors:
            why = f"{self.errors} failed operations in that time - the database refuses or drops requests (see last error)"
        elif self.best_p50 and p50 > 2 * self.best_p50:
            why = (f"the database answers slower than at the start (p50 {p50:.0f} ms, was {self.best_p50:.0f} ms) "
                   "- a busy database (scenario D, other load)")
        elif p50 and reach < 0.9 * self.rate:
            why = (f"latency-bound: {self.workers} workers at p50 {p50:.0f} ms reach ~{reach:,.0f}/s - use a database "
                   "in a region close to this client")
        else:
            why = ("client-side limit - check the client's CPUs (macOS: podman machine inspect; Linux: nproc) "
                   "and errors above")
        print(f"  WARN [{self.label}] {ops_s:.0f} ops/s, below 80% of the {self.rate:,.0f}/s target for "
              f"{self.low_s:.0f} s: {why}", flush=True)


# --- statistics ---------------------------------------------------------------------

@dataclass
class OpStats:
    n: int = 0
    errors: int = 0
    lat_ms: list[float] = field(default_factory=list)   # sampled window
    total_ms: float = 0.0

    def add(self, ms: float) -> None:
        self.n += 1
        self.total_ms += ms
        if len(self.lat_ms) < 20000:
            self.lat_ms.append(ms)


class Stats:
    def __init__(self, names: list[str]) -> None:
        self.lock = threading.Lock()
        self.window = {n: OpStats() for n in names}
        self.total = {n: OpStats() for n in names}
        self.last_error: str | None = None

    def record(self, name: str, ms: float | None, err: str | None = None) -> None:
        with self.lock:
            for s in (self.window[name], self.total[name]):
                if err is None:
                    s.add(ms)  # type: ignore[arg-type]
                else:
                    s.errors += 1
            if err:
                self.last_error = err

    def swap_window(self) -> dict[str, OpStats]:
        with self.lock:
            w, self.window = self.window, {n: OpStats() for n in self.window}
        return w


def _pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p / 100 * len(xs)))]


def parse_duration(s: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", s.strip())
    if not m:
        raise ValueError(f"bad duration {s!r} (use e.g. 90s, 10m, 1h)")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]


# --- runner -------------------------------------------------------------------------

REPORT_EVERY = 15.0   # seconds between progress lines of every job (background, scenarios, timelines)


def run(db: Database | None, mix: str | list, workers: int, duration_s: float, think_ms: float,
        rate: float, seed: int, seeded_docs: int, report_every: float | None = None,
        label: str = "run", reports_dir: str = "reports",
        stop_event=None, write_summary: bool = True, procs: int | None = None,
        marker: str | None = None, warn_shortfall: bool = True) -> dict:
    """Run a weighted mix. `mix` is a MIXES key or a list of (name, weight, op).
    `stop_event` (optional) ends the run early from another thread.
    `warn_shortfall=False` drops the below-target warning (scenario streams: they ramp up for longer
    than the warning's 30 s, and their rate is not the point - the background's is).
    `procs` > 1 spreads workers and rate over that many processes (one Python process
    is GIL-bound at ~3,000 ops/s); default: enough processes for `rate`."""
    report_every = report_every or REPORT_EVERY
    procs = procs or procs_for(rate)
    procs = max(1, min(procs, workers))
    started = time.time()
    names = [n for n, _, _ in (MIXES[mix] if isinstance(mix, str) else mix)]
    mixname = mix if isinstance(mix, str) else label
    print(f"[{label}] mix={mixname} workers={workers} duration={duration_s:.0f}s think_ms={think_ms} "
          f"rate={rate or 'unlimited'}" + (f" processes={procs}" if procs > 1 else "") + "  (Ctrl-C to stop)",
          flush=True)
    if procs == 1:
        totals, elapsed = _run_local(db, mix, workers, duration_s, think_ms, rate, seed, seeded_docs,
                                     report_every, label, stop_event, marker=marker, warn_shortfall=warn_shortfall)
    else:
        totals, elapsed = _run_multi(mix, workers, duration_s, think_ms, rate, seed, seeded_docs,
                                     report_every, label, stop_event, procs, marker, warn_shortfall)
    return _summarize(totals, names, elapsed, started, label, mixname, workers, think_ms, rate, seed,
                      reports_dir, write_summary)


def _run_local(db, mix, workers, duration_s, think_ms, rate, seed, seeded_docs, report_every, label,
               stop_event, report_q=None, child=0, marker=None, warn_shortfall=True):
    """Threads in this process. Prints a line per window, or (child process) sends it to report_q."""
    ops = MIXES[mix] if isinstance(mix, str) else mix
    names = [n for n, _, _ in ops]
    cum, acc = [], 0
    for _, w, _ in ops:
        acc += w
        cum.append(acc)
    stats = Stats(names)
    stop = threading.Event()
    ext_stop = stop_event or threading.Event()
    per_worker_interval = workers / rate if rate > 0 else 0.0

    # Concurrent runners (background + scenario, or several processes) must not collide on new _ids:
    # every label has its own fixed id band. Leftovers of an earlier run with the same label are removed.
    insert_base = INSERT_BAND_BASE + (zlib.crc32(label.encode()) % 1000) * INSERT_BAND
    if any(n == "new_order" for n, _, _ in ops):
        db.orders.delete_many({"_id": {"$gt": insert_base, "$lte": insert_base + INSERT_BAND}})

    def worker(w: int) -> None:
        c = Ctx(db=db, rng=random.Random(seed * 7919 + w), worker=w, workers=workers,
                seeded_docs=seeded_docs, insert_base=insert_base, seed=seed, marker=marker)
        nxt = time.perf_counter()
        while not stop.is_set():
            i = bisect.bisect_right(cum, c.rng.random() * acc)
            name, _, fn = ops[min(i, len(ops) - 1)]
            t = time.perf_counter()
            try:
                fn(c)
                stats.record(name, (time.perf_counter() - t) * 1000)
            except Exception as e:  # noqa: BLE001 - a worker must never die
                kind = "" if isinstance(e, PyMongoError) else f"{type(e).__name__} "
                stats.record(name, None, f"{name}: {kind}{str(e)[:200]}")
                diag.op_failed(label, name, e, (time.perf_counter() - t) * 1000)
            if per_worker_interval:
                nxt += per_worker_interval
                delay = nxt - time.perf_counter()
                if delay > 0:
                    stop.wait(delay)
                else:
                    nxt = time.perf_counter()
            elif think_ms:
                stop.wait(think_ms / 1000 * (0.5 + c.rng.random()))

    threads = [threading.Thread(target=worker, args=(w,), daemon=True) for w in range(workers)]
    short = Shortfall(label, rate, workers, warn_shortfall)
    started = time.time()
    for t in threads:
        t.start()
    seq = 0
    try:
        while time.time() - started < duration_s and not ext_stop.is_set():
            ext_stop.wait(min(report_every, max(0.1, duration_s - (time.time() - started))))
            w = stats.swap_window()
            n = sum(s.n for s in w.values())
            errs = sum(s.errors for s in w.values())
            allms = [x for s in w.values() for x in s.lat_ms]
            if report_q is not None:
                report_q.put(("win", child, seq, n, errs, allms[:5000], stats.last_error if errs else None))
                seq += 1
                continue
            print(f"  {time.strftime('%H:%M:%S')} [{label}] {n / report_every:8.1f} ops/s  "
                  f"p50 {_pct(allms, 50):6.1f} ms  p95 {_pct(allms, 95):6.1f} ms  errors {errs}",
                  flush=True)
            if errs and stats.last_error:
                print(f"    last error: {stats.last_error}", flush=True)
            short.window(n / report_every, _pct(allms, 50), report_every, errs)
    except KeyboardInterrupt:
        print("  interrupted", flush=True)
    finally:
        _ramp_down(threads, stop, label, early=ext_stop.is_set() or time.time() - started < duration_s)
    return stats.total, time.time() - started


RAMP_DOWN_S = 60


def _ramp_down(threads: list[threading.Thread], stop: threading.Event, label: str, early: bool) -> None:
    """Graceful stop: no new operations; every worker finishes the one in flight - a transaction
    commits - before the caller disconnects. Nothing is cut off mid-request."""
    stop.set()
    busy = sum(t.is_alive() for t in threads)
    if early and busy:
        print(f"  [{label}] ramping down: {busy} workers finish their current operation "
              "(open transactions commit)", flush=True)
    deadline = time.time() + RAMP_DOWN_S
    for t in threads:
        t.join(timeout=max(0.1, deadline - time.time()))
    left = sum(t.is_alive() for t in threads)
    if left:
        print(f"  [{label}] {left} workers still busy after {RAMP_DOWN_S} s", flush=True)
    elif early and busy:
        print(f"  [{label}] all workers stopped", flush=True)


def _child(i, mix, workers, duration_s, think_ms, rate, seed, seeded_docs, report_every, label, stop, q,
           marker=None):
    """Entry point of a worker process (spawned): own client, own seed, own insert-id band."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)   # the parent handles Ctrl-C / SIGINT and sets `stop`
    import faulthandler                             # a native crash prints the Python stacks of all threads
    faulthandler.enable(all_threads=True)
    parent = os.getppid()

    def orphan_watch() -> None:                     # parent killed hard (SIGKILL, container stop): stop too
        while not stop.wait(1.0):
            if os.getppid() != parent:
                q.cancel_join_thread()   # nobody reads the queue any more: do not block on exit
                stop.set()
    threading.Thread(target=orphan_watch, daemon=True).start()
    from . import config, conn
    try:
        db = conn.mdb(config.load())
        totals, elapsed = _run_local(db, mix, workers, duration_s, think_ms, rate, seed, seeded_docs,
                                     report_every, label, stop, report_q=q, child=i, marker=marker)
        q.put(("done", i, {n: (s.n, s.errors, s.total_ms, s.lat_ms) for n, s in totals.items()}, elapsed, None))
    except Exception as e:  # noqa: BLE001
        q.put(("done", i, {}, 0.0, f"{type(e).__name__}: {str(e)[:300]}"))


def _run_multi(mix, workers, duration_s, think_ms, rate, seed, seeded_docs, report_every, label,
               stop_event, procs, marker=None, warn_shortfall=True):
    """Workers spread over `procs` spawned processes. The parent prints one combined line per window
    (its own clock) and supervises the children: a child that dies without its summary - e.g. a native
    crash - is restarted for the remaining time instead of freezing the output and halving the load."""
    ctx = mp.get_context("spawn")   # no fork: pymongo clients and threads do not survive fork
    q, stop = ctx.Queue(), ctx.Event()
    base_w, extra_w = divmod(workers, procs)
    started = time.time()
    specs = {}
    for i in range(procs):
        w = base_w + (1 if i < extra_w else 0)
        # process 0 keeps the configured seed/label, so a single-process run is reproduced exactly
        specs[i] = (w, rate * w / workers if rate else 0.0, seed + 1009 * i, label if i == 0 else f"{label}.{i}")
    ps: dict[int, mp.process.BaseProcess] = {}
    restarts = {i: 0 for i in specs}

    def spawn(i: int) -> None:
        w, r, sd, lb = specs[i]
        remaining = max(1.0, duration_s - (time.time() - started))
        ps[i] = ctx.Process(target=_child, daemon=True, args=(
            i, mix, w, remaining, think_ms, r, sd + 7919 * restarts[i], seeded_docs, report_every, lb, stop, q,
            marker))
        ps[i].start()

    for i in specs:
        spawn(i)
    finished: set[int] = set()
    totals: dict = {}
    elapsed = 0.0
    win = [0, 0, [], None]                      # ops, errors, latencies, last error - since the last line
    got: set[int] = set()                       # children that delivered their window since the last line
    last_line = time.time()
    ext_stop = stop_event or threading.Event()
    short = Shortfall(label, rate, workers, warn_shortfall)

    def take(msg) -> None:
        nonlocal elapsed
        if msg[0] == "win":
            _, _i, _seq, n, errs, lat, last = msg
            got.add(_i)
            win[0] += n
            win[1] += errs
            win[2].extend(lat)
            win[3] = last or win[3]
            return
        _, i, t, el, err = msg
        finished.add(i)
        elapsed = max(elapsed, el)
        if err:
            print(f"  worker process {i} failed: {err}", flush=True)
        for name, (n, e, tot, lat) in t.items():
            st = totals.setdefault(name, OpStats())
            st.n += n
            st.errors += e
            st.total_ms += tot
            st.lat_ms.extend(lat)

    def supervise() -> None:
        for i, p in list(ps.items()):
            if i in finished or p.is_alive() or p.exitcode == 0:   # exit 0: its summary is on the way
                continue
            if stop.is_set() or time.time() - started > duration_s - 2:
                print(f"  worker process {i} ended without a summary (exit code {p.exitcode})", flush=True)
                finished.add(i)
                continue
            restarts[i] += 1
            print(f"  worker process {i} died (exit code {p.exitcode}) - restarting it "
                  f"for the remaining {max(1, duration_s - (time.time() - started)):.0f} s", flush=True)
            spawn(i)

    try:
        while len(finished) < procs:
            if ext_stop.is_set():
                stop.set()
            try:
                take(q.get(timeout=0.5))
            except _queue.Empty:
                pass
            supervise()
            # one line per window: when every running child delivered its window - or, if one is late or
            # dead, after 1.5 windows anyway
            live = {i for i in ps if i not in finished}
            if got and (live <= got or time.time() - last_line > 1.5 * report_every):
                n, errs, allms, last = win
                print(f"  {time.strftime('%H:%M:%S')} [{label}] {n / report_every:8.1f} ops/s  "
                      f"p50 {_pct(allms, 50):6.1f} ms  p95 {_pct(allms, 95):6.1f} ms  errors {errs}", flush=True)
                if errs and last:
                    print(f"    last error: {last}", flush=True)
                short.window(n / report_every, _pct(allms, 50), report_every, errs)
                win[:] = [0, 0, [], None]
                got.clear()
                last_line = time.time()
    except KeyboardInterrupt:
        print("  interrupted - stopping worker processes", flush=True)
        stop.set()
        deadline = time.time() + 20
        while len(finished) < procs and time.time() < deadline:
            try:
                msg = q.get(timeout=0.5)
            except _queue.Empty:
                if not any(p.is_alive() for p in ps.values()):
                    break
                continue
            if msg[0] == "done":
                take(msg)
    finally:
        stop.set()
        for p in ps.values():
            p.join(timeout=15)
            if p.is_alive():
                p.terminate()
    return totals, elapsed


def _summarize(totals, names, elapsed, started, label, mix, workers, think_ms, rate, seed,
               reports_dir, write_summary) -> dict:
    elapsed = elapsed or (time.time() - started)
    summary = {"label": label, "mix": mix, "workers": workers, "think_ms": think_ms, "rate": rate,
               "seed": seed, "started": dt.datetime.fromtimestamp(started, dt.timezone.utc).isoformat(),
               "elapsed_s": round(elapsed, 1), "ops": {}}
    print(f"\n  {'operation':<18}{'count':>9}{'ops/s':>9}{'avg ms':>9}{'p50':>8}{'p95':>8}{'p99':>8}{'err':>6}")
    for n in names:
        s = totals.get(n, OpStats())
        avg = s.total_ms / s.n if s.n else 0.0
        row = {"count": s.n, "ops_per_s": round(s.n / elapsed, 1), "avg_ms": round(avg, 2),
               "p50_ms": round(_pct(s.lat_ms, 50), 2), "p95_ms": round(_pct(s.lat_ms, 95), 2),
               "p99_ms": round(_pct(s.lat_ms, 99), 2), "errors": s.errors}
        summary["ops"][n] = row
        print(f"  {n:<18}{s.n:>9}{row['ops_per_s']:>9}{avg:>9.2f}{row['p50_ms']:>8}{row['p95_ms']:>8}"
              f"{row['p99_ms']:>8}{s.errors:>6}")
    tot = sum(s.n for s in totals.values())
    summary["total_ops_per_s"] = round(tot / elapsed, 1)
    print(f"  {'TOTAL':<18}{tot:>9}{summary['total_ops_per_s']:>9}")
    if all_lat := [x for s in totals.values() for x in s.lat_ms]:
        summary["median_ms_all"] = round(statistics.median(all_lat), 2)

    if not write_summary:
        return summary
    try:
        os.makedirs(reports_dir, exist_ok=True)
        path = os.path.join(reports_dir, f"{label}-{time.strftime('%Y%m%d-%H%M%S')}.json")
        with open(path, "w") as fh:
            json.dump(summary, fh, indent=2)
        print(f"  summary written to {path}")
    except OSError as e:
        print(f"  (could not write summary: {e})")
    return summary
