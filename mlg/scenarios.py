"""Problem scenarios injected on top of the background workload, plus the timeline driver.

Every scenario talks to the database only through the MongoDB API.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import math
import threading
import time
from dataclasses import dataclass, field

from pymongo.database import Database

from . import awr, datagen, workload
from .workload import Ctx

HOT_IDS = (1, 2, 3)
TIMELINE_DIR = "timelines"   # under reports/: self-running AWR reports kept as fallback
INDEX_BUILD_EST_S = 60       # timeline B: createIndex on items.sku under load (progress estimate only)
BASELINE_MIN_S = 300          # healthy baseline: minimum AWR window (the warm-up before it is extra)
REPORT_EST_S = 5             # one AWR report (progress estimate only; measured ~1-2 s on the free DB)


# --- scenario operations ------------------------------------------------------------

def op_open_orders_of_customer(c: Ctx) -> None:
    """Cheap, indexed (customerId), but executed very often."""
    list(c.db.orders.find({"customerId": c.customer(), "status": "OPEN"}, **c.h()).limit(5))


def op_top_customers_report(c: Ctx) -> None:
    """Expensive, rare: full scan + GROUP BY over the last ~60 days of orders (~6.5 s on 4 CPUs,
    so SQL Monitoring captures it automatically) + sort."""
    since = datagen.EPOCH + dt.timedelta(days=c.rng.randint(168, 174))
    until = datagen.EPOCH + dt.timedelta(seconds=20 * c.seeded_docs)   # end of the seeded data:
    list(c.db.orders.aggregate([                                        # orders inserted by the workload
        {"$match": {"orderDate": {"$gte": since, "$lt": until}}},       # do not change the cost
        {"$group": {"_id": "$customerId", "revenue": {"$sum": "$total"}, "orders": {"$sum": 1}}},
        {"$sort": {"revenue": -1}},
        {"$limit": 10},
    ], **c.h()))


def op_top_customers_report_free(c: Ctx) -> None:
    """Always Free variant: the last ~40 days of the seeded data (~5.5-6 s on cpu_count 2, still
    auto-monitored), so the cheap query keeps the lead in AWR at the free profile's lower rate."""
    until = datagen.EPOCH + dt.timedelta(seconds=20 * c.seeded_docs)
    since = until - dt.timedelta(days=c.rng.randint(38, 42))
    list(c.db.orders.aggregate([
        {"$match": {"orderDate": {"$gte": since, "$lt": until}}},
        {"$group": {"_id": "$customerId", "revenue": {"$sum": "$total"}, "orders": {"$sum": 1}}},
        {"$sort": {"revenue": -1}},
        {"$limit": 10},
    ], **c.h()))


def op_orders_by_sku(c: Ctx) -> None:
    """Missing index: items.sku is not indexed -> full scan of `orders` every time."""
    list(c.db.orders.find({"items.sku": f"SKU{c.rng.randrange(datagen.N_SKUS):05d}"}, **c.h()).limit(20))


def op_hot_document_update(c: Ctx) -> None:
    """Many sessions update the same few documents inside short transactions."""
    with c.db.client.start_session() as s, s.start_transaction():
        c.db.orders.update_one({"_id": c.rng.choice(HOT_IDS)},
                               {"$inc": {"total": 1}, "$currentDate": {"updatedAt": True}}, session=s, **c.h())
        time.sleep(0.05)  # application work while holding the row lock


# Always Free D: a few CPU-bound statements of four different shapes (full scans of `orders`),
# instead of 64 OLTP workers, which exceed Always Free's 30-session limit. Weights balance their
# share of DB time (~0.6 s / 1.4 s / 1.5 s / 3.2 s per execution on cpu_count 2).
_CHANNELS = [c for c, _ in datagen.CHANNELS]
_REGIONS = list(datagen.CITIES)


def op_scan_by_channel(c: Ctx) -> None:
    list(c.db.orders.find({"channel": c.rng.choice(_CHANNELS), "status": "OPEN"}, **c.h())
         .sort("total", -1).limit(10))


def op_count_by_city(c: Ctx) -> None:
    c.db.orders.count_documents({"shipTo.city": c.rng.choice(datagen.CITIES[c.rng.choice(_REGIONS)])}, **c.h())


