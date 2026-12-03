"""Guided demo flow and action catalogue for the control-plane UI.

Every action maps 1:1 to an `mlg` command line (shown in the UI), which is also
what the written runbook uses.
"""
from __future__ import annotations

import shlex

from .. import awr, config, demo, scenarios, workload

D = demo.MONGOSH


def _dur(p: dict, default: str) -> str:
    v = str(p.get("duration") or default).strip()
    return v if v[-1:] in "smh" or v.isdigit() else default


ACTIONS: dict[str, dict] = {
    "conntest": {"slot": "maintenance", "title": "Connection test", "args": lambda p: ["conntest"]},
    "doctor":   {"slot": "maintenance", "title": "Pre-flight check", "args": lambda p: ["doctor"]},
    "setup":    {"slot": "maintenance", "title": "Setup schema", "args": lambda p: ["setup"]},
    "seed":     {"slot": "maintenance", "title": "Load / reset data", "args": lambda p: ["seed"]},
    "seed_force": {"slot": "maintenance", "title": "Rebuild data from scratch",
                   "args": lambda p: ["seed", "--force"]},
    "teardown": {"slot": "maintenance", "title": "Teardown", "args": lambda p: ["teardown"]},
    "check":    {"slot": "maintenance", "title": "Check: environment ready?", "args": lambda p: ["check"]},
    "prepare":  {"slot": "maintenance", "title": "Prepare: setup, pre-flight, load/reset data",
                 "args": lambda p: ["prepare"]},
    "reset":    {"slot": "maintenance", "title": "Reset the environment", "args": lambda p: ["reset"]},
    "bg_start": {"slot": "background", "title": "Background workload",
                 "args": lambda p: ["run", "--duration", _dur(p, "60m"),
                                    "--intensity", p.get("intensity") if p.get("intensity") in ("low", "normal", "high")
                                    else "normal"]},
    "snapshot": {"slot": "panel", "title": "AWR snapshot",
                 "args": lambda p: ["snapshot", "--label", (str(p.get("label") or "").strip() or "manual (UI)")[:80]]},
    "awr_last": {"slot": "panel", "title": "AWR report",
                 "args": lambda p: ["awr"] + ([str(int(p["begin"])), str(int(p["end"]))]
                                              if p.get("begin") and p.get("end") else [])},
    "sqlmon":   {"slot": "panel", "title": "SQL Monitor active report",
                 "args": lambda p: ["sqlmon"] + ([p["sql_id"]] if p.get("sql_id") else [])
                 + (["--exec-id", str(int(p["exec_id"])), "--started", str(p["started"])]
                    if p.get("exec_id") and p.get("started") else [])},
    "fix_B":    {"slot": "maintenance", "title": "Fix scenario B: create index on items.sku",
                 "args": lambda p: ["fix", "B"]},
}
for _s in demo.STEPS:
    ACTIONS[f"demo_{_s}"] = {"slot": "demo", "title": f"Demo step: {_s}",
                             "args": (lambda s: lambda p: ["demo", s] + (["--sql-id", p["sql_id"]]
                                                                        if p.get("sql_id") else []))(_s)}
for _k in scenarios.SCENARIOS:
    ACTIONS[f"inject_{_k}"] = {"slot": "scenario", "title": f"Scenario {_k}",
                               "args": (lambda k: lambda p: ["inject", k, "--duration", _dur(p, "5m")])(_k)}
    ACTIONS[f"timeline_{_k}"] = {"slot": "scenario", "title": f"Scenario {_k} (self-running)",
                                 "args": (lambda k: lambda p: ["timeline", k, "--baseline", _dur(p, "5m"),
                                                               "--problem", _dur(p, "5m"), "--recovery", "5m"])(_k)}
ACTIONS["healthy_baseline"] = {"slot": "scenario", "title": "Healthy baseline AWR report",
                               "args": lambda p: ["baseline", "--duration", _dur(p, "5m")]}
