"""Bottom-up demo on `orders_demo`: one statement, from full scan to index to parallel,
then one richer aggregation pipeline to show a multi-step plan in SQL Monitor.

Each step has the mongosh command the presenter types and a Python equivalent
(`mlg demo <step>`) so the UI and the command-line runbook can run it too.
The cursor-sharing trap is handled explicitly: the MEDIUM step uses a different
limit, therefore different SQL text and a fresh cursor.
"""
from __future__ import annotations

import time

from pymongo.database import Database

from .awr import check_sql_id
from .conn import sql_rows

COLL = "orders_demo"
INDEX = "orders_region_status_date"
FILTER = {"region": "US-WEST", "status": "OPEN"}

# A richer statement for SQL Monitor: two weeks of orders, $unwind of the items array, two $group levels.
# Plan: TABLE ACCESS STORAGE FULL -> NESTED LOOPS + JSON EXPAND ARRAY EVALUATION ($unwind, one execution
# per order) -> SORT GROUP BY (region, sku) -> SORT GROUP BY (region) -> SORT ORDER BY. Estimated vs actual
# rows differ (estimate 20,000 orders / 100k items; actual ~57k / ~172k). Measured on 8 ECPU, background
# running: ~26 s serial on LOW, all CPU, ~85% of it in the two SORT GROUP BY lines.
PIPELINE_TAG = "MLG_DEMO_PIPELINE"
PIPELINE_FROM, PIPELINE_TO = "2024-08-07", "2024-08-21"
PIPELINE_MONGOSH = (
    'db.orders_demo.aggregate([\n'
    f'  {{$match: {{orderDate: {{$gte: ISODate("{PIPELINE_FROM}"), $lt: ISODate("{PIPELINE_TO}")}},\n'
    '            status: {$ne: "CANCELLED"}}},\n'
    '  {$unwind: "$items"},\n'
    '  {$group: {_id: {region: "$region", sku: "$items.sku"},\n'
    '            units: {$sum: "$items.qty"},\n'
    '            revenue: {$sum: {$multiply: ["$items.qty", "$items.price"]}},\n'
    '            customers: {$addToSet: "$customerId"}}},\n'
    '  {$sort: {revenue: -1}},\n'
    '  {$group: {_id: "$_id.region", topSku: {$first: "$_id.sku"}, topRevenue: {$first: "$revenue"},\n'
    '            skus: {$sum: 1}, regionRevenue: {$sum: "$revenue"}}},\n'
    '  {$sort: {regionRevenue: -1}}\n'
    f'], {{hint: {{"$native": "MONITOR {PIPELINE_TAG}"}}}}).toArray()')


def pipeline() -> list[dict]:
    """The same pipeline as PIPELINE_MONGOSH, for pymongo."""
    import datetime as dt
    d = lambda s: dt.datetime.fromisoformat(s).replace(tzinfo=dt.timezone.utc)  # noqa: E731
    return [
        {"$match": {"orderDate": {"$gte": d(PIPELINE_FROM), "$lt": d(PIPELINE_TO)},
                    "status": {"$ne": "CANCELLED"}}},
        {"$unwind": "$items"},
        {"$group": {"_id": {"region": "$region", "sku": "$items.sku"},
                    "units": {"$sum": "$items.qty"},
                    "revenue": {"$sum": {"$multiply": ["$items.qty", "$items.price"]}},
                    "customers": {"$addToSet": "$customerId"}}},
        {"$sort": {"revenue": -1}},
        {"$group": {"_id": "$_id.region", "topSku": {"$first": "$_id.sku"}, "topRevenue": {"$first": "$revenue"},
                    "skus": {"$sum": 1}, "regionRevenue": {"$sum": "$revenue"}}},
        {"$sort": {"regionRevenue": -1}},
    ]