def op_region_channel_totals(c: Ctx) -> None:
    list(c.db.orders.aggregate([{"$match": {"region": c.rng.choice(_REGIONS)}},
                                {"$group": {"_id": "$channel", "total": {"$sum": "$total"}}}], **c.h()))


# --- scenario catalogue ---------------------------------------------------------------

@dataclass
class Stream:
    label: str
    ops: list
    workers: int
    rate: float = 0.0
    think_ms: float = 0.0
    marker: str | None = None   # hint text tagging the stream's SQL (find it in AWR / SQL Monitor)
    scale: bool = False         # workers/rate are tuned for cpu_count 2 and scaled by cpu_count / 2
    workers_per_cpu: int = 0    # unthrottled streams: workers + workers_per_cpu * cpu_count

    def scaled(self, cpus: int) -> "Stream":
        f = cpus / 2 if self.scale else 1
        w = math.ceil(self.workers * f) + self.workers_per_cpu * cpus
        return Stream(self.label, self.ops, w, self.rate * f, self.think_ms, self.marker)

    def procs(self) -> int | None:
        """Unthrottled streams: one process per 48 workers (GIL); rate-driven: from the rate."""
        return None if self.rate else max(1, math.ceil(self.workers / 48))


@dataclass
class Scenario:
    key: str
    title: str
    look_for: str
    fix: str
    streams: list[Stream] = field(default_factory=list)


SCENARIOS: dict[str, Scenario] = {
    "A": Scenario(
        "A", "Death by a thousand cuts: cheap-but-frequent vs expensive-but-rare",
        "AWR 'SQL ordered by Elapsed Time': the 0.2 ms customer/status lookup (~500/s per CPU) accumulates more "
        "total time than the ~6 s top-customers aggregate (every ~1.5 min) - total time decides, not time per "
        "call. The aggregate shows up in SQL Monitoring on its own (>5 s).",
        "Reduce executions of the cheap query (cache, batch) before tuning the expensive one.",
        [Stream("A-cheap", [("open_orders_of_customer", 1, op_open_orders_of_customer)], workers=16, rate=1000,
                marker="MLG_SCENARIO_A_CHEAP", scale=True),
         Stream("A-expensive", [("top_customers_report", 1, op_top_customers_report)], workers=1, think_ms=90000,
                marker="MLG_SCENARIO_A_EXPENSIVE")]),
    "B": Scenario(
        "B", "Missing index: frequent lookup on unindexed items.sku",
        "Performance Hub: one SQL_ID dominates the CPU (~0.5 s per lookup, 0.3/s per CPU); its plan shows "
        "TABLE ACCESS STORAGE FULL on orders.",
        'db.orders.createIndex({"items.sku": 1}) - a multivalue index, because items is an array.',
        [Stream("B-sku-lookup", [("orders_by_sku", 1, op_orders_by_sku)], workers=3, rate=0.6,
                marker="MLG_SCENARIO_B", scale=True)]),
    "C": Scenario(
        "C", "Hot documents: concurrent updates of the same few orders",
        "ASH Analytics: Application wait class, event 'enq: TX - row lock contention'; "
        "Blocking Sessions shows the chains.",
        "Avoid hot rows (shard the counter, shorten transactions, move work out of the transaction).",
        [Stream("C-hot-docs", [("hot_document_update", 1, op_hot_document_update)], workers=8,
                marker="MLG_SCENARIO_C")]),
    "D": Scenario(
        "D", "System saturation: unthrottled OLTP load",
        "Average active sessions far above CPU count; 'resmgr:cpu quantum' dominates; no single SQL is "
        "the culprit. DB time per execution rises (CPU queueing), while the clients barely notice - "
        "their latency is mostly network.",
        "Scale ECPUs (or enable auto scaling), or reduce concurrency / use the right service.",
        # Measured: closed-loop, unthrottled. cpu_count 2: 64 workers -> AAS ~3; cpu_count 4: 96 workers
        # -> AAS ~20 (CPU 100%, resmgr ~90% of AAS). 128 workers on cpu_count 4 -> AAS ~50: the queue
        # explodes once CPU hits 100%, so do not scale linearly.
        [Stream("D-saturate", workload.MIXES["oltp"], workers=32, workers_per_cpu=16,
                marker="MLG_SCENARIO_D")]),
}