ACTIONS["timeline_all"] = {"slot": "scenario", "title": "All four scenarios (self-running)",
                           "args": lambda p: ["timeline", "all", "--baseline", _dur(p, "5m"),
                                              "--problem", _dur(p, "5m"), "--recovery", "5m"]}


def _step(id, title, say, action=None, mongosh=None, expect=None, checks=(), params=None, danger=False,
          verify=(), form=None, warn=()):
    """checks = preconditions; verify = postconditions proving the step is done (state-based,
    so it also works when the presenter types the command in mongosh). Without verify, a step
    is done when its action last succeeded (bottom-up steps: since the latest demo reset).
    warn = display only: a done step whose warn checks do not all hold is shown yellow; its status
    (and with it the Prepare gate) stays 'done'."""
    return {"id": id, "title": title, "say": say, "action": action, "mongosh": mongosh, "expect": expect,
            "checks": list(checks), "verify": list(verify), "warn": list(warn), "params": params or {}, "danger": danger, "form": form,
            "cli": ("./mlg.sh " + shlex.join(ACTIONS[action]["args"](params or {}))) if action else None}


def catalogue() -> list[dict]:
    sc = scenarios.SCENARIOS
    return [
        {"section": "Welcome", "steps": [
            _step("intro", "About this kit",
                  "What docStoreLoadGen is, what you need and what it demonstrates.", form="intro"),
        ]},
        {"section": "0 · Connection", "steps": [
            _step("c-config", "Database connection",
                  "Requires an Autonomous AI Database 26ai with 4 or 8 ECPU (8 recommended) and compute auto "
                  "scaling off - the workload is sized from the database's CPU count and was measured on exactly "
                  "these two sizes. An Always Free database also works, with its own measured workload profile but without "
                  "any performance guarantees. Enter the connection details (stored in .env next to mlg.sh, never in the "
                  "repository), then test them. Passwords are write-only here: leave a password field empty to "
                  "keep the stored value.", "conntest", form="settings", verify=["ecpu_ok"],
                  warn=["db_ready", "not_always_free", "db_near"]),
        ]},
        {"section": "1 · Prepare", "steps": [
            _step("p-setup", "Set up the demo schema",
                  "Creates the demo user, or - if it already exists - sets its password to the one from step 0: the "
                  "user existing does not mean its password is known. Then grants and ORDS enablement as ADMIN, and "
                  "a login as the demo user to prove the password. Safe to run any time. Comes before the "
                  "pre-flight check, which logs in as the demo user.",
                  "setup", verify=["db_ready"]),
            _step("p-doctor", "Pre-flight check",
                  "Verifies connectivity, latency and every database capability the demo relies on. "
                  "All lines should be PASS.", "doctor"),
            _step("p-seed", "Load or reset the data",
                  "Brings `orders` (1M) and `orders_demo` (2M) to the seeded state: loads if needed (~6 min first "
                  "time), removes documents and indexes added by earlier runs, gathers statistics. That also "
                  "leaves `orders_demo` without a secondary index - the clean starting point of the bottom-up "
                  "demo. Runs setup and the pre-flight check first, so you can jump straight here: when it "
                  "succeeds, all Prepare steps are done. Background and scenarios must be stopped (it trims `orders`).",
                  "prepare", checks=["bg_stopped", "scenario_stopped"],
                  verify=["seeded", "orders_clean", "demo_clean", "demo_was_reset"]),
            _step("p-check", "Check that the environment is ready",
                  "Read-only, takes seconds: connection and size, demo user and grants, automatic indexing off, "
                  "seeded data without leftovers, clean bottom-up state, nothing running. If everything passes, "
                  "all Prepare steps are done and you can start - typically after restarting the UI. If not, the "
                  "output names the step above to run. (The capability tests live in the pre-flight check.)",
                  "check", warn=["db_near"]),
        ]},
        {"section": "2 · Bottom-up: one statement", "steps": [
            _step("b-explain", "Look at the plan from mongosh",
                  "One MongoDB query, translated to SQL. explain() shows the generated SQL, the SQL_ID and the "
                  "Oracle plan. Point out TABLE ACCESS STORAGE FULL and the SORT.",
                  "demo_explain", D["explain"], "TABLE ACCESS STORAGE FULL on orders_demo, a SQL_ID",
                  ["demo_clean"]),
            _step("b-monitor", "Run it with the MONITOR hint",
                  "The full scan takes ~0.25-0.6 s - below the 5 s auto-monitoring threshold - so we ask for SQL "
                  "Monitor explicitly with the $native MONITOR hint. Then open Performance Hub -> SQL Monitoring.",
                  "demo_monitor", D["monitor"], "a new row in SQL Monitoring; ~280k buffer gets, ~2.2 GB read",
                  ["demo_clean"], verify=["demo_monitored"]),
            _step("b-report", "Show the SQL Monitor report",
                  "Three ways to the same report: Performance Hub -> SQL Monitoring -> newest SQL_ID; or from "
                  "mongosh with the two-step snippet below (it looks up the SQL_ID itself); or Run it here - "
                  "prints the text report and saves the interactive HTML report under Reports.",
                  "demo_report", D["report"], "plan statistics: nearly all time in TABLE ACCESS STORAGE FULL"),
            _step("b-index", "Create the index",
                  "Create the index from mongosh. The API builds a multivalue index ($ora:orders_demo.<name>) - "
                  "fields could be arrays. Takes ~10-20 s on 2M documents.",
                  "demo_index", D["index"], "index orders_region_status_date present", verify=["demo_indexed"]),
            _step("b-stats", "Gather optimizer statistics",
                  "The new multivalue index adds hidden virtual columns without statistics. Without this step the "
                  "first parse samples the 2M-document collection dynamically (~4 s, ~570k buffer gets) - the "
                  "plan note says 'dynamic statistics used'. Lesson: after creating an index on a large "
                  "collection, gather statistics. (Optional: skip it once to show the effect.)",
                  "demo_stats", D["stats"], "statistics gathered in ~5 s", ["demo_indexed"],
                  verify=["demo_stats_fresh"]),
            _step("b-explain2", "Plan and statistics again",
                  "Same query: now INDEX RANGE SCAN (MULTI VALUE) and no SORT - the index delivers the order, "
                  "COUNT STOPKEY stops after 25 rows.",
                  "demo_monitor2", D["monitor2"], "~30 buffer gets, a few ms", ["demo_indexed"]),
            _step("b-fullscan", "Hint back to a full scan",
                  'A hint in action: FULL("orders_demo") through $native (quoted, case-sensitive). '
                  'The MongoDB-native {"$natural": 1} works as well.',
                  "demo_fullscan", D["fullscan"], "TABLE ACCESS STORAGE FULL despite the index", ["demo_indexed"]),
            _step("b-parallel", "Same query on the MEDIUM service",
                  "$service: MEDIUM switches the consumer group; MEDIUM uses automatic DOP. Note the limit 26: "
                  "cursors are shared across services, so the identical statement would reuse the serial cursor "
                  "parsed on LOW. A different statement text gets a fresh cursor -> parallel plan. Do not promise a "
                  "speedup: the serial scan runs in ~0.25-0.6 s, PX start-up eats the gain at this size. The point "
                  "is the mechanics: service, consumer group, PX servers in the SQL Monitor report. Always Free database: the "
                  "plan is parallel (DOP 2), but PX servers are not always allocated (downgraded to serial); run it "
                  "again or show the plan's DOP. With PX it is not faster there either (2 CPUs).",
                  "demo_parallel", D["parallel"], "service MEDIUM, PX servers allocated (auto DOP; 2 CPUs: DOP 2, 4 CPUs: DOP 4)",
                  verify=["demo_px"]),
            _step("b-pipeline", "A richer plan: an aggregation pipeline",
                  "One more statement, only to show a multi-step plan in SQL Monitor: two weeks of orders, "
                  "$unwind of the items array, $group by region and SKU, then by region. Each pipeline stage "
                  "maps to a plan line: $match -> TABLE ACCESS STORAGE FULL, $unwind -> NESTED LOOPS with "
                  "JSON EXPAND ARRAY EVALUATION (executed once per order), the two $group stages -> SORT GROUP BY, "
                  "$sort -> SORT ORDER BY. Runs ~25 s on LOW (serial, all CPU): open it in Performance Hub -> SQL Monitoring while it "
                  "runs to watch the plan lines progress. Then compare estimated and actual rows, and see where the "
                  "time goes (Activity column: the group stages, not the scan). The report is saved to Reports.",
                  "demo_pipeline", D["pipeline"],
                  "8 regions after ~25 s; SQL Monitor: JSON EXPAND ARRAY EVALUATION with ~57k executions, "
                  "~172k items into the first SORT GROUP BY, most activity in the two SORT GROUP BY lines"),
            _step("b-reset", "Reset the bottom-up demo (to repeat it)",
                  "Use it to run the bottom-up part again in the same session: drops the "
                  "index on `orders_demo` and gathers statistics. Touches only `orders_demo`, so the background "
                  "workload can keep running.",
                  "demo_reset", expect="orders_demo without secondary index, statistics gathered"),
        ]},
        {"section": "3 · Top-down: the system", "steps": [
            _step("t-baseline", "Healthy baseline AWR report",
                  "Your plan B for the healthy system: an AWR report you can always open, even without running "
                  "anything live. Runs the background workload alone for the given time (at least 5 min) between two AWR "
                  "snapshots - the first one after a 15 s warm-up, so the ramp-up stays out of the window - "
                  "then writes the AWR report of that window - the healthy reference to compare the scenarios with. "
                  "Brings its own background (stop yours first); the report appears under Reports and is kept in "
                  "reports/timelines/healthy/ (listed below; survives UI restarts and reset). Performance Hub -> ASH Analytics meanwhile: CPU plus "
                  "a little Commit (log file sync); SQL Monitoring: nothing - OLTP statements are far below 5 s.",
                  "healthy_baseline", checks=["bg_stopped"], params={"duration": "5m"}),
            _step("t-healthy", "Collect an AWR snapshot",
                  "A tool for this whole section, not a step in the sequence: take a snapshot whenever you want "
                  "to open or close an AWR window - before a scenario, after it, after the fix. Same as 'Snapshot "
                  "now' in the AWR panel (where you can name it); Autonomous also snapshots hourly on its own.",
                  "snapshot", awr.MONGOSH_SNAPSHOT, "a new snap_id at the bottom of the list",
                  params={"label": "start of AWR window"}),
            _step("t-bg", "Start the background workload",
                  "A healthy OLTP mix on `orders`, sized to the database's cpu_count: normal = 1,000 ops/s per CPU "
                  "(~43% CPU). 8 ECPU (cpu_count 4): 4,000 ops/s, Performance Hub ~1.5 average active sessions. "
                  "4 ECPU: 2,000 ops/s, ~0.55. low = 700/s per CPU, high = 1,250/s per CPU (less headroom for "
                  "the scenarios). Tick 'Maximum Threads' in Performance Hub to show the CPU capacity line. "
                  "DB time per operation is ~0.1-0.2 ms; the ~11 ms the client sees is network + API layer.",
                  "bg_start", verify=["bg_running"], params={"duration": "60m", "intensity": "normal"}),
            *[x for k, s in sc.items() for x in (
                [_step(f"t-{k}", f"Scenario {k}: {s.title}",
                       f"Look for: {s.look_for}  Fix: {s.fix}  Find its statements in AWR / SQL Monitor by the tag "
                       f"in the SQL text: {', '.join(sorted({m.split()[-1] for m in (st.marker for st in s.streams) if m}))}.",
                       f"inject_{k}",
                       checks=["bg_running"], params={"duration": "5m"})]
                + ([_step("t-fixB", "Fix scenario B live",
                          "Create the multivalue index on items.sku while scenario B runs and watch the SQL drop out of "
                          "the top of ASH Analytics. `Load or reset the data` removes it again.",
                          "fix_B", 'db.orders.createIndex({"items.sku": 1}, {name: "orders_items_sku"})',
                          verify=["sku_indexed"])] if k == "B" else []))],
            _step("t-awr", "AWR report",
                  "Take a second snapshot after the scenario: in the AWR snapshots panel, give it a short "
                  "description (e.g. 'after scenario B') and press Snapshot now. Then pick the two snapshots "
                  "there (from / to) and Create - or Run it here for the last two. The HTML report appears "
                  "under Reports; the mongosh snippet prints the text version of the last two. Walk through "
                  "Report Summary (DB Time, DB CPU), Top Foreground Events, SQL ordered by Elapsed Time / "
                  "Executions.",
                  "awr_last", awr.MONGOSH_REPORT, "an AWR report for the window between the two snapshots"),
        ]},
        {"section": "4 · Self-running timelines", "steps": [
            _step("x-all", "All four scenarios - seed the backup reports",
                  "Your plan B for the scenarios: AWR reports of A, B, C and D you can open without running a "
                  "scenario live. Runs the self-running timelines one after the other, without asking: each "
                  "with its own background, baseline, scenario and recovery, AWR snapshots and one AWR report per "
                  "phase in its scenario folder (listed below; survives UI restarts and reset). Only A runs the baseline; "
                  "its report is copied into the folders of B, C and D. ~50 min with the default 5 min baseline / "
                  "5 min scenario / 5 min recovery. Stop the background first. Stopping it ends the current "
                  "scenario cleanly (final snapshot, reports) and skips the rest.",
                  "timeline_all", checks=["bg_stopped"], params={"duration": "5m"}),
            *[_step(f"x-{k}", f"Scenario {k}",
                  ("Runs unattended: background throughout, baseline -> scenario B without index -> index "
                   "build on items.sku while B keeps running -> scenario B with index (5 min); the index is "
                   "dropped again at the end. "
                   if k == "B" else
                   "Runs unattended: background throughout, baseline -> scenario -> recovery. ")
                  + "AWR snapshot at every boundary and one AWR report per phase, written to this scenario's folder "
                  "reports/timelines/scenario-X/ (listed below) - your backup if a scenario cannot run live. "
                  "Stop the background "
                  "first - the timeline brings its own.", f"timeline_{k}", checks=["bg_stopped"],
                  params={"duration": "5m"}) for k in sc],
        ]},
        {"section": "5 · Wrap-up", "steps": [
            _step("w-reset", "Reset the environment",
                  "Stop background and scenarios first. Restores data and indexes to the seeded state, moves "
                  "everything in Reports to reports/archive/<timestamp>/ and runs "
                  "the pre-flight check. Afterwards all Prepare steps are green and everything else starts "
                  "from scratch - ready for the next session.", "reset",
                  checks=["bg_stopped", "scenario_stopped"]),
            _step("w-teardown", "Teardown",
                  "Drops the demo user and all its data. Only when you are done with the database.",
                  "teardown", danger=True),
        ]},
    ]


