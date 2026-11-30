"""Pre-flight check: verifies every capability the demo relies on.

Runs through the MongoDB API as the app user (plus one ADMIN SQL check).
Prints a PASS/WARN/FAIL table. Safe to re-run; uses its own scratch collection.
"""
from __future__ import annotations

import re
import statistics
import threading
import time
from typing import Any, Callable

from pymongo.errors import PyMongoError

from . import color, conn, workload
from .config import Config

COLL = "mlg_doctor"
N_DOCS = 20_000
REGIONS = ["US-WEST", "US-EAST", "EU-CENTRAL", "AP-NORTH"]
STATUSES = ["OPEN", "SHIPPED", "CLOSED", "CANCELLED"]


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []
        self.facts: dict[str, Any] = {}

    def add(self, status: str, check: str, detail: str = "") -> None:
        self.rows.append((status, check, detail))
        print(color.line(status, f"  [{status:<4}] {check}{' - ' + detail if detail else ''}"), flush=True)

    def run(self, check: str, fn: Callable[[], str | tuple[str, str]], warn_only: bool = False) -> bool:
        """fn returns the detail (PASS) or (status, detail), e.g. ("WARN", ...); raising = FAIL (or WARN)."""
        try:
            res = fn() or ""
            status, detail = res if isinstance(res, tuple) else ("PASS", res)
            self.add(status, check, detail)
            return status != "FAIL"
        except Exception as e:  # noqa: BLE001 - doctor reports everything
            self.add("WARN" if warn_only else "FAIL", check, f"{type(e).__name__}: {str(e)[:300]}")
            return False

    def exit_code(self) -> int:
        return 1 if any(s == "FAIL" for s, _, _ in self.rows) else 0


def _find_key(obj: Any, pattern: str) -> list[Any]:
    """Recursively collect values whose key matches pattern (case-insensitive)."""
    rx, out = re.compile(pattern, re.I), []

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            for k, v in o.items():
                if rx.search(str(k)):
                    out.append(v)
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(obj)
    return out


def _explain(db, cmd: dict) -> dict:
    return db.command({"explain": cmd, "verbosity": "executionStats"})


