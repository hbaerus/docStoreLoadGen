"""FAIL lines in red, WARN lines in yellow - on a terminal only (NO_COLOR disables it).
The UI colors the same lines itself (its job output arrives through a pipe, without ANSI codes)."""
from __future__ import annotations

import os
import sys

_CODES = {"FAIL": "31", "WARN": "33"}


def enabled() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def line(status: str, text: str) -> str:
    code = _CODES.get(status)
    return f"\033[{code}m{text}\033[0m" if code and enabled() else text


def summary(text: str, fails: int, warns: int) -> str:
    return line("FAIL" if fails else "WARN" if warns else "PASS", text)