def _near(db: dict) -> list:
    """Client latency to the MongoDB API (median of the UI's last pings) vs. the latency the kit was measured at."""
    ms = db.get("rtt_median_ms") if db.get("ok") else None
    if ms is None:
        return [True, "client latency: not measured yet", None]
    if ms <= workload.CALIBRATED_LATENCY_MS:
        return [True, f"client latency to the MongoDB API ~{ms:.0f} ms", None]
    return [False, f"client latency to the MongoDB API ~{ms:.0f} ms - the kit was measured at ~10 ms: the background "
                   "stays below its target and the scenarios are weaker than in the runbook. Use a database in a "
                   "region close to this client", None]


def evaluate(db: dict, jobs: dict) -> dict:
    """Named checks shown next to each step: {name: [ok, message, fix_action|None]}."""
    slots = jobs.get("slots", {})
    running = {s for s, j in slots.items() if j.get("running")}
    colls = db.get("collections", {}) if db.get("ok") else {}
    od = colls.get("orders_demo", {})
    o = colls.get("orders", {})
    demo_ix = od.get("indexes", [])
    d = db.get("demo", {}) if db.get("ok") else {}
    reset_at = d.get("reset_at") or 0
    last = d.get("last_exec") or {}
    after_reset = bool(reset_at) and bool(last) and (last.get("STARTED") or 0) >= reset_at - 5
    analyzed, ix_created = d.get("ANALYZED"), d.get("INDEX_CREATED")
    cpus = db.get("cpu_count")
    size_ok, size_msg = config.ecpu_check(cpus, "f" if db.get("free") else None) if cpus else (False, "database size unknown (no ADMIN connection)")
    c = {
        "ecpu_ok": [size_ok, f"Always Free (cpu_count {cpus})" if size_ok and db.get("free") else size_msg, None],
        "not_always_free": [not db.get("free"), config.FREE_WARNING if db.get("free") else "not an Always Free database",
                            None],
        "demo_was_reset": [bool(reset_at), "bottom-up demo reset recorded" if reset_at
                           else "no demo reset recorded yet", "demo_reset"],
        "demo_monitored": [after_reset, "monitored execution of the demo query since the reset"
                           if after_reset else "no monitored demo execution since the reset", None],
        "demo_stats_fresh": [bool(analyzed and ix_created and analyzed >= ix_created),
                             "statistics newer than the index" if analyzed and ix_created and analyzed >= ix_created
                             else "statistics older than the index (or no index)", "demo_stats"],
        "demo_px": [after_reset and (bool(last.get("PX")) or bool(db.get("free")))
                    and "medium" in str(last.get("SERVICE", "")).lower(),
                    "latest demo execution ran on MEDIUM (Always Free: PX may be downgraded to serial)" if db.get("free")
                    else "latest demo execution ran on MEDIUM with PX servers", None],
        "sku_indexed": ["orders_items_sku" in o.get("indexes", []), "index orders_items_sku present", "fix_B"],
        "db_near": _near(db),
        "db_ready": [bool(db.get("ok")), "database reachable as demo user" if db.get("ok")
                     else f"not reachable: {db.get('error', '')[:120]}", "setup"],
        "seeded": [all((colls.get(n, {}).get("meta") or {}).get("status") == "complete"
                       for n in ("orders", "orders_demo")),
                   "orders and orders_demo fully loaded", "seed"],
        "orders_clean": [bool(o) and not o.get("extra_docs")
                         and set(o.get("indexes", [])) == {"orders_cust_date", "orders_orderno"},
                         "orders has exactly the seeded documents and indexes", "seed"],
        "demo_clean": [bool(od) and not demo_ix, "orders_demo has no secondary index"
                       if not demo_ix else f"orders_demo has {demo_ix}", "demo_reset"],
        "demo_indexed": [demo.INDEX in demo_ix, f"index {demo.INDEX} present", "demo_index"],
        "bg_running": ["background" in running, "background workload running", "bg_start"],
        "bg_stopped": ["background" not in running, "background workload stopped", None],
        "scenario_stopped": ["scenario" not in running, "no scenario running", None],
    }
    return c


