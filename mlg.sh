#!/usr/bin/env bash
# Wrapper: build once, then run any mlg command in the container. ./mlg.sh --help lists everything.
set -euo pipefail
cd "$(dirname "$0")"
IMG=localhost/docstoreloadgen:latest
ENGINE=${ENGINE:-podman}

usage() {
  cat <<'HELP'
docStoreLoadGen - monitoring demo kit for Oracle Autonomous AI Database, driven through the Oracle Database API for MongoDB

Usage:  ./mlg.sh <command> [options]          ./mlg.sh <command> --help   (options of one command)

Start here
  build                 build the client image (python, pymongo, oracledb, mongosh) - after every git pull
  ui                    control-plane web UI on http://127.0.0.1:8080 (MLG_UI_PORT to change)
  conntest              quick test of the connection settings in .env (ADMIN, MongoDB API host, size)

Prepare (in this order, or just: prepare)
  setup                 create/sync the demo user, grants, ORDS enablement (as ADMIN); idempotent
  doctor                pre-flight check of every capability the demo uses
  seed                  load or reset the data (orders 1M, orders_demo 2M); deterministic, resumable
  prepare               setup + doctor + seed, stops at the first failure
  check                 read-only: is the environment ready for a session? (seconds)

Bottom-up demo (one statement on orders_demo)
  demo <step>           reset | explain | monitor | report | index | stats | explain2 | monitor2 |
                        fullscan | parallel | pipeline | show
  mongosh               interactive mongosh as the demo user (snippets in RUNBOOK.md)

Top-down (the system)
  baseline              healthy AWR report: background alone between two snapshots, e.g.  baseline --duration 5m
  snapshot              AWR snapshot - marks the start of the AWR window (see Reports)
  run                   background workload, e.g.  run --duration 60m --intensity normal
  inject <A|B|C|D>      one problem scenario next to the running background, e.g.  inject B --duration 5m
  fix B                 the fix for scenario B: index on items.sku
  scenarios             what each scenario shows and where to look

Self-running (unattended; brings its own background)
  timeline <A|B|C|D>    baseline -> scenario -> recovery with AWR snapshots and one AWR report per phase,
                        e.g.  timeline B --baseline 5m --problem 5m --recovery 5m
                        reports go to reports/timelines/scenario-<X>/
  timeline all          A, B, C and D one after the other, without asking (~50 min with the defaults) -
                        seeds the backup AWR reports of all four scenarios

Reports
  snapshot              AWR snapshot now, e.g.  snapshot --label "after scenario B"
  awr [begin end]       AWR HTML report between two snapshots (default: the last two)
  sqlmon [sql_id]       SQL Monitor ACTIVE report (default: latest monitored statement of the demo user)

Wrap-up and maintenance
  reset                 end of session: data back to the seeded state, reports/ archived
  cleanup               kill the demo user's orphaned transactions (idle, open > 10 s)
  teardown              drop the demo user and all its data (when you are done with the database)
  uri                   print the MongoDB API connection URI
  shell                 bash inside the container

Files and settings
  .env                  connection settings (copy .env.example, or enter them in the UI); never committed
  reports/              all reports, on your machine
  ENGINE=docker         use Docker instead of Podman

Documentation: README.md (setup), RUNBOOK.md (the session step by step)
HELP
}

case "${1:-}" in
  ""|-h|--help|help) usage; exit 0 ;;
esac
case "${1:-} ${2:-}" in
  "shell -h"|"shell --help")     echo "./mlg.sh shell     bash inside the container (kit in /kit, reports in /kit/reports)"; exit 0 ;;
  "mongosh -h"|"mongosh --help") echo "./mlg.sh mongosh   interactive mongosh as the demo user; the snippets are in /kit/demo"; exit 0 ;;
  "build -h"|"build --help")     echo "./mlg.sh build     build the client image $IMG with $ENGINE - after every git pull"; exit 0 ;;
esac

case "$PWD" in
  "$HOME/Documents"*|"$HOME/Desktop"*|"$HOME/Downloads"*)
    if [ "$(uname -s)" = "Darwin" ] && [ "${ENGINE}" = "podman" ]; then
      echo "ERROR: $PWD is inside a macOS-protected folder (~/Documents, ~/Desktop, ~/Downloads)." >&2
      echo "       The Podman VM cannot read it (statfs/faccessat: operation not permitted)." >&2
      echo "       Clone the kit to a folder outside these three and run it from there." >&2
      exit 1
    fi ;;
