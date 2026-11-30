"""`mlg check`: is the environment ready for a session? Read-only and fast (seconds).

Looks at the state the Prepare steps produce, without changing anything:
connection and size, demo user and grants, automatic indexing, the seeded data, the clean
bottom-up state, and that nothing is running. The capability tests (createIndex, hints,
SQL Monitor, AWR, lock waits) stay in the pre-flight check (`mlg doctor`).
"""
from __future__ import annotations

import time

from . import color, conn, datagen, workload
from .admin import info
from .config import SIZE_SQL, Config, ecpu_check, is_free
from .doctor import Report
from .seed import META, PLANS, _docs, _seed_value


def run(cfg: Config) -> int:
    r = Report()
    print("docStoreLoadGen environment check (read-only)\n")
    user = cfg.app_user

    def admin_side() -> str:
        with conn.admin_sql(cfg) as con, con.cursor() as cur:
            i = info(cur)
            if "26" not in i["banner"]:
                raise RuntimeError(f"not 26ai: {i['banner']}")
            r.facts["auto_index"] = i["auto_index_mode"]
            cur.execute(SIZE_SQL)
            cpus, inst = cur.fetchone()
            r.facts["size"], r.facts["free"] = ecpu_check(cpus, inst), is_free(inst)
            cur.execute("""select count(*) from dba_tab_privs where grantee = :u and privilege = 'EXECUTE'
                           and table_name in ('DBMS_WORKLOAD_REPOSITORY', 'DBMS_SQLTUNE')""", u=user)
            r.facts["grants"] = cur.fetchone()[0]
            cur.execute("""select count(*) from v$active_session_history
                           where sample_time > sysdate - 60 / 86400 and session_type = 'FOREGROUND'
                             and user_id = (select user_id from dba_users where username = :u)""", u=user)
            r.facts["mlg_ash"] = cur.fetchone()[0]
            cur.execute("""select count(*) from v$active_session_history
                           where sample_time > sysdate - 60 / 86400 and session_type = 'FOREGROUND'
                             and user_id not in (select user_id from dba_users where username in (:u, 'ADMIN'))""",
                        u=user)
            r.facts["other_ash"] = cur.fetchone()[0]
        return i["banner"].split("\n")[0][:60]
    if not r.run("ADMIN connection, 26ai", admin_side):
        return _done(r)

    def size() -> str | tuple[str, str]:
        ok, msg = r.facts["size"]
        if not ok:
            raise RuntimeError(msg)
        return ("WARN", msg) if r.facts["free"] else msg
    r.run("Database size (4 or 8 ECPU, or Always Free)", size)

    def demo_user() -> str:
        t = time.perf_counter()
        conn.mdb(cfg).command("ping")
        return f"{user} logs in through the MongoDB API ({(time.perf_counter() - t) * 1000:.0f} ms)"
    if not r.run("Demo user (MongoDB API)", demo_user):
        print("\n  -> run 'Set up the demo schema' (mlg setup)")
        return _done(r)
    db = conn.mdb(cfg)

    def latency() -> str | tuple[str, str]:
        ms = workload.measure_latency(db)
        if ms is None:
            raise RuntimeError("could not be measured")
        if ms > workload.CALIBRATED_LATENCY_MS:
            return ("WARN", f"{ms:.0f} ms (median of 15) - the kit was measured at ~10 ms: the background stays below "
                            "its target and the scenarios are weaker than in RUNBOOK.md. Use a database in a region "
                            "close to this client")
        return f"{ms:.0f} ms (median of 15)"
    r.run("Client latency (MongoDB API)", latency, warn_only=True)

    def grants() -> str:
        if r.facts["grants"] < 2:
            raise RuntimeError("diagnostics grants missing (DBMS_WORKLOAD_REPOSITORY / DBMS_SQLTUNE) - run setup")
        conn.sql_rows(db, "select count(*) n from v$sql_monitor where rownum = 1")
        conn.sql_rows(db, "select count(*) n from dba_hist_snapshot where rownum = 1")
        return "SQL Monitor, ASH and AWR readable through $sql"
    r.run("Diagnostics grants", grants)

    def auto_index() -> str:
        if str(r.facts["auto_index"]).upper() != "OFF":
            raise RuntimeError(f"AUTO_INDEX_MODE = {r.facts['auto_index']} (could fix the missing index) - run setup")
        return "AUTO_INDEX_MODE = OFF"
    r.run("Automatic indexing off", auto_index)

    names = set(db.list_collection_names())
    meta = {m["_id"]: m for m in db[META].find()} if META in names else {}
    seed = _seed_value()
    for name, plan in PLANS.items():
        def data(name=name, plan=plan) -> str:
            docs, m = _docs(name, None), meta.get(name) or {}
            if name not in names or m.get("status") != "complete":
                raise RuntimeError("not loaded - run 'Load or reset the data'")
            if m.get("seed") != seed or m.get("docs") != docs or m.get("schema") != datagen.SCHEMA_VERSION:
                raise RuntimeError(f"loaded with other settings ({m.get('docs')} docs, seed {m.get('seed')}) - "
                                   "run 'Load or reset the data'")
            if db[name].find_one({"_id": {"$gt": docs}}, {"_id": 1}) is not None:
                raise RuntimeError("contains documents added by a workload - run 'Load or reset the data'")
            want = {ix for _, ix in plan["indexes"]}
            have = {ix["name"] for ix in db[name].list_indexes() if ix["name"] != "_id_"}
            if have != want:
                raise RuntimeError(f"indexes {sorted(have)}, expected {sorted(want)} - run 'Load or reset the data'")
            return f"{docs:,} seeded documents, indexes {sorted(want) or 'none (clean bottom-up state)'}"
        r.run(f"Data: {name}", data)

    def idle() -> str:
        # a running background shows ~30-90 samples per minute; a few come from the UI's polling and
        # from this check itself (both log in as the demo user)
        if r.facts["mlg_ash"] > 5:
            raise RuntimeError(f"{r.facts['mlg_ash']} active samples of {user} in the last 60 s - "
                               "is a workload still running?")
        return f"no workload activity of the demo user in the last 60 s ({r.facts['mlg_ash']} samples)"
    r.run("Nothing running", idle)

    def others() -> str:
        if r.facts["other_ash"] > 6:
            raise RuntimeError(f"{r.facts['other_ash']} active samples of other users in the last 60 s - "
                               "the measured numbers assume an otherwise idle database")
        return "database otherwise idle"
    r.run("Other activity on the database", others, warn_only=True)
    return _done(r)


def _done(r: Report) -> int:
    n = {s: sum(1 for x, _, _ in r.rows if x == s) for s in ("PASS", "WARN", "FAIL")}
    print("\n" + color.summary(f"Summary: {n['PASS']} PASS, {n['WARN']} WARN, {n['FAIL']} FAIL"
                               + (" - ready" if not n["FAIL"] else " - not ready"), n["FAIL"], n["WARN"]))
    return r.exit_code()
