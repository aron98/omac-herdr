"""Relay omac's decision dialogs into herdr (SPEC §4.2).

omac's supervisor runs `zenity` / `osascript` by bare name; our stand-ins in
relay/ call into this module. Fail closed (S6): every unexpected path ends in
"no answer", which omac treats as Cancel = deny.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional

from . import core
from .herdr import Herdr, HerdrError, current_pane

_VALUED_ZENITY_FLAGS = {"--title", "--text", "--column", "--width", "--height", "--timeout",
                        "--ok-label", "--cancel-label", "--separator", "--window-icon", "--icon-name"}


@dataclass
class Dialog:
    title: str
    text: str
    labels: List[str]
    default: str = ""
    kind: str = "list"            # "list" (network / protected files) or "radiolist" (skill approvals)


@dataclass
class Request:
    id: str
    title: str
    text: str
    labels: List[str]
    default: str
    pane: Optional[str]
    terminal: Optional[str]
    harness: Optional[str]
    agent: str
    workdir: Optional[str]
    relay_pid: int
    created: float = field(default_factory=time.time)


# ---------------------------------------------------------------- parsing
def parse_zenity(argv: List[str]) -> Optional[Dialog]:
    """Parse the two zenity shapes omac uses (verified, see notes/findings.md):
      --list --no-markup --title T --text X --column Choice ... <label>...
      --list --radiolist --title T --text X --column "" --column Decision ... (TRUE|FALSE label)...
    Returns None for anything else (notifications, unknown shapes)."""
    if "--list" not in argv:
        return None
    opts, positional, i = {}, [], 0
    while i < len(argv):
        arg = argv[i]
        if arg in _VALUED_ZENITY_FLAGS:
            if i + 1 >= len(argv):
                return None
            opts.setdefault(arg, argv[i + 1])
            i += 2
        elif arg.startswith("--"):
            if "=" in arg:
                key, _, value = arg.partition("=")
                opts.setdefault(key, value)
            i += 1
        else:
            positional.append(arg)
            i += 1
    if "--radiolist" in argv or "--checklist" in argv:
        if "--checklist" in argv or len(positional) % 2:
            return None
        pairs = list(zip(positional[0::2], positional[1::2]))
        if any(flag not in ("TRUE", "FALSE") for flag, _ in pairs):
            return None
        labels = [label for _, label in pairs]
        default = next((label for flag, label in pairs if flag == "TRUE"), "")
        kind = "radiolist"
    else:
        labels = positional
        default = next((l for l in labels if l.startswith("Deny once")), "")
        kind = "list"
    if not labels or len(set(labels)) != len(labels):
        return None
    return Dialog(title=_unescape_markup(opts.get("--title", "omac")),
                  text=_unescape_markup(opts.get("--text", "")),
                  labels=labels, default=default, kind=kind)


def _unescape_markup(text: str) -> str:
    # omac escapes Pango markup for the radiolist text (escapeMarkup); undo it for display.
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


_CHOOSE_TITLE = re.compile(r'with title "((?:[^"\\]|\\.)*)"')


def osascript_choice_title(argv: List[str]) -> Optional[str]:
    """Return the dialog title if argv is omac's `choose from list` call, else None.
    Observe mode never parses the choices: the real osascript answers."""
    if len(argv) == 2 and argv[0] == "-e" and argv[1].lstrip().startswith("choose from list"):
        match = _CHOOSE_TITLE.search(argv[1])
        return match.group(1) if match else "omac decision"
    return None


def find_real(name: str, own_dir: Path) -> Optional[str]:
    """Find the real program on PATH, skipping our relay dir (and itself)."""
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or core.is_within(Path(entry), own_dir):
            continue
        candidate = Path(entry) / name
        if os.access(candidate, os.X_OK) and candidate.is_file():
            return str(candidate)
    return None


# ---------------------------------------------------------------- herdr side
class PaneFlag:
    """Mark the agent's pane `blocked` while omac waits, release afterwards.
    The pane id is resolved from the terminal id on every call (panes can move)."""

    def __init__(self, herdr: Herdr, terminal: Optional[str], fallback_pane: Optional[str], agent: str):
        self.herdr, self.terminal, self.fallback, self.agent = herdr, terminal, fallback_pane, agent

    @property
    def pane(self) -> Optional[str]:
        try:
            return current_pane(self.herdr, self.terminal, self.fallback)
        except HerdrError:
            return None

    def block(self, message: str) -> None:
        pane = self.pane
        if pane:
            _quiet(self.herdr.call, "pane.report_agent", {"pane_id": pane, "source": core.SOURCE,
                   "agent": self.agent, "state": "blocked", "message": message[:200]})

    def release(self) -> None:
        pane = self.pane
        if pane:
            _quiet(self.herdr.call, "pane.release_agent",
                   {"pane_id": pane, "source": core.SOURCE, "agent": self.agent})
            self.restore_session(pane)

    def restore_session(self, pane: str) -> None:
        """Releasing the pane makes herdr forget its resume command; send the
        sidecar's last report again (validated) so restore keeps working."""
        path = core.session_file(self.terminal) if self.terminal else None
        if path is None or not path.is_file():
            return
        try:
            params = json.loads(path.read_text())
        except (OSError, ValueError):
            return
        if core.valid_session_report(params):
            _quiet(self.herdr.call, "pane.report_agent_session", {**params, "pane_id": pane})


