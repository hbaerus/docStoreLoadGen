"""Control-plane web UI: guided demo + every kit operation, no command line needed.

Design:
* Every action runs as a subprocess `python -m mlg <args>` - exactly what the written
  runbook (plan B) uses, so UI and runbook cannot drift apart.
* One job per slot (background, scenario, maintenance, demo, panel = side-panel actions); Stop sends SIGINT, which
  the CLI handles gracefully (summary is still printed).
* A poller thread refreshes database state every few seconds through the MongoDB API.
* Binds 0.0.0.0 inside the container; mlg.sh publishes it on 127.0.0.1 only.
* Browser guard: 127.0.0.1 alone does not stop a web page from sending requests to it. Every request
  must name a local host (Host header - blocks DNS rebinding); every POST must be same-origin (Origin
  header equal to Host, if the client sends one - browsers always do) and JSON (Content-Type - a
  cross-site page cannot send that without a CORS preflight, which this server never answers).
"""
from __future__ import annotations

import collections
import json
import os
import signal
import statistics
import subprocess
import sys
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from .. import config, conn, demo
from . import steps

HERE = os.path.dirname(os.path.abspath(__file__))
KIT = os.path.dirname(os.path.dirname(HERE))
REPORTS = os.path.join(os.getcwd(), "reports")


# --- jobs -------------------------------------------------------------------------------

