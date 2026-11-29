"""herdr pane/popup: show one omac decision and write back the chosen label (SPEC §4.2).

Started by the relay via `plugin.pane.open` with OMAC_HERDR_REQUEST=<request file>,
normally as a split below the waiting agent. Same controls as the Herdr app:

  hover a choice        highlights it
  click a choice        answer it
  its key (1-9, a, …)   select it; Enter confirms (a stray key never answers)
  Enter alone           omac's default (deny)
  Esc / q               cancel (deny)

Input that arrives as a burst (pasted, or typed into the pane by a program) is ignored.
A countdown shows when omac will deny on its own. The pane exits by itself when the
request is answered elsewhere or its relay died (omac timed out).
"""
from __future__ import annotations

import json
import os
import re
import select
import shutil
import signal
import sys
import termios
import textwrap
import time
import tty
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))

from omac_herdr import core                    # noqa: E402
from omac_herdr.relay import answer_path, pid_alive  # noqa: E402

BOLD, DIM, REV, YELLOW, RED, RESET = "\033[1m", "\033[2m", "\033[7m", "\033[33m", "\033[31m", "\033[0m"
KEYS = "123456789abcdefghijklmnoprstuvwxyz"     # no "q": that cancels
# Alternate screen, hidden cursor, mouse clicks and movement (1000 + 1003) in SGR form (1006).
SCREEN_ON = "\033[?1049h\033[?25l\033[?1000h\033[?1003h\033[?1006h"
SCREEN_OFF = "\033[?1006l\033[?1003l\033[?1000l\033[?25h\033[?1049l"
_MOUSE = re.compile(rb"\x1b\[<(\d+);(\d+);(\d+)([Mm])")


def load_request(argv=None) -> "tuple[Path, dict] | None":
    """The request comes from OMAC_HERDR_REQUEST (herdr TUI plugin pane) or from
    `--request FILE --state-dir DIR` (a Herdr Core terminal started by the relay on the
    agent's machine). Either way only files inside <state dir>/requests are read."""
    argv = sys.argv[1:] if argv is None else argv
    opts = dict(zip(argv[::2], argv[1::2])) if len(argv) % 2 == 0 else {}
    raw = opts.get("--request") or os.environ.get("OMAC_HERDR_REQUEST", "")
    state = opts.get("--state-dir")
    path = Path(raw)
    requests = (Path(state) if state and os.path.isabs(state) else core.state_dir()) / "requests"
    # Only read request files from our own state dir.
    if not raw or not core.is_within(path, requests) or not path.is_file():
        return None
    try:
        return path, json.loads(path.read_text())
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- input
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


def event_from_chunk(data: bytes) -> "Optional[Tuple[str, object]]":
    """("key", k), ("click", (x, y)) or None. Exactly one key press or one left-button
    press is accepted; bursts (paste, text typed by a program), other escape sequences,
    releases and wheel events are ignored."""
    if len(data) == 1:
        return ("key", data.decode(errors="ignore")) if data else None
    if data in (b"\r\n", b"\n\r"):
        return ("key", "\r")
    # Mouse reports only: anything mixed with text is ignored. A left-button press (possibly
    # with its release or pointer movement in the same read) is a click; pure pointer
    # movement (button code 35: motion, no button) is a hover at the last position.
    reports = list(_MOUSE.finditer(data))
    if not reports or b"".join(m.group(0) for m in reports) != data:
        return None
    presses = [m for m in reports if m.group(4) == b"M" and int(m.group(1)) & 32 == 0]
    if len(presses) == 1 and presses[0].group(1) == b"0" and all(
            m is presses[0] or m.group(4) == b"m" or int(m.group(1)) == 35 for m in reports):
        return ("click", (int(presses[0].group(2)), int(presses[0].group(3))))
    if all(int(m.group(1)) == 35 and m.group(4) == b"M" for m in reports):
        last = reports[-1]
        return ("hover", (int(last.group(2)), int(last.group(3))))
    return None


def key_from_chunk(data: bytes) -> "str | None":
    event = event_from_chunk(data)
    return event[1] if event and event[0] == "key" else None


# ---------------------------------------------------------------- drawing
_SGR = re.compile(r"\033\[[0-9;]*m")


def visible_len(text: str) -> int:
    return len(_SGR.sub("", text))


def clip(text: str, width: int) -> str:
    """Cut `text` to `width` visible characters, keeping colour codes intact. Nothing we draw
    may be wider than the pane: a wrapped line scrolls the screen (seen in a narrow pane in
    the Herdr app on Windows: the status line pushed the choices out of view)."""
    if visible_len(text) <= width:
        return text
    out, seen, i = [], 0, 0
    while i < len(text) and seen < max(0, width - 1):
        m = _SGR.match(text, i)
        if m:
            out.append(m.group(0))
            i = m.end()
            continue
        out.append(text[i])
        seen += 1
        i += 1
    return "".join(out) + "…" + RESET


def countdown(req: dict) -> str:
    deadline = req.get("deadline")
    if not isinstance(deadline, (int, float)):
        return ""
    left = max(0, int(deadline - time.time() + 0.5))
    color = RED if left <= 10 else YELLOW if left <= 30 else DIM
    return f"{color}⏱ omac denies in {left} s{RESET}"