def _quiet(fn, *args):
    try:
        return fn(*args)
    except HerdrError as exc:
        print(f"omac-herdr relay: {exc}", file=sys.stderr)
        return None


def notify(herdr: Herdr, title: str, body: str) -> None:
    _quiet(herdr.call, "notification.show",
           {"title": title[:80], "body": body[:240], "sound": "request"})


def pane_label(herdr: Herdr, pane: Optional[str]) -> str:
    if not pane:
        return ""
    try:
        info = herdr.call("pane.get", {"pane_id": pane}).get("pane", {})
        ws = herdr.call("workspace.get", {"workspace_id": info.get("workspace_id", "")}).get("workspace", {})
        return f"{ws.get('label') or info.get('workspace_id', '?')} · {pane}"
    except HerdrError:
        return pane


# ---------------------------------------------------------------- relay mode
def write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def answer_path(request_file: Path) -> Path:
    return request_file.with_name(request_file.name + ".answer")


def relay_decision(dialog: Dialog, env=os.environ, poll: float = 0.5) -> Optional[str]:
    """Show `dialog` as a herdr popup and wait for the answer. Returns a label from
    dialog.labels, or None (= Cancel/deny). Blocks until answered; omac's own timeout
    kills us, and the reaper then cleans up."""
    herdr = Herdr(env.get("HERDR_SOCKET_PATH"))
    herdr.call("ping")                  # unreachable herdr: raise now -> deny at once instead of waiting out omac
    flag = PaneFlag(herdr, env.get("OMAC_HERDR_TERMINAL"), env.get("HERDR_PANE_ID"), env.get("HERDR_AGENT", "unknown"))
    pane = flag.pane
    state = core.state_dir()
    requests = state / "requests"
    requests.mkdir(mode=0o700, exist_ok=True)
    req = Request(id=uuid.uuid4().hex, title=dialog.title, text=dialog.text, labels=dialog.labels,
                  default=dialog.default, pane=pane, terminal=flag.terminal, harness=env.get("OMAC_HERDR_HARNESS"), agent=flag.agent,
                  workdir=env.get("PWD"), relay_pid=os.getpid())
    req_file = requests / f"{req.id}.json"
    write_json_atomic(req_file, asdict(req))
    start_reaper(req_file)
    flag.block(dialog.title)
    notify(herdr, dialog.title, f"{pane_label(herdr, pane) or 'omac'}: decision waiting")
    try:
        # One popup at a time per herdr server: queue on a lock (released by the kernel if we die).
        with open(state / "popup.lock", "w") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(poll)
            opened = False
            while not answer_path(req_file).exists():
                if not opened:
                    try:
                        herdr.call("plugin.pane.open", {"plugin_id": core.PLUGIN_ID, "entrypoint": "ask",
                                                        "placement": "popup",
                                                        "env": {"OMAC_HERDR_REQUEST": str(req_file)}})
                        opened = True
                    except HerdrError as exc:
                        if exc.code == "unreachable":
                            return None         # herdr went away: deny (finally releases what it can)
                        if exc.code != "ui_busy":
                            print(f"omac-herdr relay: popup failed: {exc}", file=sys.stderr)
                time.sleep(poll)
            choice = answer_path(req_file).read_text().strip()
    finally:
        flag.release()
        for path in (req_file, answer_path(req_file)):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
    return choice if choice in dialog.labels else None


