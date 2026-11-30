"""omac-herdr doctor: run all health checks and print a report.

Opened as a herdr popup by the `doctor` action, or run directly: python3 plugin/doctor.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))

from omac_herdr.doctor import FAIL, INFO, OK, WARN, run_all  # noqa: E402

from omac_herdr.core import extend_path  # noqa: E402
os.environ["PATH"] = extend_path()       # ~/.local/bin etc. (core.extend_path)

COLOR = sys.stdout.isatty()
MARK = {OK: ("✓", "32"), WARN: ("!", "33"), FAIL: ("✗", "31"), INFO: ("i", "36")}


def paint(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if COLOR else text


def main() -> int:
    print(paint("omac-herdr doctor", "1"), "\n")
    print("Checking… (the sandbox probes take a few seconds)\n", flush=True)
    checks = run_all()
    for check in checks:
        mark, color = MARK[check.status]
        print(f" {paint(mark, color)} {paint(check.name, '1')}: {check.detail}")
        if check.fix and check.status in (WARN, FAIL):
            print(f"     → {check.fix}")
        elif check.fix and check.status == OK:
            print(f"     {check.fix}")
    failed = sum(c.status == FAIL for c in checks)
    warned = sum(c.status == WARN for c in checks)
    print(f"\n{failed} problem(s), {warned} warning(s).")
    if sys.stdin.isatty():
        input("\nPress Enter to close.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