MONGOSH = {
    "reset": "// handled by the kit: drops demo indexes, gathers statistics",
    "explain": 'db.orders_demo.find({region: "US-WEST", status: "OPEN"}).sort({orderDate: -1}).limit(25)'
               '.explain("executionStats")',
    "monitor": 'db.orders_demo.find({region: "US-WEST", status: "OPEN"}).sort({orderDate: -1}).limit(25)'
               '.hint({"$native": "MONITOR"}).toArray()',
    "report": "// 1) find the latest monitored execution of our demo statement\n"
              "var mon = db.aggregate([{$sql: `select sql_id, sql_exec_id,\n"
              "    to_char(sql_exec_start, 'YYYY-MM-DD HH24:MI:SS') started from v$sql_monitor\n"
              "  where username = user and px_server# is null\n"
              "    and sql_text like 'select /*+ FIRST_ROWS%from \"' || user || '\".\"orders_demo\"%'\n"
              "  order by sql_exec_start desc, sql_exec_id desc fetch first 1 row only`}]).toArray()[0];\n"
              "print(mon);\n"
              "// 2) pull its SQL Monitor report (text)\n"
              "db.aggregate([{$sql: `select dbms_sqltune.report_sql_monitor(sql_id => '${mon.SQL_ID}',\n"
              "  sql_exec_id => ${mon.SQL_EXEC_ID}, sql_exec_start => to_date('${mon.STARTED}', 'YYYY-MM-DD HH24:MI:SS'),\n"
              "  type => 'TEXT', report_level => 'ALL') as report from dual`}]).forEach(r => print(r.REPORT))",
    "index": 'db.orders_demo.createIndex({region: 1, status: 1, orderDate: -1}, {name: "orders_region_status_date"})',
    "stats": "db.aggregate([{$sql: `begin dbms_stats.gather_table_stats(ownname => user, "
             "tabname => '\"orders_demo\"', no_invalidate => false); end;`}])",
    "explain2": 'db.orders_demo.find({region: "US-WEST", status: "OPEN"}).sort({orderDate: -1}).limit(25)'
                '.explain("executionStats")',
    "monitor2": 'db.orders_demo.find({region: "US-WEST", status: "OPEN"}).sort({orderDate: -1}).limit(25)'
                '.hint({"$native": "MONITOR"}).toArray()',
    "fullscan": 'db.orders_demo.find({region: "US-WEST", status: "OPEN"}).sort({orderDate: -1}).limit(25)'
                '.hint({"$native": "FULL(\\"orders_demo\\") MONITOR"}).toArray()',
    "parallel": 'db.orders_demo.find({region: "US-WEST", status: "OPEN"}).sort({orderDate: -1}).limit(26)'
                '.hint({"$native": "FULL(\\"orders_demo\\") MONITOR", "$service": "MEDIUM"}).toArray()',
    "pipeline": PIPELINE_MONGOSH,
}


def _find(limit: int, hint=None) -> dict:
    q = {"find": COLL, "filter": FILTER, "sort": {"orderDate": -1}, "limit": limit}
    if hint is not None:
        q["hint"] = hint
    return q


def _plan_summary(winning_plan: str) -> str:
    keep = [ln.strip() for ln in winning_plan.splitlines()
            if any(k in ln for k in ("TABLE ACCESS", "INDEX", "PX ", "SORT ORDER BY"))]
    return " | ".join(" ".join(ln.strip("|").split()) for ln in keep[:6])


def _key(r: dict) -> tuple:
    return (r["SQL_EXEC_ID"], r["STARTED"])