def start_reaper(req_file: Path) -> None:
    """omac kills the relay with SIGKILL on timeout, so no finally block runs. A
    detached reaper waits for our death and releases the pane if the request is
    still pending (the popup closes itself when it sees the relay is gone)."""
    subprocess.Popen([sys.executable, "-m", "omac_herdr.reaper", str(os.getpid()), str(req_file)],
                     cwd=str(core.plugin_root() / "plugin"), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                     env={**os.environ, "PYTHONPATH": str(core.plugin_root() / "plugin")})


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---------------------------------------------------------------- entry points
def zenity_main(argv: List[str], own_dir: Path) -> int:
    dialog = parse_zenity(argv)
    mode = os.environ.get("OMAC_HERDR_RELAY", "relay")
    if dialog is None:
        # Notifications/info from omac: herdr already shows blocked + a notification.
        if "--list" in argv:
            return 1                                    # unknown list shape: fail closed
        return 0
    if mode == "observe":
        real = find_real("zenity", own_dir)
        if real is None:
            return 1
        return observe(lambda: subprocess.run([real, *argv]).returncode, dialog.title)
    if not os.environ.get("HERDR_SOCKET_PATH"):
        return 1
    try:
        choice = relay_decision(dialog)
    except Exception as exc:                            # noqa: BLE001 — fail closed on anything
        print(f"omac-herdr relay: {exc}", file=sys.stderr)
        return 1
    if choice is None:
        return 1
    print(choice)
    return 0


def osascript_main(argv: List[str], own_dir: Path) -> int:
    real = find_real("osascript", own_dir) or "/usr/bin/osascript"
    title = osascript_choice_title(argv)
    if title is None or not os.environ.get("HERDR_SOCKET_PATH"):
        os.execv(real, [real, *argv])
    return observe(lambda: subprocess.run([real, *argv]).returncode, title)


def observe(run_real, title: str) -> int:
    """Observe mode: flag + notify, let the real dialog answer (stdout passes through)."""
    try:
        herdr = Herdr()
    except HerdrError:
        return run_real()
    flag = PaneFlag(herdr, os.environ.get("OMAC_HERDR_TERMINAL"), os.environ.get("HERDR_PANE_ID"),
                    os.environ.get("HERDR_AGENT", "unknown"))
    pane = flag.pane
    requests = core.state_dir() / "requests"
    requests.mkdir(mode=0o700, exist_ok=True)
    marker = requests / f"observe-{uuid.uuid4().hex}.json"
    write_json_atomic(marker, {"pane": pane, "terminal": flag.terminal, "agent": flag.agent,
                               "relay_pid": os.getpid()})
    start_reaper(marker)                # omac SIGKILLs the dialog on timeout: reaper releases the pane
    flag.block(title)
    notify(herdr, title, f"{pane_label(herdr, pane) or 'omac'}: decision waiting")
    signal.signal(signal.SIGTERM, lambda *_: (flag.release(), marker.unlink(), os._exit(1)))
    try:
        return run_real()
    finally:
        flag.release()
        try:
            marker.unlink()
        except FileNotFoundError:
            pass


def wait_line(timeout: float) -> Optional[str]:
    """Read one line from stdin, or None after `timeout` seconds."""
    ready, _, _ = select.select([sys.stdin], [], [], timeout)
    return sys.stdin.readline() if ready else None
