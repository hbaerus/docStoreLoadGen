# Runbook: monitoring Oracle behind the MongoDB API

The presenter's script for the live demo. It follows the control-plane UI step by step; every step
also lists the mongosh code and the command line, so the session can run without the UI (plan B).

* **UI (plan A):** `./mlg.sh ui`, then open http://127.0.0.1:8080 (macOS: double-click `start-ui.command`).
  The left column holds the steps with status dots: green = done (checked against the database), blue = running,
  grey = not done yet. A grey step runs only when its preconditions are met; otherwise its page says
  "waiting for its preconditions" and lists what is missing (with a Fix or Stop button where there is one).
* **Command line (plan B):** the `./mlg.sh ...` line of each step. Stop a running command with Ctrl-C.
* **mongosh:** `./mlg.sh mongosh` opens a shell as the demo user. Snippets use `var` and `.toArray()`,
  so they can be pasted more than once in one session.

Numbers marked *8 ECPU* were measured on AJD 26ai, 8 ECPU (cpu_count 4), ~10 ms client round trip.
Numbers marked *4 ECPU* are from the earlier 4 ECPU runs. Timings vary by a few tens of percent from run to run.
Always Free databases are supported without any performance guarantee; the expected values here do not apply
to them (see README, "Always Free databases").

## Screen layout