BOTTOM_UP = {"demo_explain", "demo_monitor", "demo_report", "demo_index", "demo_stats", "demo_explain2",
             "demo_monitor2", "demo_fullscan", "demo_parallel", "demo_pipeline"}


PREPARE = ["c-config", "p-setup", "p-doctor", "p-seed", "p-check"]   # all marked done once prepared
CHAIN = ["c-config", "p-setup", "p-doctor", "p-seed"]                 # the step-by-step order
PREPARE_ACTIONS = {"conntest", "check", "setup", "doctor", "prepare"}  # allowed before Prepare is complete
ALWAYS_ACTIONS = PREPARE_ACTIONS | {"reset", "teardown"}            # ... plus wrap-up: reset and teardown


def is_prepared(st: dict) -> bool:
    return all(st.get(sid) == "done" for sid in PREPARE)


def status(db: dict, jobs: dict, epoch: float = 0.0, checks_out: dict | None = None,
           latch: float | None = None) -> dict:
    """Per step: done | running | blocked | ready.

    * Fresh UI start (or new settings) = `epoch`: everything starts grey.
    * Connection + Prepare are a chain: a step is done only if it succeeded in this session after
      the previous step was done (and its database checks hold).
    * The wrap-up reset (`mlg reset`) completes the whole chain in one go.
    * Every other step stays grey until the chain is complete; after that the usual rules apply,
      counting only runs after that point (bottom-up: after the latest demo reset)."""
    checks = evaluate(db, jobs)
    last = jobs.get("last_by_action", {})
    flat = {st["id"]: st for sec in catalogue() for st in sec["steps"]}
    out: dict[str, str] = {}

    def ok_run(run, since):
        return bool(run) and not run.get("running") and run.get("rc") == 0 and (run.get("started") or 0) >= since

    t: float | None = epoch
    run = last.get("check")
    out["p-check"] = "running" if run and run.get("running") else "ready"
    for sid in CHAIN:
        st = flat[sid]
        run = last.get(st["action"])
        if run and run.get("running"):
            out[sid], t = "running", None
            continue
        if t is not None and ok_run(run, t) and all(checks.get(n, [False])[0] for n in st["verify"]):
            out[sid], t = "done", run.get("ended") or t
        else:
            out[sid], t = "ready", None
    prepared_at = t
    # `prepare` (the Load step) and the wrap-up `reset` run setup + pre-flight + load themselves:
    # success completes the whole chain, wherever you jumped in
    for action in ("check", "prepare", "reset"):
        rs = last.get(action)
        if ok_run(rs, epoch) and all(checks.get(n, [False])[0] for n in flat["p-seed"]["verify"]) \
                and (rs.get("ended") or 0) > (prepared_at or 0):
            prepared_at = rs["ended"]
    # Once Prepare was complete in this session it stays complete (latch): the demo itself changes the
    # state Prepare verified (createIndex on orders_demo, background inserts into orders). Only a
    # later failed Prepare action, new settings (epoch) or a UI restart undo it.
    if prepared_at is None and latch and latch >= epoch:
        failed_later = any((r := last.get(a)) and not r.get("running") and r.get("rc") not in (0, None)
                           and (r.get("started") or 0) > latch for a in PREPARE_ACTIONS)
        td = last.get("teardown")
        torn_down = bool(td) and td.get("rc") == 0 and (td.get("started") or 0) > latch
        if not failed_later and not torn_down:
            prepared_at = latch
    if prepared_at is not None:
        for sid in PREPARE:
            if out[sid] != "running":
                out[sid] = "done"

    demo_reset = ((db.get("demo") or {}).get("reset_at") or 0) if db.get("ok") else 0
    # event-like evidence (a monitored / parallel demo execution) only counts if it happened in this
    # session after Prepare - otherwise an execution from an earlier session would turn a step green
    if prepared_at is not None:
        last_exec = ((db.get("demo") or {}).get("last_exec") or {}) if db.get("ok") else {}
        fresh = bool(last_exec) and (last_exec.get("STARTED") or 0) >= max(prepared_at, demo_reset) - 5
        checks["demo_monitored"][0] = checks["demo_monitored"][0] and fresh
        checks["demo_px"][0] = checks["demo_px"][0] and fresh
    for sid, st in flat.items():
        if sid in out:
            continue
        run = last.get(st["action"]) if st["action"] else None
        if run and run.get("running"):
            out[sid] = "running"
            continue
        if prepared_at is None:
            out[sid] = "ready"
            continue
        since = max(prepared_at, demo_reset) if st["action"] in BOTTOM_UP else prepared_at
        if st["verify"]:
            done = all(checks.get(n, [False])[0] for n in st["verify"])
        else:
            done = st["action"] != "reset" and ok_run(run, since - 1)
        if done:
            out[sid] = "done"
        elif st["checks"] and not all(checks.get(n, [False])[0] for n in st["checks"]):
            out[sid] = "blocked"
        else:
            out[sid] = "ready"
    if checks_out is not None:
        checks_out.update(checks)
    return out
