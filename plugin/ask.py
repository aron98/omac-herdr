"""herdr pane/popup: show one omac decision and write back the chosen label (SPEC §4.2).

Started by the relay via `plugin.pane.open` with OMAC_HERDR_REQUEST=<request file>,
normally as a split below the waiting agent. A choice's key (1-9, then a, b, …) selects it
and Enter confirms, so one stray key can never e.g. allow a host permanently. Enter with
nothing selected = omac's default (deny); Esc/q = cancel (deny). A countdown shows when omac will
deny on its own. Exits by itself when the request is answered elsewhere or its relay
died (omac timed out), so no stale pane is left behind.
"""
from __future__ import annotations

import json
import os
import select
import sys
import termios
import textwrap
import time
import tty
from pathlib import Path

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))

from omac_herdr import core                    # noqa: E402
from omac_herdr.relay import answer_path, pid_alive  # noqa: E402

BOLD, DIM, YELLOW, RED, RESET = "\033[1m", "\033[2m", "\033[33m", "\033[31m", "\033[0m"
KEYS = "123456789abcdefghijklmnoprstuvwxyz"     # no "q": that cancels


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
    who = " · ".join(x for x in (req.get("harness"), req.get("workdir")) if x)
    print(f"{BOLD}{req['title']}{RESET}  {DIM}{who}{RESET}")
    for line in req.get("text", "").splitlines():
        print(textwrap.fill(line, width) if line.strip() else "")
    print()
    for i, label in enumerate(req["labels"][: len(KEYS)]):
        mark = f"  {DIM}(default){RESET}" if label == req.get("default") else ""
        print(f"  {BOLD}{KEYS[i]}{RESET}) {label}{mark}")
    print(f"\n{DIM}Press a key to select, Enter to confirm. Enter alone = default (deny) · Esc/q = cancel (deny).{RESET}")


def step(req: dict, selected: "str | None", key: str) -> "tuple[str | None, str | None]":
    """Apply one key. Returns (selected, decided): decided is the final label, "" for
    cancel, or None while still choosing. Keys only select; Enter confirms."""
    if key in ("\x1b", "q"):
        return selected, ""
    if key in ("\r", "\n"):
        return selected, selected if selected is not None else (req.get("default") or "")
    index = KEYS.find(key.lower()) if key else -1
    if 0 <= index < len(req["labels"]):
        return req["labels"][index], None
    return selected, None


def countdown(req: dict) -> str:
    deadline = req.get("deadline")
    if not isinstance(deadline, (int, float)):
        return ""
    left = max(0, int(deadline - time.time() + 0.5))
    color = RED if left <= 10 else YELLOW if left <= 30 else DIM
    return f"{color}⏱ omac denies in {left} s{RESET}"


def read_key(timeout: float) -> "str | None":
    """One key press, or None. Input that arrives as a burst (several characters at once:
    pasted, or typed into the pane by a program such as `herdr pane run`) is ignored as a
    whole: a decision must come from a person pressing keys (verified: injected text once
    selected and confirmed "Deny permanently")."""
    ready, _, _ = select.select([sys.stdin], [], [], timeout)
    if not ready:
        return None
    data = os.read(sys.stdin.fileno(), 256)
    if not data:
        return "\x04"
    return key_from_chunk(data)


def key_from_chunk(data: bytes) -> "str | None":
    if len(data) == 1:
        return data.decode(errors="ignore") or None
    if data in (b"\r\n", b"\n\r"):
        return "\r"
    return None              # burst, paste or an escape sequence (arrows etc.): not a decision


def write_answer(path: Path, choice: str) -> None:
    answer = answer_path(path)
    tmp = answer.with_name(answer.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(choice)
    os.replace(tmp, answer)


def main() -> int:
    loaded = load_request()
    if loaded is None:
        print("omac-herdr: no pending decision.")
        return 1
    path, req = loaded
    render(req)
    interactive = sys.stdin.isatty()
    saved = termios.tcgetattr(sys.stdin) if interactive else None
    if interactive:
        tty.setcbreak(sys.stdin.fileno())          # one key, no Enter needed, no echo
    selected = None
    try:
        while True:
            alive = path.exists() and pid_alive(int(req.get("relay_pid", 0)))
            if not alive:
                print(f"\r\033[K{DIM}This request expired (omac timed out and denied it).{RESET}")
                time.sleep(1.5)
                return 0
            pick = f"   {BOLD}→ {selected}{RESET} {DIM}(Enter to confirm){RESET}" if selected else ""
            print(f"\r\033[K{countdown(req)}{pick}", end="", flush=True)
            key = read_key(0.5)
            if key is None:
                continue
            if key == "\x04":                       # EOF
                return 1
            selected, choice = step(req, selected, key)
            if choice is None:
                continue
            if not path.exists() or not pid_alive(int(req.get("relay_pid", 0))):
                continue                            # expired meanwhile: the loop reports it
            write_answer(path, choice)
            print(f"\r\033[K{BOLD}{choice or 'Cancelled (deny)'}{RESET}")
            return 0
    finally:
        if saved is not None:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, saved)


if __name__ == "__main__":
    sys.exit(main())
