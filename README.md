# docStoreLoadGen

A monitoring demo kit for Oracle Autonomous AI Database, driven through the Oracle Database API for MongoDB.

> Not affiliated with, sponsored or endorsed by MongoDB, Inc. See [Trademarks](#trademarks).
> This kit is NOT supported by Oracle World Wide Technical Support.

A self-contained kit that drives a MongoDB-API workload against **Oracle Autonomous AI Database
(26ai)** so you can demonstrate database-side monitoring: Performance Hub, ASH, SQL Monitor and AWR.

Everything the workload does goes through the MongoDB wire protocol (pymongo / mongosh).
SQL as ADMIN is used for the administrative side only: creating the demo user (it has to exist before it
can log in through the MongoDB API), checks, cleanup of orphaned transactions and the UI's monitoring -
see [What ADMIN is used for](#what-admin-is-used-for).

> **Provided as is.** A demo and teaching kit, not a product: no warranty (see `LICENSE`), no support, and not
> an official Oracle product. Run it only against a dedicated, non-production database - see
> [Use a dedicated database](#use-a-dedicated-database).

> Status: complete kit - data, background workload, problem scenarios, bottom-up demo, control-plane UI.
> Presenting: see [RUNBOOK.md](RUNBOOK.md).

## Prerequisites

> **Platforms:** developed and tested on macOS. Linux should work (Podman or Docker), but is less tested.
> No other operating system is supported yet - Windows included.

| Item | Requirement |
|---|---|
| Database | Autonomous AI Database (AJD or ATP), **26ai**, **4 or 8 ECPU** (8 recommended; the workload is sized from the CPU count and was measured on these two sizes), compute auto-scaling **off** - or an **Always Free** database, without performance guarantees (see [below](#always-free-databases)). `conntest`, `doctor` and the UI check it |
| Network | Access control list configured (or private endpoint); **mTLS: not required** |
| Internet (build) | `./mlg.sh build` downloads the base image, pymongo, python-oracledb and mongosh - see [THIRD_PARTY.md](THIRD_PARTY.md) |
| Client | macOS (tested) or Linux (should work), amd64 or arm64, with Podman (or Docker: `ENGINE=docker`). The load generator uses one CPU per ~2,000 ops/s: for 8 ECPU it needs at least 4 CPUs - on macOS give the Podman machine 4 CPUs (`podman machine inspect`, `podman machine set --cpus 4`); on Linux containers use the host's CPUs (`nproc`) |

### Always Free databases

An Always Free Autonomous AI Database (26ai) is supported, **but no performance behavior is guaranteed**.
Always Free gives no guarantees on performance or resources, so throughput, timings and plans can differ
from run to run and from what is described here. `conntest`, `check`, `doctor` and the UI report it as WARN.

The kit detects Always Free and switches to its own profile, measured on a 2-CPU Always Free database:

* Lower background rates (`normal` ~800 ops/s with 16 workers) and at most ~30 workers in total, because
  Always Free allows at most 30 simultaneous database sessions
  ([Always Free Autonomous AI Database](https://docs.oracle.com/iaas/autonomous-database-shared/doc/autonomous-always-free.html)).
* Scenarios A and D use variants re-measured for 2 CPUs; B and C are unchanged.
* PX servers are not always allocated: the same statement may run parallel or be downgraded to serial.

The expected values in [RUNBOOK.md](RUNBOOK.md) are from 4 and 8 ECPU and do not apply to Always Free.

### Distance to the database

Use a database in a region close to the client. The presets and scenarios were measured at ~10 ms client
latency, and a paced workload worker does at most one operation per round trip: at 115 ms (California to
Tokyo) the 4 ECPU background reaches ~400 instead of 2,000 ops/s, and the scenarios are weaker. More workers
are no way out - hundreds of concurrent sessions run into the database's limits (`ORA-03113`, `ORA-12523`).

`conntest`, `doctor`, `check`, `run`, `baseline`, `timeline` and `inject` measure the client latency and warn
above 30 ms. During a run, a background that stays below 80% of its target for 30 s gets a `WARN` line with
the likely cause: failed operations, a busy database, latency, or the client's CPU.

In the UI, 'Database connection' and 'Check that the environment is ready' show the latency as a warning
(`done ✓ · with warning`), the database chip in the header turns yellow (`far`), the background and scenario
chips show `below target` or `far database` (details in the tooltip), and the Running panel shows the latest
warning under the job.

### Inputs you need (go into `.env`, never into the repo)

| Variable | Where to get it |
|---|---|
| `MLG_MONGO_HOST` | ADB console → Tool configuration → MongoDB API → **public access URL**; paste it as shown (`mongodb://[user:password@]HOST:27017/...`), the kit keeps only the host |
| `MLG_ORACLE_DSN` | ADB console → Database connection → TLS → connect string of the `_tp` service |
| `MLG_ADMIN_PASSWORD` | ADMIN password - see [What ADMIN is used for](#what-admin-is-used-for) |
| `MLG_APP_USER`, `MLG_APP_PASSWORD` | Demo user that `setup` creates (default `MLG`). The password is optional: if empty, the kit generates a strong one and stores it in `.env` |

## Quick start

> **Linux:** no Podman machine is involved. `mlg.sh` runs the container as your user, so `reports/` and `.env`
> stay yours (rootless Podman, rootful or rootless Docker). On a server without a browser, reach the UI
> through an SSH tunnel: `ssh -L 8080:127.0.0.1:8080 <user>@<host>`, then open http://127.0.0.1:8080 locally.

> **macOS:** keep the kit outside `~/Documents`, `~/Desktop` and `~/Downloads`. macOS privacy protection
> blocks Podman from reading those folders (`faccessat ... operation not permitted`).

**With the control-plane UI (recommended):**

```bash
git clone https://github.com/hbaerus/docStoreLoadGen.git && cd docStoreLoadGen
./mlg.sh build              # build the client image (python + pymongo + oracledb + mongosh), a few minutes
./mlg.sh ui                 # creates .env if missing; open http://127.0.0.1:8080
```

In the browser: **0 · Database connection** (enter host, TLS connect string, passwords - stored in `.env`,
never in the repo), then **1 · Prepare** top to bottom (Setup, Pre-flight check, Load or reset the data: first
load ~6 min). On macOS, `start-ui.command` (double-click) starts the Podman machine, builds if needed and opens the browser.

**Command line only (plan B, same steps):**

```bash
cp .env.example .env        # fill in host, TLS connect string, passwords
./mlg.sh conntest           # connection, database size (4 or 8 ECPU, or Always Free), MongoDB API host
./mlg.sh prepare            # setup + pre-flight check + load/reset data (first load ~6 min)
./mlg.sh check              # read-only: is the environment ready?
./mlg.sh run --duration 30m # healthy background OLTP load on `orders` (normal: 1,000 ops/s per database CPU)
./mlg.sh mongosh            # interactive mongosh as the demo user
./mlg.sh reset              # end of session: seeded state, reports archived
./mlg.sh teardown           # idempotent: drop the demo user and everything it owns
```

Reports (AWR, SQL Monitor, run summaries) are written to `reports/` next to `mlg.sh`
(mounted into the container as `/kit/reports`; not tracked by git).

`setup` and `teardown` can be run any number of times. `setup` always sets the demo user's password to the one
in `.env` - an existing user's password is not assumed to be known - re-applies the grants, and proves the
password by logging in as the demo user.

### What `setup` changes

* Creates (or syncs) user `MLG_APP_USER` with `SODA_APP`, `CREATE SESSION`, `CREATE TABLE`,
  quota on `DATA`, and enables the schema for ORDS – the documented MongoDB API prerequisites.
* Optional: `EXECUTE ON CS_SESSION` (parallel index creation through the API).
* Diagnostics grants (skip with `--no-diag`): `SELECT_CATALOG_ROLE`, `ADVISOR`,
  `EXECUTE ON DBMS_SQLTUNE`, `EXECUTE ON DBMS_WORKLOAD_REPOSITORY`, so SQL Monitor, ASH and AWR
  can be queried from mongosh through the `$sql` stage.
* Sets `AUTO_INDEX_MODE` to `OFF` (database-wide; skip with `--keep-auto-index`) so automatic
  indexing cannot silently fix the demo's missing index. Automatic SPM settings are reported, not changed.

### What ADMIN is used for

The kit connects as ADMIN over SQL (python-oracledb thin, TLS) for these, and for nothing else:

| Where | What ADMIN does |
|---|---|
| `setup` (also step 1 of `prepare`) | Creates or syncs the demo user, grants, ORDS enablement; sets `AUTO_INDEX_MODE` (see above) |
| `teardown` | Locks the demo user, kills its sessions, drops it with everything it owns |
| `conntest`, `check`, `doctor` | Read-only: version, service, database size, the demo user's grants, recent activity (ASH) of the demo user and of other sessions |
| `cleanup`; automatically before `fix`, scenario runs (`inject`, `timeline`) and the data step of `prepare` | Kills idle sessions **of the demo user** that hold a transaction open for more than 10 s (orphans of an interrupted scenario C). Other users' sessions are never touched |
| Control-plane UI | Reads the database size (also before the demo user exists), and polls ASH, sessions and AWR snapshots over a separate connection tagged `mlg-ui-monitor`, so the polling never counts as demo workload |

### Use a dedicated database

Run the kit on a database that nothing else depends on:

* `setup` turns automatic indexing off **database-wide**.
* The kit kills sessions of the demo user (see above) and `teardown` drops it with everything it owns.
* The scenarios create contention on purpose; scenario D saturates the database's CPU.
* The workload numbers assume an otherwise idle database; `check` warns when other sessions keep it busy.

## Authors

Hermann Baer, with Claude (Anthropic) as co-author - see [AUTHORS.md](AUTHORS.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Licensing

Copyright (c) 2026 Oracle and/or its affiliates. Licensed under the Universal Permissive License
(UPL), Version 1.0 (see `LICENSE`). The kit contains only original code and uses
only publicly documented Oracle and MongoDB interfaces. The open-source components the build downloads
(base image, pymongo, python-oracledb, mongosh) and their licenses are listed in [THIRD_PARTY.md](THIRD_PARTY.md).

## Trademarks

MongoDB and Mongo are trademarks of MongoDB, Inc. This project is not affiliated with, sponsored or
endorsed by MongoDB, Inc.; the names are used only to refer to the MongoDB wire protocol, the MongoDB drivers
and tools (pymongo, mongosh) and the Oracle Database API for MongoDB. Oracle is a registered
trademark of Oracle and/or its affiliates.

## References

* [Using Oracle AI Database API for MongoDB (Autonomous)](https://docs.oracle.com/en-us/iaas/autonomous-database-serverless/doc/mongo-using-oracle-database-api-mongodb.html)
* [Oracle Database API for MongoDB – supported commands and stages](https://docs.oracle.com/en/database/oracle/mongodb-api/mgapi/support-mongodb-apis-operations-and-data-types-reference.html)
* [Performance Hub for Autonomous Database](https://docs.oracle.com/en-us/iaas/autonomous-database-serverless/doc/autonomous-monitor-perf-hub.html)
