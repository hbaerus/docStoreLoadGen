#!/usr/bin/env bash
# macOS: double-click to start the control plane (builds the image on first use) and open the browser.
cd "$(dirname "$0")" || exit 1
command -v podman >/dev/null || { echo "Podman not found - install it first."; read -r; exit 1; }
podman machine inspect --format '{{.State}}' 2>/dev/null | grep -q running || podman machine start
podman image exists localhost/docstoreloadgen:latest || ./mlg.sh build
( sleep 3; open "http://127.0.0.1:${MLG_UI_PORT:-8080}" ) &
./mlg.sh ui
