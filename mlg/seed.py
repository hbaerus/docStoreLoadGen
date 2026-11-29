"""Idempotent, deterministic seeding through the MongoDB API.

A collection is (re)built only if its marker in `mlg_meta` does not match the
requested (seed, docs, schema version) or the document count is off.
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import conn, datagen
from .config import Config

META = "mlg_meta"
BATCH = 1000

# Collection plans. orders: background OLTP (indexed for its normal access paths,
# items.sku deliberately NOT indexed -> scenario B). orders_demo: bottom-up demo,
# no secondary index; the presenter creates it live.
PLANS = {
    "orders": {
        "docs_env": "MLG_ORDERS_DOCS", "docs_default": 1_000_000,
        "indexes": [
            ([("customerId", 1), ("orderDate", -1)], "orders_cust_date"),
            ([("orderNo", 1)], "orders_orderno"),
        ],
    },
    "orders_demo": {
        "docs_env": "MLG_DEMO_DOCS", "docs_default": 2_000_000,
        "indexes": [],
    },
}


def _seed_value() -> int:
    return int(os.environ.get("MLG_SEED", "42"))


def _docs(name: str, override: int | None) -> int:
    p = PLANS[name]
    return override or int(os.environ.get(p["docs_env"], p["docs_default"]))


def _insert_range(db, name: str, seed: int, start: int, count: int) -> int:
    db[name].insert_many(datagen.batch(seed, start, count), ordered=False)
    return count


def seed_collection(cfg: Config, name: str, docs: int, threads: int, force: bool,
                    max_seconds: float | None = None) -> bool:
    """Load `name`; resumable. Returns True when the collection is complete."""
    db = conn.mdb(cfg)
    seed = _seed_value()
    want = {"seed": seed, "docs": docs, "schema": datagen.SCHEMA_VERSION}
    meta = db[META].find_one({"_id": name}) or {}
    same_plan = all(meta.get(k) == v for k, v in want.items())
    exists = name in db.list_collection_names()

    count = db[name].estimated_document_count() if exists else -1
    if not force and same_plan and meta.get("status") == "complete" and count >= docs:
        print(f"{name}: up to date ({docs:,} docs, seed {seed}) - skipping load")
        if count > docs:
            # documents added by the background workload: trim back to the seeded set
            print("  removing workload-inserted documents ...", flush=True)
            r = db[name].delete_many({"_id": {"$gt": docs}})
            print(f"  removed {r.deleted_count:,} workload-inserted documents")
    else:
        if force or not same_plan or not exists or meta.get("status") != "loading":
            print(f"{name}: building {docs:,} docs with seed {seed}, {threads} threads")
            db.drop_collection(name)
            # dropped collections go to the recycle bin; keep the schema clean
            conn.sql_rows(db, "begin execute immediate 'purge recyclebin'; end;")
            db.create_collection(name)
            start = 0
        else:
            start = int(meta.get("loadedThrough", 0))
            # discard a partially written tail from an interrupted run
            db[name].delete_many({"_id": {"$gt": start}})
            print(f"{name}: resuming at {start:,} of {docs:,}")
        db[META].replace_one({"_id": name}, {"_id": name, **want, "status": "loading",
                                             "loadedThrough": start}, upsert=True)
        t0, done, nxt = time.time(), start, start
        deadline = t0 + max_seconds if max_seconds else None
        with ThreadPoolExecutor(max_workers=threads) as ex:
            inflight = set()
            while nxt < docs or inflight:
                while nxt < docs and len(inflight) < threads * 2 and \
                        (deadline is None or time.time() < deadline):
                    n = min(BATCH, docs - nxt)
                    inflight.add(ex.submit(_insert_range, db, name, seed, nxt, n))
                    nxt += n
                if not inflight:
                    break
                fin = next(as_completed(inflight))
                inflight.discard(fin)
                done += fin.result()
                if done % 50_000 < BATCH or done == docs:
                    rate = (done - start) / max(time.time() - t0, 1e-6)
                    print(f"  {done:>11,} / {docs:,}  {rate:,.0f} docs/s", flush=True)
        # every submitted batch finished -> [0, nxt) is complete
        complete = nxt >= docs
        db[META].update_one({"_id": name}, {"$set": {
            "loadedThrough": nxt, "status": "complete" if complete else "loading",
            "loadedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}})
        if not complete:
            print(f"  paused at {nxt:,} (time budget); re-run `mlg seed` to continue")
            return False

    # Indexes: ensure exactly the planned secondary indexes exist (demo index is removed).
    planned = {ix_name for _, ix_name in PLANS[name]["indexes"]}
    for ix in db[name].list_indexes():
        if ix["name"] != "_id_" and ix["name"] not in planned:
            print(f"  dropping unplanned index {ix['name']}", flush=True)
            db[name].drop_index(ix["name"])
    for keys, ix_name in PLANS[name]["indexes"]:
        db[name].create_index(keys, name=ix_name)
        print(f"  index {ix_name} present", flush=True)

    # Optimizer statistics, so plans are stable from the first query on.
    print("  gathering optimizer statistics ...", end=" ", flush=True)
    t = time.time()
    conn.sql_rows(db, f"""begin dbms_stats.gather_table_stats(ownname => user,
                      tabname => '"{name}"', cascade => true, no_invalidate => false); end;""")
    print(f"done in {time.time() - t:.0f} s", flush=True)
    return True


def run(cfg: Config, only: str | None, docs: int | None, threads: int, force: bool,
        max_seconds: float | None = None) -> int:
    """Exit code 0 = all complete, 3 = paused by time budget (re-run to resume)."""
    names = [only] if only else list(PLANS)
    t0 = time.time()
    for n in names:
        left = None if max_seconds is None else max(1.0, max_seconds - (time.time() - t0))
        if not seed_collection(cfg, n, _docs(n, docs), threads, force, left):
            return 3
    if "orders_demo" in names:
        # orders_demo now has no secondary index and fresh statistics = a clean bottom-up state
        conn.mdb(cfg)[META].replace_one({"_id": "demo"}, {"_id": "demo", "resetAt": time.time()}, upsert=True)
        print("bottom-up demo: clean state recorded")
    return 0
