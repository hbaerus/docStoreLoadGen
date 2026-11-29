"""`mlg reset`: back to the starting point of a session.

1. the whole Prepare section (`mlg prepare`: setup, pre-flight check, data and indexes to the
   seeded state incl. a clean bottom-up state)
2. reports/ emptied: files move to reports/archive/<timestamp>/ (nothing is deleted)
The UI then shows all Prepare steps green and everything else from scratch.
"""
from __future__ import annotations

import os
import shutil
import time

from .config import Config
from .prepare import run as prepare_run

REPORTS = "reports"


def archive_reports(reports_dir: str = REPORTS) -> tuple[int, str | None]:
    """Move all top-level files of reports/ into reports/archive/<timestamp>/."""
    if not os.path.isdir(reports_dir):
        return 0, None
    files = [f for f in os.listdir(reports_dir)
             if not f.startswith(".") and os.path.isfile(os.path.join(reports_dir, f))]
    if not files:
        return 0, None
    dest = os.path.join(reports_dir, "archive", time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(dest, exist_ok=True)
    for f in files:
        shutil.move(os.path.join(reports_dir, f), os.path.join(dest, f))
    return len(files), dest


def run(cfg: Config, threads: int = 8) -> int:
    rc = prepare_run(cfg, threads)
    if rc != 0:
        print("prepare did not complete - reports left unchanged")
        return rc
    n, dest = archive_reports()
    print(f"\nreports: {n} file(s) moved to {dest}" if n else "\nreports: nothing to archive")
    return 0