def _monitor_rows(db: Database, sql_id: str, exclude: set | None = None) -> list[dict]:
    """One row per execution of sql_id, newest first (by start time - SQL_EXEC_ID is not unique over
    time), coordinator + PX servers aggregated. `exclude`: execution keys seen before."""
    rows = sql_rows(db, f"""
        select sql_id, sql_exec_id, to_char(sql_exec_start, 'YYYY-MM-DD HH24:MI:SS') started,
               max(case when px_server# is null then status end) status,
               -- PX: the coordinator only waits (idle) - its elapsed_time is not the duration.
               -- elapsed_ms = longest process (~wall clock), db_time_ms = sum over coordinator + PX servers
               round(max(elapsed_time)/1000) elapsed_ms, round(sum(elapsed_time)/1000) db_time_ms,
               round(sum(cpu_time)/1000) cpu_ms, sum(buffer_gets) buffer_gets,
               round(sum(physical_read_bytes)/1048576) read_mb, max(px_servers_allocated) px,
               max(case when px_server# is null then
                   regexp_substr(service_name, '_([[:alpha:]]+)\\.adb', 1, 1, null, 1) end) service
        from v$sql_monitor where sql_id = '{check_sql_id(sql_id)}'  -- PX server rows carry no username
          and (username = user or px_server# is not null)
        group by sql_id, sql_exec_id, sql_exec_start order by sql_exec_start desc, sql_exec_id desc""")
    return [r for r in rows if not exclude or _key(r) not in exclude]


def _last_monitor(db: Database, sql_id: str | None = None) -> dict | None:
    if not sql_id:
        from .awr import latest_execution
        ex = latest_execution(db)
        if not ex:
            return None
        sql_id = ex["SQL_ID"]
    rows = _monitor_rows(db, sql_id)
    return rows[0] if rows else None


def _explain(db: Database, hint=None, limit: int = 25) -> dict:
    ex = db.command({"explain": _find(limit, hint), "verbosity": "executionStats"})
    qp = ex.get("queryPlanner", {})
    return {"sql_id": qp.get("sqlid"), "plan": _plan_summary(qp.get("winningPlan", "")),
            "generated_sql": qp.get("generatedSql")}


def _execute(db: Database, hint, limit: int = 25) -> dict:
    """Run the statement and return its own SQL Monitor entry (matched by SQL_ID and start time)."""
    sql_id = _explain(db, hint, limit)["sql_id"]
    seen = {_key(r) for r in _monitor_rows(db, sql_id)} if sql_id else set()
    t = time.perf_counter()
    docs = db.command(_find(limit, hint))["cursor"]["firstBatch"]
    client_ms = round((time.perf_counter() - t) * 1000)
    mon = None
    for _ in range(20):  # v$sql_monitor publishes the finished execution (and its PX rows) with a delay
        rows = _monitor_rows(db, sql_id, seen) if sql_id else []
        if rows and str(rows[0].get("STATUS") or "").startswith("DONE"):
            time.sleep(0.5)                      # let the PX server rows settle, then read once more
            mon = _monitor_rows(db, sql_id, seen)[0]
            break
        mon = rows[0] if rows else mon
        time.sleep(0.5)
    return {"docs": len(docs), "client_ms": client_ms, "sql_id": sql_id, "monitor": mon}


def _pipeline_monitor_rows(db: Database) -> list[dict]:
    rows = sql_rows(db, f"""select sql_id from v$sql_monitor
        where username = user and px_server# is null and sql_text like '%{PIPELINE_TAG}%'
        order by sql_exec_start desc fetch first 1 row only""")
    return _monitor_rows(db, rows[0]["SQL_ID"]) if rows else []


def _run_pipeline(db: Database) -> dict:
    """Run the pipeline once (MONITOR), then return its SQL Monitor summary, the text report and an
    ACTIVE report saved to reports/."""
    seen = {_key(r) for r in _pipeline_monitor_rows(db)}
    t = time.perf_counter()
    docs = list(db[COLL].aggregate(pipeline(), hint={"$native": f"MONITOR {PIPELINE_TAG}"}))
    client_s = round(time.perf_counter() - t, 1)
    mon = None
    for _ in range(20):
        rows = [r for r in _pipeline_monitor_rows(db) if _key(r) not in seen]
        if rows and str(rows[0].get("STATUS") or "").startswith("DONE"):
            mon = rows[0]
            break
        time.sleep(0.5)
    out = {"regions": len(docs), "client_s": client_s,
           "top_region": {k: docs[0][k] for k in ("_id", "topSku", "regionRevenue")} if docs else None,
           "monitor": mon}
    if not mon:
        out["error"] = "no SQL Monitor entry for the pipeline found"
        return out
    from .awr import report_sql, save_sqlmon
    rows = sql_rows(db, report_sql(mon["SQL_ID"], mon["SQL_EXEC_ID"], mon["STARTED"], "TEXT"))
    out["active_report"] = save_sqlmon(db, mon["SQL_ID"], sql_exec_id=mon["SQL_EXEC_ID"], started=mon["STARTED"])
    out["report"] = rows[0]["REPORT"] if rows else ""
    return out


