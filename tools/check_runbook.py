"""Fails if RUNBOOK.md lost touch with the UI: every step's command line and mongosh snippet
must appear verbatim. Run: python tools/check_runbook.py"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from mlg.ui import steps  # noqa: E402

text = (pathlib.Path(__file__).resolve().parents[1] / "RUNBOOK.md").read_text()
missing = []
for sec in steps.catalogue():
    for st in sec["steps"]:
        if st["action"] and f"### {st['id']} " not in text and f"#### {st['id']} " not in text and st["id"][0] != "x":
            missing.append(f"{st['id']}: no section")
        for kind in ("cli", "mongosh"):
            if st[kind] and st[kind] not in text:
                missing.append(f"{st['id']}: {kind} differs")
print("\n".join(missing) or "RUNBOOK.md matches the UI steps")
sys.exit(1 if missing else 0)