class Job:
    def __init__(self, slot: str, args: list[str], title: str, action: str = "") -> None:
        self.id = uuid.uuid4().hex[:8]
        self.slot, self.args, self.title, self.action = slot, args, title, action
        self.log: collections.deque[str] = collections.deque(maxlen=3000)
        self.warnings: list[str] = []      # the job's WARN lines (latency, below target): chips and Running panel
        self.started = time.time()
        self.ended: float | None = None
        self.rc: int | None = None
        self.proc = subprocess.Popen([sys.executable, "-u", "-m", "mlg", *args], cwd=os.getcwd(),
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        assert self.proc.stdout
        for line in self.proc.stdout:
            self.log.append(line.rstrip("\n"))
            if line.lstrip().startswith("WARN"):
                self.warnings = (self.warnings + [line.strip()])[-3:]
        self.rc = self.proc.wait()
        self.ended = time.time()

    @property
    def running(self) -> bool:
        return self.rc is None

    def stop(self) -> None:
        if self.running:
            self.proc.send_signal(signal.SIGINT)

    def view(self, full: bool = False) -> dict:
        d = {"id": self.id, "slot": self.slot, "title": self.title, "args": self.args, "action": self.action,
             "running": self.running, "rc": self.rc, "started": self.started, "ended": self.ended,
             "now": time.time(),
             "tail": list(self.log)[-12:], "warnings": self.warnings}
        if full:
            d["log"] = list(self.log)
        return d


class Jobs:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.by_slot: dict[str, Job] = {}
        self.history: list[Job] = []

    def start(self, slot: str, args: list[str], title: str, action: str = "") -> Job:
        with self.lock:
            cur = self.by_slot.get(slot)
            if cur and cur.running:
                raise RuntimeError(f"'{cur.title}' is still running in slot {slot} - stop it first")
            job = Job(slot, args, title, action)
            self.by_slot[slot] = job
            self.history.append(job)
            self.history = self.history[-40:]
            return job

    def get(self, jid: str) -> Job | None:
        return next((j for j in self.history if j.id == jid), None)

    def view(self) -> dict:
        last: dict[str, dict] = {}
        for j in self.history:                      # oldest -> newest, newest wins
            if j.action:
                last[j.action] = {"rc": j.rc, "running": j.running, "started": j.started, "ended": j.ended}
        return {"slots": {s: j.view() for s, j in self.by_slot.items()}, "last_by_action": last,
                "history": [j.view() for j in reversed(self.history)]}


JOBS = Jobs()


# --- database state ---------------------------------------------------------------------

class Session:
    """What the step status is measured against: the UI start, or the last settings change."""
    def __init__(self) -> None:
        self.epoch = time.time()
        self.prepared_at: float | None = None   # latch: Prepare completed in this session

    def status(self, db_state: dict, jobs: dict, checks: dict | None = None) -> dict:
        st = steps.status(db_state, jobs, self.epoch, checks, self.prepared_at)
        if steps.is_prepared(st):
            if self.prepared_at is None or self.prepared_at < self.epoch:
                self.prepared_at = time.time()
        elif not any(st.get(sid) == "running" for sid in steps.PREPARE):
            self.prepared_at = None             # a later Prepare action failed (or new settings)
        return st


SESSION = Session()


def frames_since() -> float:
    """The side panels show only what happened since the UI session started (or the settings
    changed), and start empty again after a successful wrap-up reset."""
    t = SESSION.epoch
    for j in JOBS.history:
        if j.action == "reset" and j.rc == 0 and j.ended and j.started >= SESSION.epoch:
            t = max(t, j.ended)
    return t


class State:
    def __init__(self, cfg: config.Config | None) -> None:
        self.cfg = cfg
        self.data: dict = {"ok": False, "error": "starting", "at": 0}
        self.lock = threading.Lock()
        self._adm = None
        self.rtts: collections.deque[float] = collections.deque(maxlen=5)   # MongoDB API pings, newest last
        threading.Thread(target=self._loop, daemon=True).start()

    def reconfigure(self) -> None:
        """New settings: drop both connections; the next poll reconnects with them."""
        with self.lock:
            self.cfg = config.load(strict=False)
            self.rtts.clear()                       # another database: its latency starts over
            conn._mongo_client = None
            try:
                if self._adm is not None:
                    self._adm.close()
            except Exception:  # noqa: BLE001
                pass
            self._adm = None
            self.data = {"ok": False, "error": "reconnecting with the new settings", "at": time.time()}

    def _loop(self) -> None:
        while True:
            if self.cfg is None:
                self.cfg = config.load(strict=False)
            if self.cfg is None:
                with self.lock:
                    self.data = {"ok": False, "error": "not configured - enter the database connection (step 0)",
                                 "at": time.time()}
                time.sleep(3)
                continue
            try:
                d = self._collect()
                self.rtts.append(d["rtt_ms"])
                if len(self.rtts) >= 3:             # median of the last pings: one slow poll is no "far" database
                    d["rtt_median_ms"] = round(statistics.median(self.rtts), 1)
            except Exception as e:  # noqa: BLE001 - shown in the UI
                conn._mongo_client = None  # force reconnect next round
                try:
                    if self._adm is not None:
                        self._adm.close()
                except Exception:  # noqa: BLE001
                    pass
                self._adm = None
                d = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}
            if "cpu_count" not in d:                  # size via ADMIN, even before the demo user exists
                d["cpu_count"], d["free"] = self._cpu_count()
            d["at"] = time.time()
            with self.lock:
                self.data = d
            time.sleep(5)

    def _cpu_count(self) -> tuple[int | None, bool]:
        try:
            with conn.admin_sql(self.cfg) as c, c.cursor() as cur:
                cur.execute(config.SIZE_SQL)
                cpus, inst = cur.fetchone()
                return int(cpus), config.is_free(inst)
        except Exception:  # noqa: BLE001
            return None, False

    def _admin(self):
        """Separate ADMIN connection for all diagnostic queries, tagged with its own module,
        so the UI's polling never mixes with (or is counted as) the demo user's workload."""
        if self._adm is None:
            self._adm = conn.admin_sql(self.cfg)
            self._adm.module = "mlg-ui-monitor"
            self._adm.action = "poll"
        return self._adm

    def _q(self, sql: str, **binds) -> list[dict]:
        with self._admin().cursor() as cur:
            cur.execute(sql, binds)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def _collect(self) -> dict:
        # --- MongoDB API (demo user): only cheap metadata operations, never counts -------
        db = conn.mdb(self.cfg)
        t = time.perf_counter()
        db.command("ping")
        rtt = round((time.perf_counter() - t) * 1000, 1)
        names = set(db.list_collection_names())
        meta = {m["_id"]: m for m in db.mlg_meta.find()} if "mlg_meta" in names else {}
        colls = {}
        for c in ("orders", "orders_demo"):
            if c in names:
                m = meta.get(c) or {}
                docs = int(m.get("docs") or 0)
                # documents beyond the seeded range = added by a workload (index range probe, ~ms)
                extra = bool(docs) and db[c].find_one({"_id": {"$gt": docs}}, {"_id": 1}) is not None
                colls[c] = {"indexes": [i["name"] for i in db[c].list_indexes() if i["name"] != "_id_"],
                            "extra_docs": extra,
                            "meta": {k: m.get(k) for k in ("status", "docs", "seed", "loadedThrough")} if m else None}
        demo_meta = meta.get("demo") or {}

        # --- diagnostics over the separate ADMIN connection (module mlg-ui-monitor) -------
        u = self.cfg.app_user
        since = int(frames_since())   # DB dates are UTC on Autonomous (checked: sysdate = UTC)
        uid = "(select user_id from dba_users where username = :u)"
        # Time windows use sysdate, never systimestamp: sample_time is a TIMESTAMP without time zone
        # (UTC on Autonomous); compared with systimestamp it is read in the *session* time zone, and the
        # container runs with the presenter's TZ -> a "last 60 s" window silently covered hours.
        ash = self._q(f"""select nvl(wait_class, 'CPU') wait_class, count(*) samples
            from v$active_session_history where user_id = {uid}
              and sample_time > sysdate - 60 / 86400
            group by nvl(wait_class, 'CPU') order by 2 desc""", u=u)
        events = self._q(f"""select nvl(event, 'ON CPU') event, count(*) samples
            from v$active_session_history where user_id = {uid}
              and sample_time > sysdate - 60 / 86400
            group by nvl(event, 'ON CPU') order by 2 desc fetch first 4 rows only""", u=u)
        # elapsed: the longest row of the execution (the PX coordinator itself only waits, idle)
        mon = self._q("""select m.sql_id, m.sql_exec_id, m.status, to_char(m.sql_exec_start, 'HH24:MI:SS') started,
                   to_char(m.sql_exec_start, 'YYYY-MM-DD HH24:MI:SS') started_full,
                   (select round(max(x.elapsed_time)/1000) from v$sql_monitor x where x.sql_id = m.sql_id
                       and x.sql_exec_id = m.sql_exec_id and x.sql_exec_start = m.sql_exec_start) elapsed_ms,
                   m.px_servers_allocated px,
                   regexp_substr(m.service_name, '_([[:alpha:]]+)\\.adb', 1, 1, null, 1) service,
                   substr(m.sql_text, 1, 90) sql_text
            from v$sql_monitor m where m.username = :u and m.px_server# is null
              and m.sql_exec_start >= date '1970-01-01' + :since / 86400
            order by m.sql_exec_start desc, m.sql_exec_id desc fetch first 6 rows only""", u=u, since=since)
        # snap_flag: 0 = automatic (Autonomous: hourly), 1 = manual. Descriptions come from the kit.
        # NO_PARALLEL: seen running with DOP 2 on Always Free - UI polling must never use PX servers
        snaps = self._q("""select /*+ NO_PARALLEL */ snap_id, to_char(end_interval_time, 'HH24:MI:SS') end_time, snap_flag
            from dba_hist_snapshot where dbid = (select con_dbid from v$database)
              and cast(end_interval_time as date) >= date '1970-01-01' + :since / 86400
            order by snap_id desc fetch first 12 rows only""", since=since)
        lbl = {d["_id"]: d.get("label", "") for d in db.mlg_snapshots.find()} if "mlg_snapshots" in names else {}
        for sn in snaps:
            sn["LABEL"] = lbl.get(int(sn["SNAP_ID"])) or (
                "automatic (hourly)" if sn["SNAP_FLAG"] == 0 else "manual, no description (e.g. mongosh)")
            sn["AUTO"] = sn["SNAP_FLAG"] == 0
        last_demo = self._q("""select (sql_exec_start - date '1970-01-01') * 86400 started,
                   px_servers_allocated px,
                   regexp_substr(service_name, '_([[:alpha:]]+)\\.adb', 1, 1, null, 1) service
            from v$sql_monitor where username = :u and px_server# is null
              and sql_text like 'select /*+ FIRST_ROWS%from "' || :u || '"."orders_demo"%'
            order by sql_exec_start desc fetch first 1 row only""", u=u)
        stats_vs_index = self._q("""select
              (select (last_analyzed - date '1970-01-01') * 86400 from dba_tab_statistics
                where owner = :u and table_name = 'orders_demo' and partition_name is null) analyzed,
              (select (max(created) - date '1970-01-01') * 86400 from dba_objects
                where owner = :u and object_type = 'INDEX' and object_name like '$ora:orders_demo.%') index_created
            from dual""", u=u)
        cpu = self._q(config.SIZE_SQL)
        return {"ok": True, "rtt_ms": rtt, "collections": colls, "cpu_count": int(cpu[0]["CPUS"]) if cpu else None,
                "free": bool(cpu) and config.is_free(cpu[0].get("INST")),
                "demo": {"reset_at": demo_meta.get("resetAt"), "last_exec": last_demo[0] if last_demo else None,
                         **(stats_vs_index[0] if stats_vs_index else {})},
                "aas": round(sum(r["SAMPLES"] for r in ash) / 60, 2),
                "wait_classes": ash, "events": events, "sql_monitor": mon, "snapshots": snaps}

    def get(self) -> dict:
        with self.lock:
            return dict(self.data)