def run(cfg: Config) -> int:
    r = Report()
    print("docStoreLoadGen doctor\n")

    # --- admin plane -----------------------------------------------------
    def admin_check() -> str:
        from .admin import info
        with conn.admin_sql(cfg) as con, con.cursor() as cur:
            i = info(cur)
        r.facts["banner"] = i["banner"]
        return f"{i['banner']}; AUTO_INDEX_MODE={i['auto_index_mode']}"
    r.run("ADMIN SQL connection (python-oracledb thin, TLS)", admin_check)

    def size_check() -> str | tuple[str, str]:
        from .config import SIZE_SQL, ecpu_check, is_free
        with conn.admin_sql(cfg) as con, con.cursor() as cur:
            cur.execute(SIZE_SQL)
            cpus, inst = cur.fetchone()
        ok, msg = ecpu_check(cpus, inst)
        if not ok:
            raise RuntimeError(msg)
        return ("WARN", msg) if is_free(inst) else msg + " - workload presets scale with it"
    r.run("Database size (4 or 8 ECPU, or Always Free)", size_check)

    # --- connectivity ----------------------------------------------------
    if not r.run("MongoDB API connection",
                 lambda: f"loadBalanced={conn.mongo(cfg) and conn.load_balanced_used()}"):
        print("\nCannot continue without a MongoDB API connection.")
        return 1
    db = conn.mdb(cfg)

    def rtt() -> str:
        samples = []
        for _ in range(20):
            t = time.perf_counter()
            db.command("ping")
            samples.append((time.perf_counter() - t) * 1000)
        med = statistics.median(samples)
        r.facts["rtt_ms"] = med
        if med > workload.CALIBRATED_LATENCY_MS:
            raise RuntimeError(f"median RTT {med:.1f} ms - the kit was measured at ~10 ms: the background stays below "
                               "its target and the scenarios are weaker than in RUNBOOK.md. Use a database in a region "
                               "close to this client")
        return f"median {med:.1f} ms, p90 {sorted(samples)[17]:.1f} ms"
    r.run("Round-trip latency (ping x20)", rtt, warn_only=True)

    # --- data ------------------------------------------------------------
    def seed() -> str:
        db.drop_collection(COLL)
        docs = [{
            "_id": i,
            "region": REGIONS[i % 4],
            "status": STATUSES[(i // 4) % 4],
            "customerId": f"C{i % 1000:04d}",
            "orderDate": 1_700_000_000 + i * 60,
            "amount": round((i * 7919) % 100000 / 100, 2),
        } for i in range(N_DOCS)]
        for k in range(0, N_DOCS, 2000):
            db[COLL].insert_many(docs[k:k + 2000], ordered=False)
        return f"{db[COLL].count_documents({})} docs"
    if not r.run("Create collection + insert_many", seed):
        return r.exit_code()

    flt = {"region": "US-WEST", "status": "OPEN"}
    find_cmd = {"find": COLL, "filter": flt, "sort": {"orderDate": -1}, "limit": 25}

    def find_sort() -> str:
        docs = db.command(find_cmd)["cursor"]["firstBatch"]
        dates = [d["orderDate"] for d in docs]
        if len(docs) != 25 or dates != sorted(dates, reverse=True):
            raise RuntimeError(f"got {len(docs)} docs, sorted={dates == sorted(dates, reverse=True)}")
        return "25 docs, correctly sorted desc"
    r.run("find + sort + limit (slide-4 shape)", find_sort)

    # --- explain / sql_id ------------------------------------------------
    def explain_sqlid() -> str:
        ex = _explain(db, find_cmd)
        r.facts["explain_keys"] = list(ex.keys())
        ids = [v for v in _find_key(ex, r"sql_?id") if isinstance(v, str)]
        sql = [v for v in _find_key(ex, r"sql(text|statement)?$|^sql") if isinstance(v, str)
               and "select" in v.lower()]
        if sql:
            r.facts["sql_text"] = sql[0]
        if not ids:
            raise RuntimeError(f"no sql_id in explain output; top-level keys: {list(ex.keys())}")
        r.facts["sql_id"] = ids[0]
        return f"sql_id={ids[0]}"
    r.run("explain(executionStats) exposes SQL_ID", explain_sqlid)
    if "sql_text" in r.facts:
        print(f"         generated SQL: {r.facts['sql_text'][:400]}")

    # --- $sql ------------------------------------------------------------
    r.run("$sql stage (select from dual)",
          lambda: str(conn.sql_rows(db, "select 42 as answer from dual")))

    # --- hints -----------------------------------------------------------
    # The pre-flight check must not leave entries in SQL Monitor (they would show up next to the lab's
    # statements in Performance Hub and in the UI). So: the MONITOR hint is verified through explain
    # (the hint reaches the generated SQL, nothing is executed), and the report package through the
    # list report, which needs no monitored statement of ours.
    def monitor_hint() -> str:
        ex = _explain(db, {**find_cmd, "hint": {"$native": "MONITOR"}})
        sql = " ".join(str(v) for v in _find_key(ex, "generatedsql"))
        if "MONITOR" not in sql.upper():
            raise RuntimeError(f"hint not in the generated SQL: {sql[:150]!r}")
        conn.sql_rows(db, "select count(*) n from v$sql_monitor where rownum = 1")
        return "hint reaches the generated SQL; v$sql_monitor readable"
    r.run('hint {"$native":"MONITOR"} reaches the SQL (explain only, nothing monitored)', monitor_hint)

    def sqlmon_report() -> str:
        rows = conn.sql_rows(db, """select dbms_lob.substr(dbms_sqltune.report_sql_monitor_list(type => 'TEXT'),
                                    1000, 1) as rpt from dual""")
        txt = str(rows[0].get("RPT", "")) if rows else ""
        if "SQL Monitoring List" not in txt:
            raise RuntimeError(f"unexpected report output: {txt[:120]!r}")
        return "DBMS_SQLTUNE usable (list report)"
    r.run("SQL Monitor reports via $sql", sqlmon_report)

    def create_index() -> str:
        db[COLL].create_index([("region", 1), ("status", 1), ("orderDate", -1)],
                              name="doctor_region_status_date")
        names = [ix["name"] for ix in db[COLL].list_indexes()]
        if "doctor_region_status_date" not in names:
            raise RuntimeError(f"index not listed: {names}")
        return f"indexes: {names}"
    r.run("createIndex (real on 26ai, no-op on 19c)", create_index)

    def index_used() -> str:
        ex = str(_explain(db, find_cmd)).upper()
        if "INDEX RANGE SCAN" not in ex or "DOCTOR_REGION_STATUS_DATE" not in ex:
            raise RuntimeError("winning plan does not use doctor_region_status_date")
        return "INDEX RANGE SCAN on $ora:mlg_doctor.doctor_region_status_date"
    r.run("explain after createIndex shows index access", index_used)

    def hint_index_name() -> str:
        db.command({**find_cmd, "hint": "doctor_region_status_date"})
        return "accepted"
    r.run("hint by index name", hint_index_name)

    def native_full() -> str:
        # Generated SQL has no table alias; the hint must name the (case-sensitive) table.
        # MongoDB's own {"$natural": 1} also forces a full scan.
        ok = []
        for h in ({"$native": f'FULL("{COLL}")'}, {"$natural": 1}):
            ex = str(_explain(db, {**find_cmd, "hint": h})).upper()
            if "TABLE ACCESS" in ex and "INDEX RANGE SCAN" not in ex:
                ok.append(str(h))
        if not ok:
            raise RuntimeError("neither FULL(\"<collection>\") nor $natural produced a full scan")
        return "full scan via " + " and ".join(ok)
    r.run("$native hint back to full table scan", native_full, warn_only=True)

    def service_hint() -> str:
        db.command({**find_cmd, "hint": {"$service": "MEDIUM"}})
        return "accepted (effect verified later in ASH by consumer group)"
    r.run('hint {"$service":"MEDIUM"}', service_hint, warn_only=True)

    # --- aggregation -----------------------------------------------------
    r.run("aggregate $match/$group/$sort", lambda: str(list(db[COLL].aggregate([
        {"$match": {"status": "OPEN"}},
        {"$group": {"_id": "$region", "n": {"$sum": 1}, "amt": {"$sum": "$amount"}}},
        {"$sort": {"_id": 1}}]))[:120]))

    # --- AWR snapshot from the Mongo side --------------------------------
    def awr_snap() -> str:
        errors = []
        for stmt in ("begin dbms_workload_repository.create_snapshot; end;",
                     "select dbms_workload_repository.create_snapshot() as snap_id from dual"):
            try:
                conn.sql_rows(db, stmt)
                from .awr import label_snapshot
                sid = conn.sql_rows(db, """select max(snap_id) as snap_id from dba_hist_snapshot
                                           where dbid = (select con_dbid from v$database)""")[0]["SNAP_ID"]
                label_snapshot(db, sid, "pre-flight check")
                return f"works with: {stmt[:45]}... -> snapshot {sid}"
            except PyMongoError as e:
                errors.append(str(e)[:150])
        raise RuntimeError(" | ".join(errors))
    r.run("AWR snapshot via $sql (else: ADMIN SQL fallback)", awr_snap, warn_only=True)

    # --- contention ------------------------------------------------------
    def hot_doc() -> str:
        stop = time.time() + 15
        errs: list[str] = []

        def worker() -> None:
            c = conn.mdb(cfg)[COLL]
            while time.time() < stop:
                try:
                    with conn.mongo(cfg).start_session() as s, s.start_transaction():
                        c.update_one({"_id": 1}, {"$inc": {"amount": 1}}, session=s)
                        time.sleep(0.05)  # hold the row lock inside the transaction
                except PyMongoError as e:
                    errs.append(str(e)[:100])
        ts = [threading.Thread(target=worker, daemon=True) for _ in range(8)]
        [t.start() for t in ts]
        for t in ts:
            t.join(timeout=max(1.0, stop + 30 - time.time()))   # never hang the check on a stuck lock
        rows = conn.sql_rows(db, """
            select event, count(*) samples from v$active_session_history
            where user_id = uid and sample_time > sysdate - 60 / 86400
              and event is not null
            group by event order by 2 desc""")
        events = {row.get("EVENT"): row.get("SAMPLES") for row in rows}
        if not any("row lock" in str(k) for k in events):
            raise RuntimeError(f"no row-lock waits in ASH; events={events}; errors={errs[:2]}")
        return f"ASH events: {events}"
    r.run("Hot-document updates -> row lock waits in ASH", hot_doc, warn_only=True)

    # --- cleanup + summary -----------------------------------------------
    r.run("drop scratch collection", lambda: (db.drop_collection(COLL), "dropped")[1])
    n = {s: sum(1 for x, _, _ in r.rows if x == s) for s in ("PASS", "WARN", "FAIL")}
    print("\n" + color.summary(f"Summary: {n['PASS']} PASS, {n['WARN']} WARN, {n['FAIL']} FAIL", n["FAIL"], n["WARN"]))
    for k in ("rtt_ms", "sql_id"):
        if k in r.facts:
            print(f"  {k}: {r.facts[k]}")
    return r.exit_code()
