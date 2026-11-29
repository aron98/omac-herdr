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
from . import frontends
from .frontends import TuiFlag
from .herdr import Herdr, HerdrError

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


_AS_STRING = re.compile(r'"((?:[^"\\\n]|\\.)*)"')


def _as_unquote(body: str) -> Optional[str]:
    """Undo omac's appleScriptString escaping (\\, \", \n); reject anything else."""
    out, i = [], 0
    while i < len(body):
        c = body[i]
        if c == "\\":
            if i + 1 >= len(body) or body[i + 1] not in '\\"n':
                return None
            out.append("\n" if body[i + 1] == "n" else body[i + 1])
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def parse_osascript(argv: List[str]) -> Optional[Dialog]:
    """Strictly parse omac's `choose from list` script (internal/netprompt). The shape is:
      choose from list {S, S, …} with title S with prompt S default items {S}
        OK button name "Select" cancel button name "Cancel"
    Anything else returns None, and the caller falls back to the native dialog."""
    if len(argv) != 2 or argv[0] != "-e":
        return None
    script, tokens, pos = argv[1], [], 0
    for m in _AS_STRING.finditer(script):
        tokens.append(("text", script[pos:m.start()]))
        value = _as_unquote(m.group(1))
        if value is None:
            return None
        tokens.append(("str", value))
        pos = m.end()
    tokens.append(("text", script[pos:]))
    texts = [t for kind, t in tokens if kind == "text"]
    strings = [t for kind, t in tokens if kind == "str"]
    n = len(strings) - 5                         # labels, then title, prompt, default, "Select", "Cancel"
    if n < 1:
        return None
    expected = ["choose from list {"] + [", "] * (n - 1) + [
        "} with title ", " with prompt ", " default items {", "} OK button name ", " cancel button name ", ""]
    if texts != expected or strings[-2:] != ["Select", "Cancel"]:
        return None
    labels, title, prompt, default = strings[:n], strings[n], strings[n + 1], strings[n + 2]
    if len(set(labels)) != len(labels) or default not in labels:
        return None
    return Dialog(title=title, text=prompt, labels=labels, default=default, kind="list")


def find_real(name: str, own_dir: Path) -> Optional[str]:
    """Find the real program on PATH, skipping our relay dir (and itself)."""
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or core.is_within(Path(entry), own_dir):
            continue
        candidate = Path(entry) / name
        if os.access(candidate, os.X_OK) and candidate.is_file():
            return str(candidate)
    return None


# ---------------------------------------------------------------- front-end compatibility
# PaneFlag kept for callers/tests that use it directly; the implementation moved to frontends.
PaneFlag = TuiFlag


# ---------------------------------------------------------------- relay mode
def write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def answer_path(request_file: Path) -> Path:
    return request_file.with_name(request_file.name + ".answer")


def omac_network_timeout(home: Optional[Path] = None) -> int:
    """omac's network prompt timeout from the default sandbox profile (60 s if unset)."""
    path = (home or Path.home()) / ".config" / "omac" / "sandbox-profiles" / "default.json"
    try:
        value = json.loads(path.read_text())["network"]["network_prompt"]["prompt_timeout_secs"]
        return int(value) if int(value) > 0 else 60
    except (OSError, ValueError, KeyError, TypeError):
        return 60


def dialog_timeout(title: str) -> int:
    """How long omac waits for this dialog before it denies (for the countdown only;
    omac's own timer is what counts). Titles from omac internal/netprompt, approver,
    protected_watch."""
    if title.startswith("omac: protected file"):
        return 300
    if title == "omac: network access":
        return omac_network_timeout()
    return 60