def layout(req: dict, cols: int, rows: int) -> "Tuple[List[str], Dict[int, int]]":
    """Lines to draw (top to bottom, one per screen row) and {screen row (1-based): label
    index}. Choices and the status line always fit; the question text is shortened."""
    width = max(8, cols - 2)
    labels = req["labels"][: len(KEYS)]
    who = " · ".join(x for x in (req.get("harness"), req.get("workdir")) if x)
    head = [f"{BOLD}{req['title']}{RESET}  {DIM}{who}{RESET}"]
    body: List[str] = []
    for line in req.get("text", "").splitlines():
        body.extend(textwrap.wrap(line, width) or [""])
    room = max(0, rows - len(head) - len(labels) - 3)        # blank before choices, blank + status after
    if len(body) > room:
        body = body[: max(0, room - 1)] + ([f"{DIM}…{RESET}"] if room else [])
    lines = head + body + [""]
    rows_of: Dict[int, int] = {}
    for i, label in enumerate(labels):
        rows_of[len(lines) + 1] = i
        lines.append(f"  {KEYS[i]}) {label}")
    return [clip(line, max(1, cols - 1)) for line in lines], rows_of


def status_line(req: dict, selected: "str | None", note: str, cols: int) -> str:
    """Countdown (or note), then the selection, then the hint, as far as they fit; never wider
    than the pane."""
    width = max(1, cols - 1)
    parts = [note or countdown(req)]
    if selected:
        parts.append(f"{BOLD}→ {selected}{RESET} {DIM}(Enter){RESET}")
    for hint in (f"{DIM}click · key + Enter · Enter = default (deny) · Esc = cancel{RESET}",
                 f"{DIM}click · key+Enter · Esc{RESET}"):
        if visible_len("   ".join(parts + [hint])) <= width:
            parts.append(hint)
            break
    return clip("   ".join(p for p in parts if p), width)


class Screen:
    def __init__(self, req: dict):
        self.req = req
        self.selected: Optional[str] = None
        self.hover: Optional[int] = None          # screen row under the pointer
        self.rows_of: Dict[int, int] = {}
        self.dirty = True

    def draw(self) -> None:
        cols, rows = shutil.get_terminal_size((80, 24))
        lines, self.rows_of = layout(self.req, cols, rows)
        out = ["\033[H\033[2J"]
        for row, text in enumerate(lines, start=1):
            index = self.rows_of.get(row)
            label = self.req["labels"][index] if index is not None else None
            if label is not None and label == self.req.get("default"):
                text = f"{text}  {DIM}(default){RESET}"
            if label is not None and label == self.selected:
                text = f"{REV}{BOLD}▶{text[1:]}{RESET}"
            elif row == self.hover and label is not None:
                text = f"{REV}{text}{RESET}"
            out.append(f"\033[{row};1H{clip(text, max(1, cols - 1))}")
        sys.stdout.write("".join(out))
        self.dirty = False
        self.status()

    def status(self, note: str = "") -> None:
        cols, rows = shutil.get_terminal_size((80, 24))
        sys.stdout.write(f"\033[{rows};1H\033[K{status_line(self.req, self.selected, note, cols)}")
        sys.stdout.flush()

    def clicked(self, y: int) -> "str | None":
        index = self.rows_of.get(y)
        return self.req["labels"][index] if index is not None else None


def read_event(timeout: float):
    ready, _, _ = select.select([sys.stdin], [], [], timeout)
    if not ready:
        return None
    data = os.read(sys.stdin.fileno(), 256)
    if not data:
        return ("eof", None)
    return event_from_chunk(data)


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
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    saved = termios.tcgetattr(sys.stdin) if interactive else None
    screen = Screen(req)
    if interactive:
        tty.setcbreak(sys.stdin.fileno())          # one key at a time, no echo
        sys.stdout.write(SCREEN_ON)
        signal.signal(signal.SIGWINCH, lambda *_: setattr(screen, "dirty", True))
    try:
        while True:
            if not (path.exists() and pid_alive(int(req.get("relay_pid", 0)))):
                screen.status(f"{DIM}This request expired (omac timed out and denied it).{RESET}")
                time.sleep(1.5)
                return 0
            if screen.dirty:
                screen.draw()
            else:
                screen.status()
            event = read_event(0.5)
            if event is None:
                continue
            kind, value = event
            if kind == "eof":
                return 1
            if kind == "hover":
                row = value[1] if value[1] in screen.rows_of else None
                if row != screen.hover:
                    screen.hover, screen.dirty = row, True
                continue
            if kind == "click":
                choice = screen.clicked(value[1])
                if choice is None:
                    continue
            else:
                selected, choice = step(req, screen.selected, value)
                if selected != screen.selected:
                    screen.selected, screen.dirty = selected, True
                if choice is None:
                    continue
            if not path.exists() or not pid_alive(int(req.get("relay_pid", 0))):
                continue                            # expired meanwhile: the loop reports it
            write_answer(path, choice)
            screen.status(f"{BOLD}{choice or 'Cancelled (deny)'}{RESET}")
            time.sleep(0.4)
            return 0
    finally:
        if saved is not None:
            sys.stdout.write(SCREEN_OFF)
            sys.stdout.flush()
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, saved)


if __name__ == "__main__":
    sys.exit(main())
