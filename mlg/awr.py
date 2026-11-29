"""AWR snapshots and reports, driven entirely through the MongoDB API ($sql)."""
from __future__ import annotations

import os
import re
import time

from pymongo.database import Database

from .conn import sql_rows

# The same operations as mongosh snippets (shown in the UI and the runbook).
MONGOSH_SNAPSHOT = (
    "// take an AWR snapshot (same as DBMS_WORKLOAD_REPOSITORY.CREATE_SNAPSHOT in SQL)\n"
    "db.aggregate([{$sql: `begin dbms_workload_repository.create_snapshot; end;`}]).toArray();\n"
    "// list the latest snapshots - on Autonomous, AWR lives in the PDB: use CON_DBID\n"
    "db.aggregate([{$sql: `select snap_id, end_interval_time from dba_hist_snapshot\n"
    "  where dbid = (select con_dbid from v$database)\n"
    "  order by snap_id desc fetch first 3 rows only`}])")

MONGOSH_REPORT = (
    "// AWR report (text) between the two most recent snapshots\n"
    "var s = db.aggregate([{$sql: `select snap_id from dba_hist_snapshot\n"
    "  where dbid = (select con_dbid from v$database)\n"
    "  order by snap_id desc fetch first 2 rows only`}]).toArray();\n"
    "db.aggregate([{$sql: `select output from table(dbms_workload_repository.awr_report_text(\n"
    "  (select con_dbid from v$database), (select instance_number from v$instance),\n"
    "  ${s[1].SNAP_ID}, ${s[0].SNAP_ID}))`}]).forEach(r => print(r.OUTPUT ?? ''))")


LABELS = "mlg_snapshots"   # snap_id -> short description, written by the kit

# Values that end up inside $sql text are checked first (they can come from the UI or the command line).
_SQL_ID = re.compile(r"[0-9a-z]{13}")
_STARTED = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
REPORT_TYPES = ("TEXT", "HTML", "ACTIVE")


def check_sql_id(sql_id: str) -> str:
    if not _SQL_ID.fullmatch(str(sql_id)):
        raise ValueError(f"not a SQL_ID: {str(sql_id)[:40]!r} (13 characters, 0-9 and a-z)")
    return str(sql_id)


def check_started(started: str) -> str:
    if not _STARTED.fullmatch(str(started)):
        raise ValueError(f"not a start time: {str(started)[:40]!r} (YYYY-MM-DD HH24:MI:SS)")
    return str(started)


def snapshot(db: Database, label: str | None = None) -> int:
    """Create an AWR snapshot, record its description (if any) and return its snap_id."""
    sql_rows(db, "begin dbms_workload_repository.create_snapshot; end;")
    rows = sql_rows(db, """select max(snap_id) as snap_id from dba_hist_snapshot
                           where dbid = (select con_dbid from v$database)""")
    sid = int(rows[0]["SNAP_ID"])
    if label:
        label_snapshot(db, sid, label)
    return sid


def label_snapshot(db: Database, snap_id: int, label: str) -> None:
    db[LABELS].replace_one({"_id": int(snap_id)},
                           {"_id": int(snap_id), "label": label.strip()[:80], "at": time.time()}, upsert=True)


def labels(db: Database) -> dict[int, str]:
    return {d["_id"]: d.get("label", "") for d in db[LABELS].find()}


def report_html(db: Database, begin_snap: int, end_snap: int) -> str:
    rows = sql_rows(db, f"""
        select output from table(dbms_workload_repository.awr_report_html(
            (select con_dbid from v$database), (select instance_number from v$instance),
            {int(begin_snap)}, {int(end_snap)}))""")
    return "\n".join((r.get("OUTPUT") or "") for r in rows)


def save_report(db: Database, begin_snap: int, end_snap: int, name: str,
                reports_dir: str = "reports", path: str | None = None) -> str:
    path = path or os.path.join(reports_dir, f"awr-{time.strftime('%Y%m%d-%H%M')}-{name}-{begin_snap}-{end_snap}.html")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(report_html(db, begin_snap, end_snap))
    return path


def latest_execution(db: Database, sql_id: str | None = None) -> dict | None:
    """Newest monitored execution (by start time) of sql_id - or of any statement of the demo user.
    SQL_EXEC_ID alone is not unique over time: the counter starts again when a cursor is reloaded,
    so an old execution can carry a higher id than the newest one."""
    cond = f"and sql_id = '{check_sql_id(sql_id)}'" if sql_id else ""
    rows = sql_rows(db, f"""select sql_id, sql_exec_id, to_char(sql_exec_start, 'YYYY-MM-DD HH24:MI:SS') started
                           from v$sql_monitor where username = user and px_server# is null {cond}
                           order by sql_exec_start desc, sql_exec_id desc fetch first 1 row only""")
    return rows[0] if rows else None


def report_sql(sql_id: str, sql_exec_id: int, started: str, kind: str) -> str:
    """dbms_sqltune.report_sql_monitor for exactly one execution (id + start time)."""
    check_sql_id(sql_id)
    check_started(started)
    if kind not in REPORT_TYPES:
        raise ValueError(f"report type must be one of {REPORT_TYPES}")
    return (f"select dbms_sqltune.report_sql_monitor(sql_id => '{sql_id}', sql_exec_id => {int(sql_exec_id)}, "
            f"sql_exec_start => to_date('{started}', 'YYYY-MM-DD HH24:MI:SS'), type => '{kind}', "
            f"report_level => 'ALL') as report from dual")


def save_sqlmon(db: Database, sql_id: str | None = None, reports_dir: str = "reports",
                sql_exec_id: int | None = None, started: str | None = None) -> str:
    """SQL Monitor ACTIVE report (HTML; the browser loads Oracle's viewer scripts from the web) for one
    execution: the given one, else the newest of sql_id, else the newest of the demo user."""
    if not (sql_id and sql_exec_id and started):
        ex = latest_execution(db, sql_id)
        if not ex:
            raise RuntimeError("no monitored SQL for this user yet")
        sql_id, sql_exec_id, started = ex["SQL_ID"], ex["SQL_EXEC_ID"], ex["STARTED"]
    rows = sql_rows(db, report_sql(sql_id, sql_exec_id, started, "ACTIVE"))
    os.makedirs(reports_dir, exist_ok=True)
    path = os.path.join(reports_dir, f"sqlmon-{time.strftime('%Y%m%d-%H%M%S')}-{sql_id}-{sql_exec_id}.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(rows[0]["REPORT"] if rows else "")
    return path