# Always Free (cpu_count 2, at most 30 simultaneous sessions): A and D are re-measured variants; B and C as above.
# Measured on top of the free background (900 ops/s, 16 workers), 2 minutes each:
#   A: cheap 767/s (12 workers) = 10 s DB time per 2 min vs. one 6.1 s aggregate (every ~3 min) - 0 errors.
#   B: 0.6/s, ~0.5 s per lookup, resmgr:cpu quantum appears - 0 errors.   C: 40 updates/s, row lock ~3 AAS.
#   D: 2 workers -> AAS ~4.8, CPU 1.96 of 2, resmgr:cpu quantum 2.6 > CPU, background 900 -> ~670 ops/s;
#      DB time split ~evenly over the four statements. 3 workers -> AAS ~12, 10 -> AAS ~22 + session-limit errors.
FREE_STREAMS: dict[str, tuple[str, list[Stream]]] = {
    "A": ("AWR 'SQL ordered by Elapsed Time': the ~0.1 ms customer/status lookup (~770/s) accumulates more "
          "total time than the ~6 s top-customers aggregate (every ~3 min) - total time decides, not time per "
          "call. The aggregate shows up in SQL Monitoring on its own (>5 s).",
          [Stream("A-cheap", [("open_orders_of_customer", 1, op_open_orders_of_customer)], workers=12, rate=800,
                  marker="MLG_SCENARIO_A_CHEAP"),
           Stream("A-expensive", [("top_customers_report", 1, op_top_customers_report_free)], workers=1,
                  think_ms=180000, marker="MLG_SCENARIO_A_EXPENSIVE")]),
    "D": ("Average active sessions ~5 on 2 CPUs; 'resmgr:cpu quantum' larger than CPU; DB time spread over "
          "four different statements - no single culprit. Everybody slows down: the background's "
          "throughput drops by about a third.",
          [Stream("D-saturate", [("scan_by_sku", 3, op_orders_by_sku), ("scan_by_channel", 1, op_scan_by_channel),
                                 ("count_by_city", 1, op_count_by_city),
                                 ("region_channel_totals", 0.5, op_region_channel_totals)],
                  workers=2, marker="MLG_SCENARIO_D")]),
}


def scenario(key: str, free: bool = False) -> Scenario:
    """The scenario as measured for this database: Always Free uses FREE_STREAMS where defined."""
    sc = SCENARIOS[key]
    if free and key in FREE_STREAMS:
        look_for, streams = FREE_STREAMS[key]
        return Scenario(sc.key, sc.title, look_for, sc.fix, streams)
    return sc


# --- execution ------------------------------------------------------------------------

def run_streams(db: Database, streams: list[Stream], duration_s: float, seed: int,
                seeded_docs: int, stop: threading.Event | None = None, cpus: int = 2) -> list[dict]:
    """Run all streams of a scenario concurrently for duration_s (scaled to cpu_count)."""
    results: list[dict] = []
    stop = stop or threading.Event()
    streams = [st.scaled(cpus) for st in streams]

    done = [threading.Event() for _ in streams]

    def go(i: int, st: Stream) -> None:
        try:
            results.append(workload.run(db, st.ops, st.workers, duration_s, st.think_ms, st.rate,
                                        seed, seeded_docs, report_every=workload.REPORT_EVERY, label=st.label,
                                        stop_event=stop, write_summary=False, procs=st.procs(),
                                        marker=st.marker, warn_shortfall=False))
        finally:
            done[i].set()
    with workload.ScenarioBeat():            # quiets the background's below-target warning meanwhile
        for i, st in enumerate(streams):
            threading.Thread(target=go, args=(i, st), daemon=True).start()
        # Wait on events, not Thread.join(): a join interrupted by Ctrl-C/SIGINT can leave the thread
        # looking finished (CPython), and we would disconnect while transactions are still in flight.
        try:
            while not all(e.wait(0.5) for e in done):
                pass
        except KeyboardInterrupt:
            stop.set()                          # the streams ramp down (workload._ramp_down)
            print("  stopping: ramping down ...", flush=True)
            deadline = time.time() + workload.RAMP_DOWN_S + 10
            for e in done:
                e.wait(max(0.1, deadline - time.time()))
    return results


