"""herdr popup: show one omac decision and write back the chosen label (SPEC §4.2).

Started by the relay via `plugin.pane.open` with OMAC_HERDR_REQUEST=<request file>.
Exits by itself when the request is answered elsewhere or its relay died
(omac timed out), so no stale popup blocks the next decision.
"""
from __future__ import annotations

import json
import os
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))

from omac_herdr import core                                   # noqa: E402
from omac_herdr.relay import answer_path, pid_alive, wait_line  # noqa: E402

BOLD, DIM, RESET = "\033[1m", "\033[2m", "\033[0m"


def load_request() -> "tuple[Path, dict] | None":
    raw = os.environ.get("OMAC_HERDR_REQUEST", "")
    path = Path(raw)
    requests = core.state_dir() / "requests"
    # Only read request files from our own state dir.
    if not raw or not core.is_within(path, requests) or not path.is_file():
        return None
    try:
        return path, json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def render(req: dict) -> None:
    width = max(40, min(100, os.get_terminal_size(sys.stdout.fileno()).columns - 2)) if sys.stdout.isatty() else 80
    who = " · ".join(x for x in (req.get("harness"), req.get("pane"), req.get("workdir")) if x)
    print(f"{BOLD}{req['title']}{RESET}")
    if who:
        print(f"{DIM}{who}{RESET}")
    print()
    for line in req.get("text", "").splitlines():
        print(textwrap.fill(line, width) if line.strip() else "")
    print()
    for i, label in enumerate(req["labels"], 1):
        mark = f"  {DIM}(default){RESET}" if label == req.get("default") else ""
        print(f"  {i:2d}) {label}{mark}")
    print(f"\n{DIM}Number + Enter. Enter alone = default. q = cancel (deny).{RESET}")


def choose(req: dict, line: str) -> "str | None":
    raw = line.strip()
    if raw.lower() == "q":
        return ""
    if raw == "":
        return req.get("default") or ""
    if raw.isdigit() and 1 <= int(raw) <= len(req["labels"]):
        return req["labels"][int(raw) - 1]
    return None


def main() -> int:
    loaded = load_request()
    if loaded is None:
        print("omac-herdr: no pending decision.")
        return 1
    path, req = loaded
    render(req)
    while True:
        print("> ", end="", flush=True)
        line = None
        while line is None:
            if not path.exists() or not pid_alive(int(req.get("relay_pid", 0))):
                print("\nThis request expired (omac timed out and denied it).")
                return 0
            line = wait_line(0.5)
        if line == "":                       # EOF
            return 1
        choice = choose(req, line)
        if choice is None:
            print(f"Enter 1-{len(req['labels'])}, Enter or q.")
            continue
        if not path.exists() or not pid_alive(int(req.get("relay_pid", 0))):
            print("This request expired before the answer arrived; omac denied it.")
            return 0
        answer = answer_path(path)
        tmp = answer.with_name(answer.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(choice)
        os.replace(tmp, answer)
        return 0


if __name__ == "__main__":
    sys.exit(main())
