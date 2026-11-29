"""`mlg prepare`: the whole Prepare section in one go - setup, pre-flight check, load/reset data.

Stops at the first failing part. Afterwards the UI shows Connection and every Prepare step done.
"""
from __future__ import annotations

from . import admin, doctor
from .config import Config
from .seed import run as seed_run


def run(cfg: Config, threads: int = 8) -> int:
    print("== 1/3 set up the demo schema ==")
    rc = admin.setup(cfg)
    if rc:
        print("\nsetup failed - stopping")
        return rc
    print("\n== 2/3 pre-flight check ==")
    rc = doctor.run(cfg)
    if rc:
        print("\npre-flight check failed - stopping")
        return rc
    print("\n== 3/3 load or reset the data ==")
    from .cleanup import kill_orphans
    kill_orphans(cfg, quiet=True)          # open transactions would block dropping the demo indexes
    rc = seed_run(cfg, None, None, threads, False)
    if rc:
        print("\ndata load did not complete - re-run to resume")
    return rc