def timeline_dir(reports_dir: str, key: str) -> str:
    return os.path.join(reports_dir, TIMELINE_DIR, f"scenario-{key}")


def disconnect(db: Database) -> None:
    """Close the client: pymongo ends its server sessions (endSessions), so no session of ours is left
    with an open transaction."""
    try:
        from . import conn
        if conn._mongo_client is db.client:
            conn.close_mongo()              # also drop the cached client, so a later mdb() reconnects
        else:
            db.client.close()
        print("  disconnected from the MongoDB API (client sessions ended)", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"  (disconnect: {str(e)[:120]})", flush=True)


def describe(sc: Scenario) -> None:
    print(f"\nScenario {sc.key}: {sc.title}")
    print(f"  look for : {sc.look_for}")
    print(f"  fix      : {sc.fix}")
    tags = sorted({st.marker.split()[-1] for st in sc.streams if st.marker})
    print(f"  SQL tag  : {', '.join(tags)}  (search the SQL text in AWR / SQL Monitor)\n")


def inject(db: Database, key: str, duration_s: float, seed: int, seeded_docs: int, cpus: int = 2,
           free: bool = False) -> int:
    sc = scenario(key, free)
    describe(sc)
    print("  (Always Free profile)\n" if free else f"  (scaled for cpu_count {cpus})\n")
    run_streams(db, sc.streams, duration_s, seed, seeded_docs, cpus=cpus)
    if key == "C":                       # the only scenario with multi-statement transactions
        disconnect(db)
    return 0


def healthy_baseline(db: Database, duration_s: float, seed: int, seeded_docs: int, bg_workers: int,
                     bg_rate: float, reports_dir: str = "reports") -> int:
    """A healthy AWR report: the background alone for duration_s between two snapshots - the first one only
    after a 15 s warm-up, so the ramp-up is not in the window. The report goes to
    reports/ (Reports panel) and is kept in reports/timelines/healthy/ as backup material."""
    print(f"Healthy baseline: background {bg_rate:,.0f} ops/s, {bg_workers} workers, "
          f"{duration_s / 60:.0f} min between two AWR snapshots\n", flush=True)
    plan = [("warm-up", 15), ("healthy baseline", duration_s), ("AWR report", REPORT_EST_S)]
    print("[timeline] plan " + json.dumps([[n, round(d)] for n, d in plan]), flush=True)

    def phase(i: int) -> None:
        print(f"[timeline] phase {i + 1}/{len(plan)} {plan[i][0]} @{time.time():.0f}", flush=True)

    stop_bg = threading.Event()
    bg = threading.Thread(target=workload.run, daemon=True, kwargs=dict(
        db=db, mix="oltp", workers=bg_workers, duration_s=duration_s + 3600, think_ms=0, rate=bg_rate,
        seed=seed, seeded_docs=seeded_docs, label="baseline-bg", stop_event=stop_bg, write_summary=False))
    snaps: list[int] = []
    interrupted = False
    try:
        bg.start()
        phase(0)
        time.sleep(15)
        snaps.append(awr.snapshot(db, "healthy baseline: start"))
        print(f"\n>>> AWR snapshot {snaps[-1]} (healthy baseline start) at {_stamp()}\n", flush=True)
        phase(1)
        time.sleep(duration_s)
    except KeyboardInterrupt:
        interrupted = True
        print("\ninterrupted - taking the end snapshot now", flush=True)
        print(f"[timeline] interrupted @{time.time():.0f}", flush=True)
    finally:
        if snaps:
            snaps.append(awr.snapshot(db, "healthy baseline: end"))
            print(f"\n>>> AWR snapshot {snaps[-1]} (healthy baseline end) at {_stamp()}\n", flush=True)
        stop_bg.set()
        bg.join(workload.RAMP_DOWN_S + 10)
    if len(snaps) < 2:
        return 130
    phase(2)
    b, e = snaps
    path = awr.save_report(db, b, e, "healthy-baseline", reports_dir)
    backup = os.path.join(reports_dir, TIMELINE_DIR, "healthy", f"{time.strftime('%Y%m%d-%H%M')}-healthy-awr-{b}-{e}.html")
    os.makedirs(os.path.dirname(backup), exist_ok=True)
    shutil.copyfile(path, backup)
    print(f"AWR report {b}-{e}: {path}\nkept for later (backup): {backup}", flush=True)
    print(f"[timeline] done @{time.time():.0f}", flush=True)
    return 130 if interrupted else 0