esac

image_exists() { "$ENGINE" image exists "$IMG" 2>/dev/null || "$ENGINE" image inspect "$IMG" >/dev/null 2>&1; }

# The engine must answer before anything else. With Podman on macOS/Windows that needs a running
# Podman machine: start it if there is one, otherwise say how to create it.
ensure_engine() {
  command -v "$ENGINE" >/dev/null || { echo "$ENGINE not found - install it first (macOS: brew install $ENGINE)" >&2; exit 1; }
  "$ENGINE" info >/dev/null 2>&1 && return 0
  if [ "$ENGINE" != "podman" ]; then echo "$ENGINE is installed but not reachable - start it first ($ENGINE info)" >&2; exit 1; fi
  if [ -z "$(podman machine list --quiet 2>/dev/null)" ]; then
    echo "Podman is not reachable and there is no Podman machine. Create and start one (at least 4 CPUs):" >&2
    echo "  podman machine init --cpus 4 --memory 8192 && podman machine start" >&2
    exit 1
  fi
  echo "Podman machine is not running - starting it ..."
  podman machine start || { echo "Could not start the Podman machine (see above; podman machine list)" >&2; exit 1; }
  podman info >/dev/null 2>&1 || { echo "Podman machine started, but Podman is still not reachable (podman info)" >&2; exit 1; }
}
ensure_engine

if [ "${1:-}" = "build" ]; then
  # diagnosis only, see mlg/diag.py: MLG_PYMONGO=<version> and MLG_DIAG=1
  exec "$ENGINE" build ${MLG_PYMONGO:+--build-arg PYMONGO_VERSION=$MLG_PYMONGO} \
       ${MLG_DIAG:+--build-arg MLG_DIAG=$MLG_DIAG} -t "$IMG" -f Containerfile .
fi
# "<command> --help": argparse inside the image prints the options - no .env needed for that
for a in "$@"; do
  if [ "$a" = "-h" ] || [ "$a" = "--help" ]; then
    image_exists || { echo "Image $IMG not found - run: $0 build   (or: $0 --help for the command list)" >&2; exit 1; }
    exec "$ENGINE" run --rm --pull=never "$IMG" "$@"
  fi
done

if [ ! -f .env ]; then
  if [ "${1:-}" = "ui" ]; then cp .env.example .env; echo "Created .env from .env.example - enter the connection in the UI (step 0)."
  else echo "Missing .env (cp .env.example .env and fill it in, or use ./mlg.sh ui)" >&2; exit 1; fi
fi
image_exists || { echo "Image $IMG not found - run: $0 build" >&2; exit 1; }
mkdir -p reports
# pass the host time zone so "local" times in the output match your clock
HOST_TZ=${TZ:-$(readlink /etc/localtime 2>/dev/null | sed 's#.*/zoneinfo/##')}
RUN=("$ENGINE" run --rm --pull=never --env-file .env -e "TZ=${HOST_TZ:-UTC}" -e "MLG_HOST_REPORTS=$PWD/reports" -v "$PWD/reports:/kit/reports:Z")
# Only interactive commands get stdin; batch commands get a TTY for live output (if any),
# so lines pasted while they run stay in your shell instead of disappearing into the container.
TTY=(); [ -t 1 ] && TTY=(-t)   # ${TTY[@]+...} below: bash 3.2 (macOS) treats an empty array as unset under set -u
case "$1" in
  ui)      PORT=${MLG_UI_PORT:-8080}
           echo "Control plane: http://127.0.0.1:$PORT  (Ctrl-C to stop)"
           # .env is mounted so the UI's connection settings are written back to it
           "${RUN[@]}" ${TTY[@]+"${TTY[@]}"} -p "127.0.0.1:$PORT:8080" -v "$PWD/.env:/kit/.env:Z" -e "MLG_HOST_ENV=$PWD/.env" "$IMG" ui ;;
  shell)   "${RUN[@]}" -it --entrypoint bash "$IMG" ;;
  mongosh) "${RUN[@]}" -it -v "$PWD/demo:/kit/demo:ro,Z" --entrypoint bash "$IMG" -c 'mongosh "$(python -m mlg uri)"' ;;
  *)       "${RUN[@]}" ${TTY[@]+"${TTY[@]}"} "$IMG" "$@" ;;
esac