def relay_decision(dialog: Dialog, env=os.environ, poll: float = 0.5,
                   deadline: Optional[float] = None) -> Optional[str]:
    """Show `dialog` in the front end's decision UI and wait for the answer. Returns a label
    from dialog.labels, or None (= Cancel/deny). Blocks until answered; omac's own timeout
    kills us, and the reaper then cleans up. With `deadline` (seconds; for our own questions,
    which no omac timer ends) we give up after that long and return None (deny)."""
    fe = frontends.for_env(env)
    if fe is None:
        return None
    fe.check()
    flag = fe.flag()
    state = fe.state_dir()
    requests = state / "requests"
    requests.mkdir(mode=0o700, exist_ok=True)
    req = {"id": uuid.uuid4().hex, "frontend": fe.kind, "title": dialog.title, "text": dialog.text,
           "labels": dialog.labels, "default": dialog.default, "harness": env.get("OMAC_HERDR_HARNESS"),
           "workdir": env.get("PWD"), "relay_pid": os.getpid(), "created": time.time()}
    req["deadline"] = req["created"] + (deadline if deadline is not None else dialog_timeout(dialog.title))
    flag.block(dialog.title)                       # before writing: Core saves the agent's status here
    req.update(fe.request_fields(flag))
    req_file = requests / f"{req['id']}.json"
    write_json_atomic(req_file, req)
    start_reaper(req_file)
    fe.notify(dialog.title, f"{fe.label(flag) or 'omac'}: decision waiting")
    # One decision UI per agent: relays of the same agent queue on that agent's lock and
    # show their requests one after the other. The app-wide dialog (Core, agents without a
    # pane) uses one shared lock held only around check-and-open (mod.open toggles).
    lock_name, hold = fe.ask_lock()
    try:
        with open(state / f"{lock_name}.lock", "w") as lock:
            if hold:
                _acquire(lock, poll, flag)
            while not answer_path(req_file).exists():
                if deadline is not None and time.time() > req["deadline"]:
                    return None                    # our own timeout: deny (finally cleans up)
                if hold:
                    had = getattr(fe, "ask_pane", None)
                    fe.ensure_ask(req_file)
                    if getattr(fe, "ask_pane", None) and not had:
                        fe.remember_ask(req_file)
                else:
                    _acquire(lock, poll, flag)
                    try:
                        had = getattr(fe, "ask_pane", None)
                        fe.ensure_ask(req_file)
                        if getattr(fe, "ask_pane", None) and not had:
                            fe.remember_ask(req_file)
                    finally:
                        fcntl.flock(lock, fcntl.LOCK_UN)
                flag.tick()
                time.sleep(poll)
            choice = answer_path(req_file).read_text().strip()
    except HerdrError as exc:
        if exc.code != "unreachable":
            raise
        return None                                # herdr went away: deny (finally releases what it can)
    finally:
        flag.release()
        fe.close_ask()
        for path in (req_file, answer_path(req_file)):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
    return choice if choice in dialog.labels else None


def _acquire(lock, poll: float, flag) -> None:
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            flag.tick()
            time.sleep(poll)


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
def _frontend_mode(own_env=os.environ) -> "tuple[Optional[str], str]":
    kind = frontends.detect(own_env)
    return kind, own_env.get("OMAC_HERDR_RELAY") or core.effective_relay_mode("auto", sys.platform, kind)


def zenity_main(argv: List[str], own_dir: Path) -> int:
    dialog = parse_zenity(argv)
    kind, mode = _frontend_mode()
    if dialog is None:
        # Notifications/info from omac: the front end already shows blocked + attention.
        if "--list" in argv:
            return 1                                    # unknown list shape: fail closed
        return 0
    if mode == "observe":
        real = find_real("zenity", own_dir)
        if real is None:
            return 1
        return observe(lambda: subprocess.run([real, *argv]).returncode, dialog.title)
    if kind is None:
        return 1
    return _relay_and_print(dialog)


def osascript_main(argv: List[str], own_dir: Path) -> int:
    real = find_real("osascript", own_dir) or "/usr/bin/osascript"
    title = osascript_choice_title(argv)
    kind, mode = _frontend_mode()
    if title is None or kind is None:
        os.execv(real, [real, *argv])
    if mode == "relay":
        dialog = parse_osascript(argv)
        if dialog is not None:
            return _relay_and_print(dialog)
        # Unknown script shape: never guess, let the native dialog ask (flagged below).
    return observe(lambda: subprocess.run([real, *argv]).returncode, title)


def _relay_and_print(dialog: Dialog) -> int:
    try:
        choice = relay_decision(dialog)
    except Exception as exc:                            # noqa: BLE001 — fail closed on anything
        print(f"omac-herdr relay: {exc}", file=sys.stderr)
        return 1
    if choice is None:
        return 1
    print(choice)
    return 0


def observe(run_real, title: str) -> int:
    """Observe mode: flag + notify, let the real dialog answer (stdout passes through)."""
    try:
        fe = frontends.for_env(os.environ)
        if fe is None:
            return run_real()
        fe.check()
    except (HerdrError, RuntimeError):
        return run_real()
    flag = fe.flag()
    flag.block(title)
    requests = fe.state_dir() / "requests"
    requests.mkdir(mode=0o700, exist_ok=True)
    marker = requests / f"observe-{uuid.uuid4().hex}.json"
    write_json_atomic(marker, {"frontend": fe.kind, "relay_pid": os.getpid(), **fe.request_fields(flag)})
    start_reaper(marker)                # omac SIGKILLs the dialog on timeout: reaper releases the pane
    fe.notify(title, f"{fe.label(flag) or 'omac'}: decision waiting")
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