def _stamp() -> str:
    now = dt.datetime.now(dt.timezone.utc)
    return f"{now:%H:%M:%S} UTC / {now.astimezone():%H:%M:%S} local"


SKU_INDEX = "orders_items_sku"


def create_sku_index(db: Database) -> float:
    """The fix for scenario B; returns the build time in seconds."""
    t = time.perf_counter()
    db.orders.create_index([("items.sku", 1)], name=SKU_INDEX)
    return time.perf_counter() - t


def drop_sku_index(db: Database) -> bool:
    if SKU_INDEX not in db.orders.index_information():
        return False
    db.orders.drop_index(SKU_INDEX)
    return True


def timeline(db: Database, key: str, baseline_s: float, problem_s: float, recovery_s: float,
             seed: int, seeded_docs: int, bg_workers: int, bg_rate: float,
             reports_dir: str = "reports", cpus: int = 2, free: bool = False,
             shared_baseline: dict | None = None) -> int:
    """baseline -> problem -> recovery, background running throughout,
    AWR snapshot at every boundary and one AWR report per phase.
    B adds the fix: baseline -> B unindexed -> index build (B keeps running) -> B indexed.

    shared_baseline (timeline all): one dict for the whole series. The first run records the path of its
    baseline AWR report in it; later runs skip their own baseline phase and copy that report into their
    folder instead."""
    sc = scenario(key, free)
    reuse = shared_baseline.get("path") if shared_baseline else None
    if reuse and not os.path.isfile(reuse):
        reuse = None                        # the first run's baseline report failed - run our own
    describe(sc)
    print(f"  background: {bg_rate:,.0f} ops/s, {bg_workers} workers; scenario "
          + ("Always Free profile\n" if free else f"scaled for cpu_count {cpus}\n"))
    if key == "B":
        print("  phases: baseline -> scenario B (no index) -> index build (B keeps running) -> "
              "scenario B with index; the index is dropped again at the end\n")
        if drop_sku_index(db):
            print(f"  {SKU_INDEX} existed - dropped it so the run starts without the index\n", flush=True)
    if reuse:
        baseline_s = 0.0
        print(f"  baseline: shared - {os.path.basename(reuse)} (from scenario "
              f"{shared_baseline.get('key', '?')}) is copied into this scenario's folder, no baseline phase\n",
              flush=True)
    total = baseline_s + problem_s + recovery_s
    stop_bg = threading.Event()
    bg = threading.Thread(target=workload.run, daemon=True, kwargs=dict(
        db=db, mix="oltp", workers=bg_workers, duration_s=total + (3600 if key == "B" else 60), think_ms=0,
        rate=bg_rate, seed=seed, seeded_docs=seeded_docs, report_every=workload.REPORT_EVERY, label="timeline-bg",
        stop_event=stop_bg, write_summary=False))

    snaps: list[tuple[str, int, str]] = []
    run_id = time.strftime("%Y%m%d-%H%M")

    def snap(tag: str) -> None:
        sid = awr.snapshot(db, f"Scenario {key} (self-running): {tag}")
        snaps.append((tag, sid, _stamp()))
        print(f"\n>>> AWR snapshot {sid} ({tag}) at {_stamp()}\n", flush=True)

    if key == "B":
        names = ["baseline", "scenario-B", "index-build", "scenario-B-indexed"]
    else:
        names = ["baseline", f"scenario-{key}", "recovery"]
    if reuse:
        names = names[1:]                   # report numbers still start at 2 (1 = the copied baseline)
    stop_sc = threading.Event()
    sc_thread = None
    interrupted = False
    # Progress markers for the UI's progress bar: one plan line, one line per phase start (epoch seconds).
    plan = [("warm-up", 15)] + ([] if reuse else [("baseline", baseline_s)]) + [(f"scenario {key}", problem_s)]
    plan += ([("index build", INDEX_BUILD_EST_S), ("scenario B, indexed", recovery_s)] if key == "B"
             else [("recovery", recovery_s)])
    plan.append(("AWR reports", REPORT_EST_S * (len(plan) - 1)))
    print("[timeline] plan " + json.dumps([[n, round(d)] for n, d in plan]), flush=True)

    nxt = iter(range(len(plan)))

    def phase(i: int | None = None) -> None:
        i = next(nxt) if i is None else i
        print(f"[timeline] phase {i + 1}/{len(plan)} {plan[i][0]} @{time.time():.0f}", flush=True)

    out_dir = timeline_dir(reports_dir, key)
    if reuse:
        # copy2 keeps the original's mtime, so the UI lists it before this run's own reports
        os.makedirs(out_dir, exist_ok=True)
        dest = os.path.join(out_dir, f"{run_id}-1-" + os.path.basename(reuse).split("-1-", 1)[-1])
        shutil.copy2(reuse, dest)
        print(f"  baseline report copied: {dest}\n", flush=True)
    try:
        bg.start()
        phase()
        time.sleep(15)                      # let the background reach steady state
        if not reuse:
            snap("baseline start")
            phase()
            time.sleep(baseline_s)
        snap(f"scenario {key} start")
        phase()
        if key == "B":
            sc_thread = threading.Thread(target=run_streams, daemon=True, args=(
                db, sc.streams, total + 3600, seed, seeded_docs, stop_sc, cpus))
            sc_thread.start()
            time.sleep(problem_s)
            snap("index build start")
            phase()
            print(f"creating {SKU_INDEX} while scenario B and the background keep running ...", flush=True)
            print(f"index {SKU_INDEX} created in {create_sku_index(db):.1f} s", flush=True)
            snap("index built")
            phase()
            time.sleep(recovery_s)
            stop_sc.set()
            sc_thread.join(30)
            snap("scenario B (indexed) end")
        else:
            run_streams(db, sc.streams, problem_s, seed, seeded_docs, cpus=cpus)
            snap(f"scenario {key} end")
            phase()
            time.sleep(recovery_s)
            snap("recovery end")
    except KeyboardInterrupt:
        interrupted = True
        print("\ninterrupted - taking a final snapshot", flush=True)
        print(f"[timeline] interrupted @{time.time():.0f}", flush=True)
        stop_sc.set()
        snap("interrupted")
    finally:
        stop_sc.set()
        stop_bg.set()
        if sc_thread is not None:
            sc_thread.join(workload.RAMP_DOWN_S + 10)
        bg.join(workload.RAMP_DOWN_S + 10)
        if key == "B":
            try:
                if drop_sku_index(db):
                    print(f"\n{SKU_INDEX} dropped - orders is back to the seeded state", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"\ncould not drop {SKU_INDEX} ({str(e)[:120]}) - run: mlg seed", flush=True)

    # Fallback material: the AWR reports go into one folder per scenario, reports/timelines/scenario-<X>/,
    # named <run>-<n>-<phase>-awr-<snaps>.html. Runs accumulate there (you manage the folder); the reset
    # archives top-level files of reports/ only, and the UI lists the folder on the matching step.
    phase(len(plan) - 1)
    print("\nPhase windows (use these in Performance Hub / AWR):")
    if reuse:
        print(f"  {'baseline':<18} shared with scenario {shared_baseline.get('key', '?')}'s run\n"
              f"                     {dest}")
    for i in range(len(snaps) - 1):
        name = names[i] if i < len(names) else f"phase{i}"
        (_, s1, w1), (_, s2, w2) = snaps[i], snaps[i + 1]
        fname = f"{run_id}-{i + 1 + (1 if reuse else 0)}-{name}-awr-{s1}-{s2}.html"
        try:
            path = awr.save_report(db, s1, s2, name, path=os.path.join(out_dir, fname))
            if shared_baseline is not None and not reuse and name == "baseline":
                shared_baseline.update(path=path, key=key)
        except Exception as e:  # noqa: BLE001 - report generation must not lose the run
            path = f"(AWR report failed: {str(e)[:120]})"
        print(f"  {name:<18} snaps {s1}-{s2}  {w1}  ->  {w2}\n                     {path}")
    print(f"[timeline] done @{time.time():.0f}", flush=True)
    if key == "C":
        disconnect(db)
    return 130 if interrupted else 0