| Window | Content |
|---|---|
| Browser tab 1 | OCI Console → your Autonomous Database → **Performance Hub** (ASH Analytics, SQL Monitoring, Blocking Sessions) |
| Browser tab 2 | Control-plane UI (http://127.0.0.1:8080) |
| Terminal 1 | `./mlg.sh mongosh` - the audience sees you type here |
| Terminal 2, 3 (plan B only) | background workload, scenario |

In Performance Hub → ASH Analytics, tick **Maximum Threads** to show the CPU capacity line, and set the
time range to the last hour. Refresh manually or use auto refresh.

## Agenda and timing

| Part | Steps | Duration |
|---|---|---|
| Once, at the rehearsal | plan-B AWR reports: t-baseline, x-all (section 0) | ~1 h, unattended |
| Before the audience arrives | 1 Prepare, start background | 15-30 min ahead |
| Bottom-up: one statement | b-explain … b-parallel, optionally b-pipeline | ~15 min (+3 min) |
| Top-down: the system | t-baseline (before), t-bg, one or two scenarios with snapshots (t-healthy), t-awr | ~20-25 min (5 min per scenario plus discussion) |
| Wrap-up | w-reset | after the session |

Pick the scenarios for the session beforehand. A (cheap vs expensive) and B (missing index) carry the
main messages; C (hot documents) and D (saturation) are optional.

---

## 0. Before the session

### Once ahead of time (rehearsal): plan-B AWR reports

Collect these once, so you always have AWR reports to show - even if you cannot or do not want to run
the healthy system or a scenario live (time, network, database trouble, or a question about a scenario you
did not plan to show):

1. **Healthy baseline AWR report** - t-baseline (section 3), at least 5 min.
2. **Backup reports of all four scenarios** - x-all (section 4), ~50 min with the defaults; one AWR report
   per phase and scenario, with one shared baseline report.

Both need the background stopped and an otherwise idle database of the size you present on (the numbers
depend on the ECPU count). The reports land on your Mac in `reports/timelines/healthy/` and
`reports/timelines/scenario-A/` … `scenario-D/`, and the UI lists them on t-baseline, x-all and x-A … x-D.
They survive UI restarts, image rebuilds and `reset` (reset archives only the top-level files of `reports/`).
Runs accumulate; delete old ones yourself. See section 7 for the rest of the fallback material.

### On the day (T-30 min)

1. Nobody else uses the database. The workload numbers assume an idle database.
2. Database with **4 or 8 ECPU** (8 recommended), compute auto scaling **off** - or an **Always Free** database
   (supported, no performance guarantees). The UI header shows the size (ECPU chip; Always Free in yellow);
   the connection test and the pre-flight check fail on any other size. Auto scaling cannot be
   seen from inside the database - check it in the OCI Console.
3. Client: at least 4 CPUs (the load generator needs one CPU per ~2,000 ops/s) - macOS: `podman machine inspect`; Linux: `nproc`.
4. `git pull && ./mlg.sh build` if the kit changed since the last build.
5. Start the UI and run section 1 below.
6. Right after **p-seed**, before the audience arrives: **t-baseline** (a fresh healthy baseline AWR report for
   today, ~5 min; it is added next to the plan-B ones), then
   **t-bg** (background workload, leave it running). Snapshots (**t-healthy**) whenever you open or close a window.
   Performance Hub then shows a steady band of history when you reach the top-down part, and the
   bottom-up demo is not affected (different collection; OLTP statements never show up in SQL Monitoring).

## 1. Connection and Prepare

The UI starts with every step grey, and only the Connection and Prepare steps can run until every
Prepare step is green (all other buttons, including the AWR panel's, stay disabled - except the wrap-up
reset and teardown, which are always available; they refuse while background or a scenario runs). "Check that the environment is ready" is the fast path: if it passes,
all Prepare steps turn green. Otherwise, Connection and Prepare form a chain: a step turns green only after
it succeeded in this UI session *after* the step before it. The steps in sections 2-5 stay grey until
the chain is complete. "Load or reset the data" and the wrap-up reset run the whole chain themselves,
so a success there completes it in one go. Once Prepare is green it stays green for the rest of the UI session -
the demo itself changes what Prepare verified (index on `orders_demo`, orders inserted by the background).
Only a failed re-run of a Prepare step, new connection settings or a UI restart turn it grey again. New connection settings
start the chain over.

### c-config - Database connection
UI: fill in the form, **Save and test**. Plan B: edit `.env` (see `.env.example`), then `./mlg.sh conntest`.

Needs: MongoDB API host (a pasted `mongodb://` URI is trimmed to the host), the TLS connect string of the
`_tp` service, the ADMIN password, the demo user's name and password. Passwords are write-only in the UI.
The values go to `.env` next to `mlg.sh` (mounted into the UI container), never into the repository.
The test needs ADMIN to log in, the database to have 4 or 8 ECPU (Always Free: WARN), and the MongoDB API host to answer on
27017 with TLS. Before setup, it
reports the demo user as not yet usable - that is normal.

### p-setup - Set up the demo schema
`./mlg.sh setup`

Idempotent. It runs before the pre-flight check, because the check logs in as the demo user.
If the demo user already exists, setup does not assume its password is known: it always sets it to the one
from step 0, then logs in as the demo user to prove it (`[OK] MLG logs in with the demo user password from
.env`). If the database refuses the password because it is in the user's password history (ORA-28007) and
the login fails, enter a different demo user password in step 0, or clear it to have one generated, and run
setup again.

### p-doctor - Pre-flight check
`./mlg.sh doctor`

Every line PASS. A WARN or FAIL names the capability that is missing; fix it before going on.

### p-seed - Load or reset the data
`./mlg.sh prepare` (only the data part: `./mlg.sh seed`)

Runs setup and the pre-flight check first, then loads or resets the data, and stops at the first failure.
So you can jump straight to this step: when it succeeds, Connection and all Prepare steps are green.
First load ~6 min. After a session it removes the documents and indexes earlier runs added and gathers
statistics. Removing a large leftover (hundreds of thousands of documents) can take ~2 min. Background and
scenarios must be stopped (it trims `orders`). It also leaves `orders_demo` without a secondary index and
with fresh statistics - the clean starting point of the bottom-up demo.
Then start the background (t-bg).

### p-check - Check that the environment is ready
`./mlg.sh check`

Read-only, a few seconds. Checks connection and size (4 or 8 ECPU; Always Free: WARN), the demo user and its diagnostics
grants, automatic indexing off, both collections loaded with the configured seed and without workload
leftovers, the planned indexes only (none on `orders_demo`), nothing running for the demo user, and warns if
other sessions keep the database busy. All PASS: every Prepare step turns green - the fast path after
restarting the UI on an already prepared database. A FAIL names the step above to run. The capability tests
(createIndex, hints, SQL Monitor, AWR, lock waits) are not repeated here; they are the pre-flight check.

---

## 2. Bottom-up: one statement

Story: one MongoDB query, followed all the way into the Oracle optimizer, SQL Monitor and back.
All steps use the same query on `orders_demo` (2M documents, 2.2 GB, no secondary index):
`find({region: "US-WEST", status: "OPEN"}).sort({orderDate: -1}).limit(25)`.

### b-explain - Look at the plan from mongosh
```javascript
db.orders_demo.find({region: "US-WEST", status: "OPEN"}).sort({orderDate: -1}).limit(25).explain("executionStats")
```
Plan B: `./mlg.sh demo explain`

Show in the output: `queryPlanner.generatedSql` (the SQL the API generated), `queryPlanner.sqlid`,
and the Oracle plan in `winningPlan`: **TABLE ACCESS STORAGE FULL** plus **SORT ORDER BY STOPKEY** (22k matching documents sorted to return 25).
Run it here shows mongosh's own output (the snippet runs in mongosh inside the container).

Say: the MongoDB query is SQL underneath; the SQL_ID is the key to everything that follows.

### b-monitor - Run it with the MONITOR hint
```javascript
db.orders_demo.find({region: "US-WEST", status: "OPEN"}).sort({orderDate: -1}).limit(25).hint({"$native": "MONITOR"}).toArray()
```
Plan B: `./mlg.sh demo monitor`

Expect: *8 ECPU* ~0.25 s, ~283k buffer gets, ~2.2 GB read through Exadata smart scan (*4 ECPU*: ~0.55 s).
Below the 5 s auto-monitoring threshold, hence the hint. Switch to Performance Hub → **SQL Monitoring**:
a new row for this SQL_ID (refresh if it is not there yet).

### b-report - Show the SQL Monitor report
Three ways, pick one:
1. Performance Hub → SQL Monitoring → click the newest SQL_ID (best visual).
2. mongosh (it looks up the SQL_ID itself; paste as one block):
```javascript
// 1) find the latest monitored execution of our demo statement
var mon = db.aggregate([{$sql: `select sql_id, sql_exec_id,
    to_char(sql_exec_start, 'YYYY-MM-DD HH24:MI:SS') started from v$sql_monitor
  where username = user and px_server# is null
    and sql_text like 'select /*+ FIRST_ROWS%from "' || user || '"."orders_demo"%'
  order by sql_exec_start desc, sql_exec_id desc fetch first 1 row only`}]).toArray()[0];
print(mon);
// 2) pull its SQL Monitor report (text)
db.aggregate([{$sql: `select dbms_sqltune.report_sql_monitor(sql_id => '${mon.SQL_ID}',
  sql_exec_id => ${mon.SQL_EXEC_ID}, sql_exec_start => to_date('${mon.STARTED}', 'YYYY-MM-DD HH24:MI:SS'),
  type => 'TEXT', report_level => 'ALL') as report from dual`}]).forEach(r => print(r.REPORT))
```
3. Plan B: `./mlg.sh demo report` - prints the text report and saves the interactive HTML report in `reports/`.

The interactive (ACTIVE) HTML report only renders when opened as a local file (or from oracle.com): Oracle's
viewer refuses its data when the page comes from http://127.0.0.1 ("Error while retrieving data"). The UI
therefore downloads it - open the downloaded file. It needs internet for the viewer scripts.

Show: nearly all time and all buffer gets are in TABLE ACCESS STORAGE FULL; 2M rows read to return 25.

### b-index - Create the index
```javascript
db.orders_demo.createIndex({region: 1, status: 1, orderDate: -1}, {name: "orders_region_status_date"})
```
Plan B: `./mlg.sh demo index`

Takes *4 ECPU* ~10-20 s on 2M documents. Say: the API creates a **multivalue** index
(`$ora:orders_demo.orders_region_status_date`), because any field in a document could be an array.

### b-stats - Gather optimizer statistics
```javascript
db.aggregate([{$sql: `begin dbms_stats.gather_table_stats(ownname => user, tabname => '"orders_demo"', no_invalidate => false); end;`}])
```
Plan B: `./mlg.sh demo stats`

*4 ECPU* ~5 s. Why: the multivalue index adds hidden virtual columns without statistics. Without this
step the first parse samples the collection dynamically: *4 ECPU* 4.3 s and ~570k buffer gets for a query
that then touches 25 rows; the plan note says "dynamic statistics used". Optional: skip this step once
in the rehearsal to see the effect, then run it.

### b-explain2 - Plan and statistics again
```javascript
db.orders_demo.find({region: "US-WEST", status: "OPEN"}).sort({orderDate: -1}).limit(25).hint({"$native": "MONITOR"}).toArray()
```
Plan B: `./mlg.sh demo monitor2`

This runs the query with MONITOR; the plan is in its SQL Monitor report. For the explain() output,
paste the b-explain snippet again.

Expect: **INDEX RANGE SCAN (MULTI VALUE)**, no SORT (the index delivers the order), COUNT STOPKEY
after 25 rows. A few ms, ~50 buffer gets. Show the new SQL Monitor entry next to the first one.

### b-fullscan - Hint back to a full scan
```javascript
db.orders_demo.find({region: "US-WEST", status: "OPEN"}).sort({orderDate: -1}).limit(25).hint({"$native": "FULL(\"orders_demo\") MONITOR"}).toArray()
```
Plan B: `./mlg.sh demo fullscan`

The table name inside `FULL()` must be quoted and is case-sensitive; an unquoted `FULL(orders_demo)` is
silently ignored. The MongoDB-native `.hint({"$natural": 1})` forces a full scan as well.
Expect the full scan again (*8 ECPU* ~0.25 s).

### b-parallel - Same query on the MEDIUM service
```javascript
db.orders_demo.find({region: "US-WEST", status: "OPEN"}).sort({orderDate: -1}).limit(26).hint({"$native": "FULL(\"orders_demo\") MONITOR", "$service": "MEDIUM"}).toArray()
```
Plan B: `./mlg.sh demo parallel`

Note the **limit 26**: cursors are shared across services. The identical statement would reuse the serial
cursor parsed on LOW and run serially on MEDIUM. A different text gets a fresh cursor, and MEDIUM's
automatic DOP gives a parallel plan.

Expect *8 ECPU*: DOP 4, 8 PX servers (two sets), ~250 ms wall clock, ~1 s DB time. Serial is ~250 ms
too: both read 2.2 GB via smart scan, the storage does the work. **Do not promise a speedup.** The
point is the mechanics: service, consumer group, PX servers and the DB time vs wall clock difference
in the SQL Monitor report.

### b-pipeline - A richer plan: an aggregation pipeline
```javascript
db.orders_demo.aggregate([
  {$match: {orderDate: {$gte: ISODate("2024-08-07"), $lt: ISODate("2024-08-21")},
            status: {$ne: "CANCELLED"}}},
  {$unwind: "$items"},
  {$group: {_id: {region: "$region", sku: "$items.sku"},
            units: {$sum: "$items.qty"},
            revenue: {$sum: {$multiply: ["$items.qty", "$items.price"]}},
            customers: {$addToSet: "$customerId"}}},
  {$sort: {revenue: -1}},
  {$group: {_id: "$_id.region", topSku: {$first: "$_id.sku"}, topRevenue: {$first: "$revenue"},
            skus: {$sum: 1}, regionRevenue: {$sum: "$revenue"}}},
  {$sort: {regionRevenue: -1}}
], {hint: {"$native": "MONITOR MLG_DEMO_PIPELINE"}}).toArray()
```
Plan B: `./mlg.sh demo pipeline` (prints the SQL Monitor text report, saves the ACTIVE report to Reports)

Only here to show a plan with more than one interesting line - no tuning message. Two weeks of
`orders_demo`, `$unwind` of the items array, `$group` by region and SKU, then by region. Each stage maps to
plan lines:

| Pipeline stage | Plan line |
|---|---|
| `$match` | TABLE ACCESS STORAGE FULL `orders_demo` (smart scan) |
| `$unwind: "$items"` | NESTED LOOPS + JSON EXPAND ARRAY EVALUATION - executed once per order |
| `$group` region + SKU (`$sum`, `$addToSet`) | SORT GROUP BY |
| `$sort` + `$group` region (`$first`) | SORT GROUP BY |
| `$sort` | SORT ORDER BY |

Start it, switch to Performance Hub → **SQL Monitoring** and open the running statement (tag
`MLG_DEMO_PIPELINE` in the SQL text): the plan lines light up while it runs.

Expect *8 ECPU*, background running: ~26 s, serial on LOW, all CPU; the scan (~2.2 GB via smart scan) is active only during the first ~10 s.
Execs 57,477 on JSON EXPAND ARRAY EVALUATION; actual rows 57k orders → 172k items → 133k region/SKU groups
→ 8 regions. The optimizer estimated 20,000 orders and 100k items: SQL Monitor shows estimates and actuals
side by side. Activity: ~85 % in the two SORT GROUP BY lines, the scan itself is a small share. *4 ECPU*:
not measured yet; expect a similar time (serial).

### b-reset - Reset the bottom-up demo (to repeat it)
`./mlg.sh demo reset`

To run the bottom-up part a second time in the same session: drops the index on
`orders_demo` and gathers statistics. It touches only `orders_demo`, so the background can keep running.


---

## 3. Top-down: the system

Story: start from the system view (Performance Hub), drill into wait classes, events, top SQL, then
SQL Monitor (usually empty for OLTP) and AWR.

### t-baseline - Healthy baseline AWR report
`./mlg.sh baseline --duration 5m`

Before the live part, or while you talk: the background workload alone for at least 5 minutes (duration field)
between two AWR snapshots - the first one after a 15 s warm-up, so the ramp-up is not in the window - then the
AWR report of that window - the healthy reference to compare the scenarios with.
Brings its own background, so the background must be stopped. The report appears under Reports and is kept in
`reports/timelines/healthy/` (listed on the step; survives UI restarts and reset) - your plan B for the healthy
system (section 0).

### t-healthy - Collect an AWR snapshot
```javascript
// take an AWR snapshot (same as DBMS_WORKLOAD_REPOSITORY.CREATE_SNAPSHOT in SQL)
db.aggregate([{$sql: `begin dbms_workload_repository.create_snapshot; end;`}]).toArray();
// list the latest snapshots - on Autonomous, AWR lives in the PDB: use CON_DBID
db.aggregate([{$sql: `select snap_id, end_interval_time from dba_hist_snapshot
  where dbid = (select con_dbid from v$database)
  order by snap_id desc fetch first 3 rows only`}])
```
Plan B: `./mlg.sh snapshot --label 'start of AWR window'`

A tool for the whole section, not a step in the sequence: take a snapshot whenever you open or close an AWR
window - before a scenario, after it, after the fix. Same as "Snapshot now" in the AWR panel (where you can name
it). Autonomous takes AWR snapshots hourly on its own.

### t-bg - Start the background workload
`./mlg.sh run --duration 60m --intensity normal`

Start it after the healthy baseline (t-baseline) and leave it running for the scenarios. Intensity is sized to the database's cpu_count:
normal = 1,000 ops/s per CPU, i.e. *8 ECPU* 4,000 ops/s, ~1.7 of 4 CPUs (43%), Performance Hub ~1.5
average active sessions. low = 700/s per CPU, high = 1,250/s per CPU (~1.8 active sessions,
less headroom for scenarios).

Show in ASH Analytics: CPU plus a little Commit (`log file sync`); the top SQL are the API's statements
(find by `_id`, the customer lookup, `UPDATE ... json_mergepatch`, `INSERT`). All sessions show program and
module `ORDS_ADBS_Managed`.

Two things the audience may ask:
* **Blank SQL_ID**, ~0.5 active sessions *8 ECPU*: COMMIT calls and cursor calls between statements.
* **Client latency ~11 ms vs DB time per operation ~0.1-0.2 ms:** the rest is network and the API layer.
  ASH samples once per second and undersamples thousands of sub-ms calls: Performance Hub shows less
  than the time model (*8 ECPU*: ~1.5 ASH vs ~1.7 CPU).

### Scenarios (t-A … t-D)
Each runs 5 minutes on top of the background (UI: duration field). Every injected statement carries a tag in its SQL
text - `MLG_SCENARIO_A_CHEAP`, `MLG_SCENARIO_A_EXPENSIVE`, `MLG_SCENARIO_B`, `MLG_SCENARIO_C`, `MLG_SCENARIO_D` - an
unknown hint word the optimizer ignores (e.g. `select /*+ FIRST_ROWS(5) MLG_SCENARIO_A_CHEAP */ ...`). Search for it
in AWR's SQL text, Performance Hub or SQL Monitor. Tags only, no MONITOR hint: SQL Monitor picks up what runs
longer than 5 s on its own (A's report). Background statements carry no tag; D's inserts cannot carry one. Wait ~1-2 min after the start before
switching to Performance Hub. One scenario at a time.

#### t-A - Death by a thousand cuts
`./mlg.sh inject A --duration 5m`

A cheap indexed lookup at 500/s per CPU (*8 ECPU* 2,000/s, ~0.2 ms each) and an expensive top-customers
aggregate every ~1.5 min (90 s pause after each run; *8 ECPU* ~3.5-6.5 s, CPU only).

Show:
* Performance Hub → **SQL Monitoring**: the aggregate appears on its own (>5 s, no hint needed).
* ASH Analytics → top SQL: the cheap lookup (`select /*+ FIRST_ROWS(5) */ ...`) carries more load than the
  aggregate (*8 ECPU*: 0.25 vs ~0.05 active sessions, measured with the earlier 120 s pause; ~0.06 expected at 90 s).
* After the scenario, AWR (t-awr) → **SQL ordered by Elapsed Time** and **SQL ordered by Executions**.

Message: total time decides, not time per call. Reduce executions (cache, batch) before tuning the
expensive one.

#### t-B - Missing index
`./mlg.sh inject B --duration 5m`

Lookups by `items.sku` (not indexed) at 0.3/s per CPU, ~0.5 s each, full scan of `orders`.

Show: one SQL_ID on top of ASH Analytics (*8 ECPU* ~0.7 active sessions), plan TABLE ACCESS STORAGE FULL on
`orders`. Also visible *8 ECPU*: `resmgr:cpu quantum` (~1 active session) while CPU is only ~2.3 of 4:
the long CPU-bound scans make the short OLTP calls queue. Message: one bad statement slows everybody.

#### t-fixB - Fix scenario B live (while B runs)
```javascript
db.orders.createIndex({"items.sku": 1}, {name: "orders_items_sku"})
```
Plan B: `./mlg.sh fix B`

The lookup SQL drops out of the top within a minute. The first lookups right after the index creation can
take ~1-2 s (dynamic sampling, see b-stats). `p-seed` / `w-reset` removes the index again.

#### t-C - Hot documents
`./mlg.sh inject C --duration 5m`

8 sessions update the same 3 orders in short transactions. Show: **Application** wait class,
`enq: TX - row lock contention` (*8 ECPU* ~5 active sessions), Performance Hub → **Blocking Sessions**.
The blocked statement is the API's `SELECT ... FOR UPDATE` issued for `updateOne`.
Message: avoid hot rows (shard the counter, shorten transactions).

#### t-D - System saturation
`./mlg.sh inject D --duration 5m`

Unthrottled closed-loop load (32 + 16 workers per CPU). Show: active sessions far above the CPU line
(*8 ECPU* ~20), `resmgr:cpu quantum` ~90%, no single dominant SQL, a large blank-SQL_ID share.
Caution: the jump is not linear (*8 ECPU*: 64 workers → ~4, 96 → ~20 active sessions). The y-axis rescales
and flattens everything else; show D last. Message: scale ECPUs / enable auto scaling, or reduce concurrency.

### t-awr - AWR report
```javascript
// AWR report (text) between the two most recent snapshots
var s = db.aggregate([{$sql: `select snap_id from dba_hist_snapshot
  where dbid = (select con_dbid from v$database)
  order by snap_id desc fetch first 2 rows only`}]).toArray();
db.aggregate([{$sql: `select output from table(dbms_workload_repository.awr_report_text(
  (select con_dbid from v$database), (select instance_number from v$instance),
  ${s[1].SNAP_ID}, ${s[0].SNAP_ID}))`}]).forEach(r => print(r.OUTPUT ?? ''))
```
Plan B: take the second snapshot (`./mlg.sh snapshot --label "after scenario B"`), then `./mlg.sh awr`
(last two snapshots) or `./mlg.sh awr <begin> <end>` - saves the HTML report in `reports/`.

Order: snapshot (t-healthy) → scenario runs to its end → snapshot again → AWR report. In the UI's
**AWR snapshots** panel:
* **Snapshot now** with a short description (e.g. "after scenario B"). Every snapshot the kit takes carries
  a description: the t-healthy step, the self-running scenarios (phase boundaries) and the pre-flight check
  label theirs automatically. Autonomous' own hourly snapshots show as *automatic (hourly)*; snapshots
  taken elsewhere (e.g. the mongosh snippet) as *manual, no description*.
* **AWR report between two snapshots**: pick *from* and *to* (default: the last two), **Create**. The
  report appears under Reports.

Walk through: Report Summary (DB Time, DB CPU, Load Profile), Top 10 Foreground Events, SQL ordered by
Elapsed Time / CPU Time / Executions. AWR on Autonomous is per PDB: the snippets use `v$database.con_dbid`,
not `dbid`.

---

## 4. Self-running timelines (unattended or as a fallback)

`./mlg.sh timeline all --baseline 5m --problem 5m --recovery 5m` - all four, one after the other  
`./mlg.sh timeline A --baseline 5m --problem 5m --recovery 5m`  
`./mlg.sh timeline B --baseline 5m --problem 5m --recovery 5m`  
`./mlg.sh timeline C --baseline 5m --problem 5m --recovery 5m`  
`./mlg.sh timeline D --baseline 5m --problem 5m --recovery 5m`  

Stop the background first; a timeline brings its own. Sequence: 15 s warm-up → snapshot → baseline (5 min)
→ snapshot → scenario (5 min) → snapshot → recovery (5 min) → snapshot. It then writes one AWR HTML report
per phase into the scenario's folder `reports/timelines/scenario-X/` (`<date-time>-1-baseline-awr-….html`,
`<date-time>-2-scenario-X-awr-….html`, …) and prints the phase windows with UTC and local times, for
Performance Hub. Runs accumulate in that folder - you manage it (delete what you no longer need); reset does
not touch it. The UI lists the folder's content on the matching self-running step (not in the Reports panel).
Total ~15 min plus report generation. Each phase length can be set (`--baseline`, `--problem`,
`--recovery`; UI: the duration field sets baseline and scenario).

**Timeline B includes the fix.** Its third phase is not a plain recovery: baseline (5 min) → scenario B without
index (5 min) → snapshot → index build on `items.sku` while B and the background keep running (~1-5 min) →
snapshot → scenario B **with** index (5 min) → snapshot. Reports: `baseline`, `scenario-B`, `index-build`,
`scenario-B-indexed` - the same SQL_ID (tag `MLG_SCENARIO_B`) before and after the index, side by side.
If `orders_items_sku` exists at the start it is dropped first; it is dropped again at the end (also after
Ctrl-C), so the run leaves `orders` in the seeded state. Total ~16-20 min plus report generation.

Use them to produce **fallback material** during the rehearsal (see sections 0 and 7).
`timeline all` (UI: "All four scenarios - seed the backup reports", the first step of this section) runs A, B, C
and D back to back without asking (~50 min with the defaults); stopping it ends the current scenario cleanly
and skips the rest. Only A runs the baseline phase; B, C and D start their scenario right after the 15 s warm-up,
and A's baseline report is copied into their folders (as `<date-time>-1-baseline-awr-<A's snaps>.html` - the
same snap ids in all four folders). If A's baseline report could not be written, B runs its own baseline.
In Performance Hub, the previous scenario's recovery serves as the healthy stretch before the next one. The reports survive UI restarts and reset, so one run gives you a plan B for every
scenario, including those you do not plan to show live.

---

## 5. Wrap-up

### w-reset - Reset the environment
`./mlg.sh reset`

Stop background and scenarios first (UI: Stop buttons; plan B: Ctrl-C). It
1. runs the whole Prepare section (same as `prepare`: setup, pre-flight check, data and indexes back to the
   seeded state including a clean bottom-up state),
2. empties `reports/`: every file moves to `reports/archive/<timestamp>/` - nothing is deleted.

In the UI all Connection and Prepare steps are then green and everything else starts from scratch.
Start the background (t-bg) and you are ready for the next session.

### w-teardown - Teardown
`./mlg.sh teardown`

Drops the demo user with all data. Only when you are done with the database; afterwards you need
`setup` and a full `seed` (~6 min) again.

---

## 6. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `faccessat ... operation not permitted` | Kit inside `~/Documents`, `~/Desktop` or `~/Downloads` (macOS protected folders) | Clone the kit to a folder outside these three |
| `Image ... not found` | Image not built | `./mlg.sh build` |
| Performance Hub band flat or empty | Background not running or just started | Check the jobs panel / t-bg; wait 2-3 min; time range = last hour |
| Background stays below target ops/s (UI: yellow `below target` chip) | `WARN` line (UI: Running panel) names the cause: failed operations, a busy database, latency (database far away) or client CPU | Latency: use a database in a region close to the client; CPU: give the Podman machine ≥4 CPUs (macOS), use a host with ≥4 CPUs (Linux), or choose intensity low |
| Linux: `Permission denied` on `/kit/reports` or `/kit/.env` | Container user is not your user - container started by hand, or an `mlg.sh` from before Linux support | Start it through `./mlg.sh` (it adds `--user`, and `--userns=keep-id` for rootless Podman); `git pull` |
| No SQL Monitor row after b-monitor | Published with a delay; or the hint did not reach the query | Refresh; check the snippet contains `"$native": "MONITOR"` |
| b-parallel runs serially | Cursor shared with the serial LOW cursor | Keep limit 26 (different text); do not run the limit-26 query on LOW first |
| First indexed run slow (seconds, ~570k gets) | Dynamic sampling, no statistics on the new index | Run b-stats |
| `FULL(...)` hint ignored | Unquoted or wrong case | `FULL("orders_demo")`, quoted, exactly this case |
| mongosh: `Identifier ... has already been declared` | `const`/`let` pasted twice | The snippets use `var`; reopen mongosh if needed |
| p-seed check red during the session | Background inserts orders (bounded, ~+10%) | Expected; reset after the session |
| AWR report shows SQL you did not expect | Background workload, other sessions, Performance Hub's own queries | Expected; filter by the MLG schema / module `ORDS_ADBS_Managed` |
| Fix B / reset / next scenario C hangs for minutes after scenario C was stopped | An interrupted C request finished on the server and left a transaction open (row locks) | The kit now kills such orphaned transactions when C ends, before fix B and before load/reset; manually: `./mlg.sh cleanup` |
| Huge active-session numbers in D | Saturation queue explodes past 100% CPU | Expected; show D last |
| Numbers far off the ones in this runbook | Database size differs, other load on the database | Check ECPU count and that nobody else uses the database |

## 7. Fallback material (capture during the rehearsal)

If the network or the database fails during the session, show recorded material instead:
* The healthy baseline AWR report (t-baseline), kept in `reports/timelines/healthy/` and listed on t-baseline.
* The AWR reports of the self-running timelines (section 4; x-all gives you all four in one run), kept in
  `reports/timelines/scenario-X/` and listed on the scenario's self-running step in the UI: baseline,
  scenario, recovery - for B: baseline, scenario-B, index-build, scenario-B-indexed.
* The SQL Monitor active reports from b-report and b-parallel (`reports/sqlmon-*.html`; the UI's SQL Monitor
  panel saves one per click on a SQL_ID).
* Screenshots of Performance Hub → ASH Analytics for the baseline and each scenario.

SQL Monitor *active* reports load Oracle's viewer scripts from the internet when opened. For an offline
fallback, also keep the text report (b-report prints it) or screenshots.

`reset` moves the top-level files of `reports/` (SQL Monitor reports, AWR reports from t-awr) to
`reports/archive/<timestamp>/`; copy the set you want to keep for the session to its own folder.
`reports/timelines/` is never touched. These files contain your database's host and service names, so keep them outside the repository
(`reports/` is git-ignored).
