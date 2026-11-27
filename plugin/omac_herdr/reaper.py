"""Detached cleanup for a relay that omac killed (SIGKILL on timeout).

Usage: python3 -m omac_herdr.reaper <relay-pid> <request-file>
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from . import frontends
from .herdr import HerdrError
from .relay import answer_path, pid_alive

MAX_WAIT_SECONDS = 15 * 60          # omac's longest dialog timeout is 5 minutes


def main(argv) -> int:
    relay_pid, req_file = int(argv[0]), Path(argv[1])
    deadline = time.time() + MAX_WAIT_SECONDS
    while pid_alive(relay_pid) and time.time() < deadline:
        time.sleep(1)
    if not req_file.exists():           # the relay finished normally and cleaned up
        return 0
    try:
        request = json.loads(req_file.read_text())
        (frontends.Core if request.get("frontend") == frontends.CORE else frontends.Tui).reap(request)
    except (OSError, ValueError, HerdrError, RuntimeError):
        pass
    for path in (req_file, answer_path(req_file)):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