def indexes(db: Database) -> list[str]:
    return [ix["name"] for ix in db[COLL].list_indexes() if ix["name"] != "_id_"]


def step(db: Database, name: str, sql_id: str | None = None) -> dict:
    if name == "reset":
        dropped = []
        for ix in indexes(db):
            db[COLL].drop_index(ix)
            dropped.append(ix)
        sql_rows(db, f"""begin dbms_stats.gather_table_stats(ownname => user, tabname => '"{COLL}"',
                         no_invalidate => false); end;""")
        # the UI counts bottom-up steps as done only after the latest reset
        db.mlg_meta.replace_one({"_id": "demo"}, {"_id": "demo", "resetAt": time.time()}, upsert=True)
        return {"dropped_indexes": dropped, "indexes_now": indexes(db), "stats": "gathered"}
    if name in ("explain", "explain2"):
        return {"indexes": indexes(db), **_explain(db)}
    if name in ("monitor", "monitor2"):
        return _execute(db, {"$native": "MONITOR"})
    if name == "report":
        if sql_id:
            mon = _last_monitor(db, sql_id)
        else:
            rows = sql_rows(db, """select sql_id from v$sql_monitor
                where username = user and px_server# is null
                  and sql_text like 'select /*+ FIRST_ROWS%from "' || user || '"."orders_demo"%'
                order by sql_exec_start desc, sql_exec_id desc fetch first 1 row only""")
            mon = _last_monitor(db, rows[0]["SQL_ID"]) if rows else None
        if not mon:
            return {"error": "no monitored execution of the demo statement - run the MONITOR step first"}
        from .awr import report_sql, save_sqlmon
        rows = sql_rows(db, report_sql(mon["SQL_ID"], mon["SQL_EXEC_ID"], mon["STARTED"], "TEXT"))
        html = save_sqlmon(db, mon["SQL_ID"], sql_exec_id=mon["SQL_EXEC_ID"], started=mon["STARTED"])
        return {"sql_id": mon["SQL_ID"], "sql_exec_id": mon["SQL_EXEC_ID"], "active_report": html,
                "report": rows[0]["REPORT"] if rows else ""}
    if name == "index":
        t = time.perf_counter()
        db[COLL].create_index([("region", 1), ("status", 1), ("orderDate", -1)], name=INDEX)
        return {"index": INDEX, "seconds": round(time.perf_counter() - t, 1), "indexes_now": indexes(db)}
    if name == "stats":
        t = time.perf_counter()
        sql_rows(db, f"""begin dbms_stats.gather_table_stats(ownname => user, tabname => '"{COLL}"',
                         no_invalidate => false); end;""")
        return {"stats": "gathered", "seconds": round(time.perf_counter() - t, 1)}
    if name == "fullscan":
        return _execute(db, {"$native": 'FULL("orders_demo") MONITOR'})
    if name == "parallel":
        # limit 26 -> different SQL text -> fresh cursor parsed under MEDIUM (auto DOP)
        out = _execute(db, {"$native": 'FULL("orders_demo") MONITOR', "$service": "MEDIUM"}, limit=26)
        if not (out.get("monitor") or {}).get("PX"):
            from .workload import db_size
            out["note"] = ("Always Free database: the plan is parallel (DOP 2), but the PX servers were not "
                           "allocated - downgraded to serial; run it again" if db_size(db)[1] else
                           "no PX servers allocated - was the same statement parsed on LOW before? (cursor sharing)")
        return out
    if name == "pipeline":
        return _run_pipeline(db)
    raise ValueError(f"unknown demo step {name!r}; steps: {', '.join(MONGOSH)}")


STEPS = list(MONGOSH)