# --- HTTP -------------------------------------------------------------------------------

def _reports() -> list[dict]:
    if not os.path.isdir(REPORTS):
        return []
    since = frames_since()
    files = sorted((f for f in os.listdir(REPORTS)
                    if not f.startswith(".") and os.path.isfile(os.path.join(REPORTS, f))
                    and os.path.getmtime(os.path.join(REPORTS, f)) >= since),
                   key=lambda f: os.path.getmtime(os.path.join(REPORTS, f)), reverse=True)
    return [{"name": f, "size": os.path.getsize(os.path.join(REPORTS, f))} for f in files[:40]]


def _timeline_reports(key: str) -> list[dict]:
    """Everything in reports/timelines/scenario-<X>/, oldest first - the timelines write their AWR
    reports there; the presenter manages the folder (add, delete) by hand."""
    sub = "healthy" if key == "healthy" else f"scenario-{key}"
    base = os.path.join(REPORTS, "timelines", sub)
    files = [f for f in os.listdir(base) if not f.startswith(".") and os.path.isfile(os.path.join(base, f))] \
        if os.path.isdir(base) else []
    files.sort(key=lambda f: (os.path.getmtime(os.path.join(base, f)), f))   # oldest first, phases in order
    return [{"name": f, "size": os.path.getsize(os.path.join(base, f)),
             "url": f"/reports/timelines/{sub}/{f}"} for f in files]


