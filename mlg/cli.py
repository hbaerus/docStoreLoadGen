"""docStoreLoadGen command line."""
from __future__ import annotations

import argparse
import os
import sys

from . import __version__, config


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="./mlg.sh", description="MongoDB API workload kit for Oracle Autonomous AI "
                                "Database. ./mlg.sh --help shows the commands grouped by lab section.")
    p.add_argument("--version", action="version", version=f"docStoreLoadGen {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("setup", help="idempotent: create/sync app user, grants, ORDS enablement (as ADMIN)")
    s.add_argument("--no-diag", action="store_true", help="skip diagnostics grants (SQL Monitor/ASH/AWR via $sql)")
    s.add_argument("--keep-auto-index", action="store_true", help="do not switch AUTO_INDEX_MODE to OFF")
    sub.add_parser("teardown", help="idempotent: drop app user and everything it owns (as ADMIN)")
    sub.add_parser("doctor", help="pre-flight check of every capability the demo uses")
    sd = sub.add_parser("seed", help="idempotent, deterministic data load (orders, orders_demo)")
    sd.add_argument("--only", choices=["orders", "orders_demo"], help="seed one collection only")
    sd.add_argument("--docs", type=int, help="override document count")
    sd.add_argument("--threads", type=int, default=8)
    sd.add_argument("--force", action="store_true", help="rebuild even if up to date")
    sd.add_argument("--max-seconds", type=float, help="time budget; pause and resume on next run")
    r = sub.add_parser("run", help="background workload (healthy OLTP mix on orders)")
    r.add_argument("--mix", default="oltp")
    r.add_argument("--intensity", choices=["low", "normal", "high"], default=os.environ.get("MLG_INTENSITY", "normal"),
                   help="preset per database CPU: low 700 / normal 1,000 / high 1,250 ops/s per cpu_count "
                        "(8 ECPU, normal: 4,000 ops/s)")
    r.add_argument("--workers", type=int, default=None, help="override the preset")
    r.add_argument("--duration", default=os.environ.get("MLG_DURATION", "10m"), help="e.g. 90s, 10m, 1h")
    r.add_argument("--think-ms", type=float, default=float(os.environ.get("MLG_THINK_MS", 20)),
                   help="mean pause between operations per worker (ignored with --rate)")
    r.add_argument("--rate", type=float, default=None, help="override the preset: target total ops/s")
    inj = sub.add_parser("inject", help="run one problem scenario (A|B|C|D) alongside your background run")
    inj.add_argument("scenario", choices=["A", "B", "C", "D"])
    inj.add_argument("--duration", default="5m")
    tl = sub.add_parser("timeline", help="self-contained: background + baseline -> scenario -> recovery, "
                                         "AWR snapshots and reports per phase")
    tl.add_argument("scenario", choices=["A", "B", "C", "D", "all"],
                    help="one scenario, or all: A, B, C, D one after the other (seeds the backup AWR reports; "
                         "one baseline for all four, copied into each folder)")
    tl.add_argument("--baseline", default="5m")
    tl.add_argument("--problem", default="5m")
    tl.add_argument("--recovery", default="5m")
    hb = sub.add_parser("baseline", help="healthy AWR report: background alone between two snapshots "
                                         "(brings its own background)")
    hb.add_argument("--duration", default="5m", help="time between the two snapshots, at least 5m")
    sub.add_parser("scenarios", help="list scenarios and what to look for")
    dm = sub.add_parser("demo", help="bottom-up demo steps on orders_demo (same as the mongosh commands)")
    dm.add_argument("step", choices=["reset", "explain", "monitor", "report", "index", "explain2",
                                     "monitor2", "fullscan", "parallel", "pipeline", "stats", "show"])
    dm.add_argument("--sql-id")
    sn = sub.add_parser("snapshot", help="take an AWR snapshot now")
    sn.add_argument("--label", default="manual (command line)", help="short description shown in the UI")
    aw = sub.add_parser("awr", help="save an AWR HTML report to reports/")
    aw.add_argument("begin", nargs="?", type=int)
    aw.add_argument("end", nargs="?", type=int)
    sm = sub.add_parser("sqlmon", help="save a SQL Monitor ACTIVE (HTML) report to reports/")
    sm.add_argument("sql_id", nargs="?", help="default: latest monitored statement of the demo user")
    sm.add_argument("--exec-id", type=int, help="SQL_EXEC_ID (with --started: exactly that execution)")
    sm.add_argument("--started", help="SQL_EXEC_START, 'YYYY-MM-DD HH24:MI:SS' (UTC)")
    fx = sub.add_parser("fix", help="apply the fix for a scenario (B: index on items.sku)")
    fx.add_argument("scenario", choices=["B"])
    ui = sub.add_parser("ui", help="start the control-plane web UI")
    ui.add_argument("--port", type=int, default=int(os.environ.get("MLG_UI_PORT", 8080)))
    sub.add_parser("conntest", help="quick test of the connection settings (ADMIN, MongoDB API host)")
    sub.add_parser("cleanup", help="kill the demo user's orphaned transactions (idle, open > 10 s)")
    sub.add_parser("check", help="read-only: is the environment ready for a session? (seconds)")
    sub.add_parser("prepare", help="setup + pre-flight check + load/reset data, stops at the first failure")
    sub.add_parser("reset", help="end of session: seed state, reports archived, UI step status cleared")
    sub.add_parser("uri", help="print the MongoDB API connection URI (for mongosh)")

    a = p.parse_args(argv)
    if a.cmd == "ui":                      # the UI starts without settings - they can be entered there
        from .ui.server import serve
        return serve(config.load(strict=False), a.port)
    cfg = config.load()
    if a.cmd == "conntest":
        from .conntest import run
        return run(cfg)
    if a.cmd == "setup":
        from .admin import setup
        return setup(cfg, diag=not a.no_diag, auto_index_off=not a.keep_auto_index)
    if a.cmd == "teardown":
        from .admin import teardown
        return teardown(cfg)
    if a.cmd == "doctor":
        from .doctor import run
        return run(cfg)
    if a.cmd == "seed":
        from .seed import run
        return run(cfg, a.only, a.docs, a.threads, a.force, a.max_seconds)
    if a.cmd == "cleanup":
        from .cleanup import kill_orphans
        kill_orphans(cfg)
        return 0
    if a.cmd == "check":
        from .check import run
        return run(cfg)
    if a.cmd == "prepare":
        from .prepare import run
        return run(cfg)
    if a.cmd == "reset":
        from .reset import run
        return run(cfg)
    if a.cmd == "run":
        from . import conn, workload
        from .seed import _docs, _seed_value
        db = conn.mdb(cfg)
        cpus, free = workload.require_supported_size(db)
        w, r = workload.background_params(a.intensity, a.workers, a.rate, cpus, free)
        print(f"intensity {a.intensity} on {'Always Free, ' if free else ''}cpu_count {cpus}: "
              f"target {r:,.0f} ops/s, {w} workers")
        print(workload.latency_note(workload.measure_latency(db), w, r))
        summary = workload.run(db, a.mix, w, workload.parse_duration(a.duration),
                               a.think_ms, r, _seed_value(), _docs("orders", None), label="background")
        return 0 if all(o["errors"] == 0 for o in summary["ops"].values()) else 1
    if a.cmd == "baseline":
        from . import conn, scenarios, workload
        from .seed import _docs, _seed_value
        if workload.parse_duration(a.duration) < scenarios.BASELINE_MIN_S:
            print(f"ERROR: the healthy baseline needs at least {scenarios.BASELINE_MIN_S // 60} minutes "
                  f"(got {a.duration}) - shorter windows give a noisy AWR reference")
            return 2
        db = conn.mdb(cfg)
        cpus, free = workload.require_supported_size(db)
        print(workload.latency_note(workload.measure_latency(db),
                                    *workload.background_params(os.environ.get("MLG_INTENSITY", "normal"),
                                                                None, None, cpus, free)))
        return scenarios.healthy_baseline(db, workload.parse_duration(a.duration), _seed_value(), _docs("orders", None),
                                          *workload.background_params(os.environ.get("MLG_INTENSITY", "normal"),
                                                                      None, None, cpus, free))
    if a.cmd in ("inject", "timeline", "scenarios"):
        from . import conn, scenarios, workload
        from .seed import _docs, _seed_value
        if a.cmd == "scenarios":
            for sc in scenarios.SCENARIOS.values():
                scenarios.describe(sc)
            print("Always Free databases use their own variants of A and D (see scenarios.FREE_STREAMS).")
            return 0
        db, seed, docs = conn.mdb(cfg), _seed_value(), _docs("orders", None)
        cpus, free = workload.require_supported_size(db)
        lat = workload.measure_latency(db)
        print(workload.latency_note(lat, *workload.background_params(os.environ.get("MLG_INTENSITY", "normal"),
                                                                     None, None, cpus, free))
              if a.cmd == "timeline" else workload.latency_note(lat))
        from .cleanup import kill_orphans
        if a.cmd == "timeline" and a.scenario == "all":
            keys = ["A", "B", "C", "D"]
            shared: dict = {}               # A's baseline AWR report, reused by B, C and D
            for n, k in enumerate(keys, 1):
                print(f"\n[timeline] run {n}/{len(keys)} scenario {k}", flush=True)
                print(f"===== self-running scenario {k} ({n} of {len(keys)}) =====", flush=True)
                rc = scenarios.timeline(conn.mdb(cfg), k, workload.parse_duration(a.baseline),
                                        workload.parse_duration(a.problem), workload.parse_duration(a.recovery),
                                        seed, docs, *workload.background_params(
                                            os.environ.get("MLG_INTENSITY", "normal"), None, None, cpus, free),
                                        cpus=cpus, free=free, shared_baseline=shared)
                if k == "C":
                    print("\nchecking for orphaned transactions (idle > 10 s):")
                    kill_orphans(cfg, min_age_s=10, sweep_s=15)
                if rc:
                    print(f"\nstopped after scenario {k} - the remaining ones were not run", flush=True)
                    return rc
            print("\nall four self-running scenarios done - backup AWR reports in reports/timelines/", flush=True)
            return 0
        try:
            if a.cmd == "inject":
                return scenarios.inject(db, a.scenario, workload.parse_duration(a.duration), seed, docs, cpus, free)
            return scenarios.timeline(db, a.scenario, workload.parse_duration(a.baseline),
                                  workload.parse_duration(a.problem), workload.parse_duration(a.recovery),
                                  seed, docs, *workload.background_params(
                                      os.environ.get("MLG_INTENSITY", "normal"), None, None, cpus, free),
                                  cpus=cpus, free=free)
        finally:
            if a.scenario == "C":           # the only scenario with multi-statement transactions
                # C ramps down (every transaction commits) and disconnects. Safety net only: a transaction
                # idle for 10+ s cannot be ours - the background's last milliseconds, C's ~0.05 s.
                # Never younger: the API's pooled sessions are shared with the background workload.
                print("\nchecking for orphaned transactions (idle > 10 s):")
                kill_orphans(cfg, min_age_s=10, sweep_s=15)
    if a.cmd == "demo":
        import json as _json
        from . import conn, demo
        db = conn.mdb(cfg)
        if a.step == "show":
            for k, v in demo.MONGOSH.items():
                print(f"{k:<9} {v}")
            return 0
        print(f"mongosh equivalent:\n  {demo.MONGOSH[a.step]}\n")
        if a.step in ("explain", "explain2"):
            # show exactly what the presenter sees in mongosh: run the snippet in mongosh itself
            import shutil
            import subprocess
            conn.mongo(cfg)                          # settles loadBalanced true/false
            if shutil.which("mongosh"):
                uri = cfg.mongo_uri(bool(conn.load_balanced_used()))
                p = subprocess.run(["mongosh", uri, "--quiet", "--eval", demo.MONGOSH[a.step]],
                                   capture_output=True, text=True, timeout=120)
                print(p.stdout.rstrip() or p.stderr.rstrip())
                if p.returncode:
                    return p.returncode
            else:                                    # no mongosh (local run): the full document via pymongo
                from bson import json_util
                print(json_util.dumps(demo.explain_doc(db), indent=2))
            return 0
        res = demo.step(db, a.step, a.sql_id)
        if "report" in res:
            print(res["report"])
            res = {k: v for k, v in res.items() if k != "report"}
        print(_json.dumps(res, indent=2, default=str))
        return 1 if "error" in res else 0
    if a.cmd in ("snapshot", "awr", "sqlmon"):
        from . import awr, conn
        db = conn.mdb(cfg)
        if a.cmd == "snapshot":
            print(f"AWR snapshot {awr.snapshot(db, a.label)} created: {a.label}")
            return 0
        if a.cmd == "awr":
            b, e = a.begin, a.end
            if b is None or e is None:
                rows = conn.sql_rows(db, """select snap_id from dba_hist_snapshot
                    where dbid = (select con_dbid from v$database) order by snap_id desc fetch first 2 rows only""")
                e, b = rows[0]["SNAP_ID"], rows[1]["SNAP_ID"]
            b, e = sorted((int(b), int(e)))
            if b == e:
                print("ERROR: begin and end snapshot must differ")
                return 1
            have = {r["SNAP_ID"] for r in conn.sql_rows(db, f"""select snap_id from dba_hist_snapshot
                where dbid = (select con_dbid from v$database) and snap_id in ({b}, {e})""")}
            missing = [str(x) for x in (b, e) if x not in have]
            if missing:
                print(f"ERROR: snapshot {', '.join(missing)} not found in AWR of this database")
                return 1
            print(f"AWR report {b}-{e} written to {awr.save_report(db, b, e, 'manual')}")
            return 0
        path = awr.save_sqlmon(db, a.sql_id, sql_exec_id=a.exec_id, started=a.started)
        print(f"SQL Monitor report written to {path}")
        return 0
    if a.cmd == "fix":
        from . import conn, scenarios
        from .cleanup import kill_orphans
        kill_orphans(cfg, quiet=True)   # a transaction left open (e.g. interrupted scenario C) blocks createIndex
        secs = scenarios.create_sku_index(conn.mdb(cfg))
        print(f"index {scenarios.SKU_INDEX} created in {secs:.1f} s (remove with: mlg seed)")
        return 0
    if a.cmd == "uri":
        print(cfg.mongo_uri(cfg.load_balanced != "false"))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