def _settings() -> dict:
    f = config.read_env_file()
    path = config.env_path()
    return {"values": {k: f.get(k, "") for k in config.EDITABLE if k not in config.SECRETS},
            "secrets_set": {k: bool(f.get(k) or os.environ.get(k)) for k in config.SECRETS},
            "missing": config.missing(), "file": os.environ.get("MLG_HOST_ENV", path),
            "writable": os.access(path, os.W_OK) if os.path.exists(path) else os.access(os.path.dirname(os.path.abspath(path)), os.W_OK)}


LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
MAX_BODY = 64 * 1024


def _host_only(netloc: str) -> str:
    netloc = netloc.strip().lower()
    if netloc.startswith("["):                       # [::1]:8080
        return netloc.split("]", 1)[0] + "]"
    return netloc.rsplit(":", 1)[0] if netloc.count(":") == 1 else netloc


def refused(method: str, headers) -> str | None:
    """Reason to refuse the request, or None. See the module docstring (browser guard)."""
    host = headers.get("Host") or ""
    if _host_only(host) not in LOCAL_HOSTS:
        return "requests must address 127.0.0.1 or localhost"
    if method != "POST":
        return None
    origin = headers.get("Origin")
    if origin is not None and urlparse(origin).netloc.lower() != host.strip().lower():
        return "cross-origin request refused"
    if headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
        return "cross-site request refused"
    if (headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
        return "Content-Type must be application/json"
    return None


def make_handler(state: State):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep the console quiet
            pass

        def _send(self, code: int, body, ctype="application/json", headers: dict | None = None) -> None:
            data = body if isinstance(body, bytes) else (
                json.dumps(body, default=str).encode() if ctype == "application/json" else body.encode())
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            why = refused("GET", self.headers)
            if why:
                return self._send(403, {"error": why})
            try:
                if path in ("/", "/index.html"):
                    with open(os.path.join(HERE, "index.html"), "rb") as fh:
                        return self._send(200, fh.read(), "text/html; charset=utf-8")
                if path == "/api/state":
                    db_state, jobs, checks = state.get(), JOBS.view(), {}
                    st = SESSION.status(db_state, jobs, checks)
                    return self._send(200, {"db": db_state, "jobs": jobs, "reports": _reports(),
                                            "reports_dir": os.environ.get("MLG_HOST_REPORTS", REPORTS),
                                            "checks": checks,
                                            "status": st,
                                            "prepared": steps.is_prepared(st),
                                            "prepare_actions": sorted(steps.ALWAYS_ACTIONS)})
                if path == "/api/settings":
                    return self._send(200, _settings())
                if path == "/api/steps":
                    return self._send(200, steps.catalogue())
                if path.startswith("/api/jobs/"):
                    j = JOBS.get(path.rsplit("/", 1)[-1])
                    return self._send(200, j.view(full=True)) if j else self._send(404, {"error": "no such job"})
                if path == "/api/timeline-reports":
                    key = (parse_qs(urlparse(self.path).query).get("scenario") or [""])[0]
                    if key not in ("A", "B", "C", "D", "healthy"):
                        return self._send(400, {"error": "scenario A-D or healthy"})
                    return self._send(200, {"files": _timeline_reports(key),
                                            "dir": os.path.join(os.environ.get("MLG_HOST_REPORTS", REPORTS), "timelines",
                                                                "healthy" if key == "healthy" else f"scenario-{key}")})
                if path.startswith("/reports/"):
                    rel = unquote(path[len("/reports/"):])
                    fp = os.path.realpath(os.path.join(REPORTS, rel))
                    if not fp.startswith(os.path.realpath(REPORTS) + os.sep):
                        return self._send(404, {"error": "not found"})
                    name = os.path.basename(fp)
                    if os.path.isfile(fp):
                        with open(fp, "rb") as fh:
                            ctype = "text/html; charset=utf-8" if name.endswith(".html") else "application/json"
                            # SQL Monitor ACTIVE reports load Oracle's viewer in an iframe that only accepts
                            # its data from oracle.com pages or from a local file (origin "null") - served
                            # from http://127.0.0.1 it refuses. So: download, then open the file.
                            hdr = {"Content-Disposition": f'attachment; filename="{name}"'} \
                                if name.startswith("sqlmon-") else None
                            return self._send(200, fh.read(), ctype, hdr)
                return self._send(404, {"error": "not found"})
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                return self._send(500, {"error": str(e)})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            why = refused("POST", self.headers)
            if why:
                return self._send(403, {"error": why})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_BODY:
                    return self._send(413, {"error": "request too large"})
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                if not isinstance(body, dict):
                    raise ValueError("JSON object expected")
            except ValueError as e:
                return self._send(400, {"error": f"bad request: {str(e)[:100]}"})
            try:
                if path == "/api/run":
                    action = steps.ACTIONS[body["action"]]
                    busy = [j.title for sl, j in JOBS.by_slot.items() if j.running and sl in ("background", "scenario")]
                    if body["action"] in ("reset", "prepare", "teardown") and busy:
                        raise RuntimeError(f"stop {', '.join(busy)} first - this step rewrites the data")
                    if body["action"] not in steps.ALWAYS_ACTIONS and not steps.is_prepared(
                            SESSION.status(state.get(), JOBS.view())):
                        raise RuntimeError("complete the Prepare section first (all steps green) - "
                                           "or run 'Check that the environment is ready'")
                    if body.get("step") and SESSION.status(state.get(), JOBS.view()).get(body["step"]) == "blocked":
                        raise RuntimeError("this step's preconditions are not met yet")
                    args = action["args"](body.get("params", {}))
                    job = JOBS.start(action["slot"], args, action["title"], body["action"])
                    return self._send(200, job.view())
                if path == "/api/settings":
                    running = [j.title for j in JOBS.by_slot.values() if j.running]
                    if running:
                        raise RuntimeError(f"stop running jobs first: {', '.join(running)}")
                    updates = {}
                    for k in config.EDITABLE:
                        v = str(body.get(k, "")).strip()
                        if k in config.SECRETS and not v:
                            continue                       # empty secret field = keep the current value
                        if k == "MLG_MONGO_HOST":          # the console's public URL, host:port or host
                            v = config.mongo_host(v)
                        if k == "MLG_APP_USER":
                            v = (v or "MLG").upper()
                        updates[k] = v
                    config.write_env_file(updates)
                    config.ensure_app_password()           # optional field: generate one if never set
                    state.reconfigure()
                    SESSION.epoch = time.time()            # new database: the prepare steps start over
                    SESSION.prepared_at = None
                    return self._send(200, _settings())
                if path == "/api/stop":
                    j = JOBS.by_slot.get(body["slot"])
                    if j:
                        j.stop()
                    return self._send(200, {"stopped": bool(j)})
                return self._send(404, {"error": "not found"})
            except KeyError as e:
                return self._send(400, {"error": f"unknown action or missing field {e}"})
            except Exception as e:  # noqa: BLE001
                return self._send(409, {"error": str(e)})
    return H


def serve(cfg: config.Config | None, port: int = 8080) -> int:
    state = State(cfg)
    srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(state))
    print(f"docStoreLoadGen control plane on http://127.0.0.1:{port}  (Ctrl-C to stop)", flush=True)
    print(f"bottom-up demo collection: {demo.COLL}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for j in list(JOBS.by_slot.values()):
            j.stop()
    return 0
