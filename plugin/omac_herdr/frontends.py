"""Front ends: the herdr TUI and Herdr Core + the Herdr app (SPEC §12.2).

The relay's generic flow (parse, request file, reaper, wait, fail closed) lives in
relay.py. Everything that talks to a particular herdr lives here, behind one
interface:

  check()                 raise if this front end can't show decisions at all
  flag(request) -> Flag   mark the agent as waiting on omac (block/tick/release)
  notify(title, body)     best-effort attention
  ask_lock()              path of the lock that serializes opening the UI
  hold_lock_while_waiting whether the lock is held for the whole wait (TUI popups are
                          modal, so yes) or only around opening the UI (the Core ask mod
                          answers the oldest pending request itself)
  ensure_ask(req_file)    make sure the decision UI is showing; True once shown
  reap(request)           undo the flag after omac killed the relay

Detection (`detect`) prefers the innermost multiplexer: the herdr TUI running in
a Herdr Core terminal has both environments, and the TUI owns the pane.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, Mapping, Optional

from . import core
from .herdr import Herdr, HerdrError, current_pane

TUI, CORE = "tui", "core"
ASK_MOD = "omac-herdr"   # the Herdr app mod: palette entries + decision dialog


def detect(env: Mapping[str, str]) -> Optional[str]:
    explicit = env.get("OMAC_HERDR_FRONTEND")
    if explicit in (TUI, CORE):
        return explicit
    if explicit == "none":
        return None
    if env.get("HERDR_SOCKET_PATH"):
        return TUI
    if env.get("HC_TERMINAL_ID"):
        return CORE
    return None


def for_env(env: Mapping[str, str]):
    kind = detect(env)
    if kind == TUI:
        return Tui(env)
    if kind == CORE:
        return Core(env)
    return None


def _state_dir(env: Mapping[str, str], default) -> Path:
    """The launcher passes the state dir explicitly (OMAC_HERDR_STATE_DIR): omac may change
    XDG_STATE_HOME for the harness (OpenCode v2), and the relay inherits omac's environment.
    A mismatch made the decision UI look in the wrong folder and deny."""
    value = env.get("OMAC_HERDR_STATE_DIR", "")
    if os.path.isabs(value):
        path = Path(value)
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return path
    return default()


def _lock_key(value: Optional[str]) -> str:
    return "agent-" + re.sub(r"[^A-Za-z0-9_-]", "_", value or "unknown")[:64]


def _log(message: str) -> None:
    print(f"omac-herdr relay: {message}", file=sys.stderr)


# ================================================================ herdr TUI
class Tui:
    kind = TUI

    def __init__(self, env: Mapping[str, str]):
        self.env = env
        self.herdr = Herdr(env.get("HERDR_SOCKET_PATH"))
        self.opened = False
        self.ask_pane: Optional[str] = None

    def state_dir(self) -> Path:
        return _state_dir(self.env, core.state_dir)

    def ask_lock(self) -> "tuple[str, bool]":
        return _lock_key(self.env.get("OMAC_HERDR_TERMINAL") or self.env.get("HERDR_PANE_ID")), True

    def check(self) -> None:
        self.herdr.call("ping")     # unreachable herdr: deny at once instead of waiting out omac

    def flag(self, request: Optional[dict] = None) -> "TuiFlag":
        return TuiFlag(self.herdr, self.env.get("OMAC_HERDR_TERMINAL"), self.env.get("HERDR_PANE_ID"),
                       self.env.get("HERDR_AGENT", "unknown"))

    def request_fields(self, flag: "TuiFlag") -> Dict[str, object]:
        return {"pane": flag.pane, "terminal": flag.terminal, "agent": flag.agent}

    def notify(self, title: str, body: str) -> None:
        _quiet(self.herdr.call, "notification.show", {"title": title[:80], "body": body[:240], "sound": "request"})

    def label(self, flag: "TuiFlag") -> str:
        pane = flag.pane
        if not pane:
            return ""
        try:
            info = self.herdr.call("pane.get", {"pane_id": pane}).get("pane", {})
            ws = self.herdr.call("workspace.get", {"workspace_id": info.get("workspace_id", "")}).get("workspace", {})
            return f"{ws.get('label') or info.get('workspace_id', '?')} · {pane}"
        except HerdrError:
            return pane

    def ensure_ask(self, req_file: Path) -> bool:
        """Open the decision once: as a split below the agent's pane, without taking focus,
        so nothing else in herdr is blocked (the agent shows `blocked`); as the session-modal
        popup only if the agent's pane can't be found. Raises HerdrError('unreachable')."""
        if self.opened:
            return True
        env = {"OMAC_HERDR_REQUEST": str(req_file)}
        pane = TuiFlag(self.herdr, self.env.get("OMAC_HERDR_TERMINAL"), self.env.get("HERDR_PANE_ID"), "").pane
        if pane:
            try:
                result = self.herdr.call("plugin.pane.open", {
                    "plugin_id": core.PLUGIN_ID, "entrypoint": "ask", "placement": "split",
                    "target_pane_id": pane, "direction": "down", "focus": False, "env": env})
                self.ask_pane = ((result.get("plugin_pane") or {}).get("pane") or {}).get("pane_id")
                self.opened = True
                return True
            except HerdrError as exc:
                if exc.code == "unreachable":
                    raise
                _log(f"split failed, using the popup: {exc}")
        try:
            self.herdr.call("plugin.pane.open", {"plugin_id": core.PLUGIN_ID, "entrypoint": "ask",
                                                 "placement": "popup", "env": env})
            self.opened = True
        except HerdrError as exc:
            if exc.code == "unreachable":
                raise
            if exc.code != "ui_busy":
                _log(f"popup failed: {exc}")
        return self.opened

    def close_ask(self) -> None:
        """ask.py exits (closing its pane) when answered or expired; this is a safety net."""
        if self.ask_pane:
            try:
                self.herdr.call("plugin.pane.close", {"pane_id": self.ask_pane})
            except HerdrError:
                pass               # already gone: the normal case
            self.ask_pane = None

    def remember_ask(self, req_file: Path) -> None:
        pass

    @staticmethod
    def reap(request: dict) -> None:
        TuiFlag(Herdr(), request.get("terminal"), request.get("pane"), request.get("agent") or "unknown").release()


class TuiFlag:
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

    def tick(self) -> None:
        pass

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
        _log(str(exc))
        return None


# ================================================================ Herdr Core + app
def osc7501(status: Optional[dict]) -> str:
    """Encode a root OSC 7501 record (herdr-core status.rs). None clears the root."""
    if not status:
        return "\x1b]7501;state=clear\x1b\\"
    fields = [f"state={status.get('state') or 'idle'}"]
    for key in ("kind", "app"):
        value = str(status.get(key) or "")
        if value and all(c.isalnum() or c in "-_." for c in value):
            fields.append(f"{key}={value}")
    if status.get("progress") is not None:
        fields.append(f"progress={int(status['progress'])}")
    for key in ("title", "msg"):
        if status.get(key):
            fields.append(f"{key}={base64.b64encode(str(status[key]).encode()).decode()}")
    return "\x1b]7501;" + ":".join(fields) + "\x1b\\"


class Core:
    kind = CORE
    RETRY_SECONDS = 1.5

    def __init__(self, env: Mapping[str, str]):
        self.env = env
        self.terminal = env.get("HC_TERMINAL_ID")
        self.hc = shutil.which("hc", path=env.get("PATH"))
        self.app = shutil.which("herdr-app", path=env.get("PATH"))
        self.last_open = 0.0
        self.ask_pane: Optional[str] = None      # our decision pane in the agent's tab

    def state_dir(self) -> Path:
        return _state_dir(self.env, core.core_state_dir)

    def ask_lock(self) -> "tuple[str, bool]":
        if self.remote:
            return _lock_key(self.terminal), True      # one decision terminal per agent at a time
        self._agent_pane = self.agent_pane()
        if self._agent_pane:
            return _lock_key(self.terminal), True      # one decision pane per agent at a time
        return "popup", False                          # app-wide dialog: lock only around opening

    def check(self) -> None:
        if not self.terminal or not self.hc:
            raise RuntimeError("not inside a Herdr Core terminal (no HC_TERMINAL_ID or hc)")
        if not self.app and not self.tab_labels():
            # A remote machine (WSL, SSH server): the decision opens as a terminal in the
            # agent's tab, which needs the tab labels the Herdr app puts on its terminals.
            raise RuntimeError("no herdr-app here and the agent's terminal has no tab labels: "
                               "cannot show the decision")

    @property
    def remote(self) -> bool:
        """No Herdr app on this machine: the agent runs on a machine the app reaches through
        Herdr Core (`hc machine add`, e.g. WSL or an SSH server)."""
        return not self.app

    def tab_labels(self) -> Dict[str, str]:
        if not hasattr(self, "_labels"):
            out = run([self.hc, "get", self.terminal, "--json"], timeout=5)
            try:
                labels = json.loads(out).get("labels") or {}
            except ValueError:
                labels = {}
            self._labels = {k: v for k, v in labels.items()
                            if k in ("herdr.space", "herdr.tab") and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(v))}
            if len(self._labels) != 2:
                self._labels = {}
        return self._labels

    def flag(self, request: Optional[dict] = None) -> "CoreFlag":
        # The orchestrator's background spawn has no terminal of its own; the request that
        # started it recorded the agent's (OMAC_HERDR_TTY, set on the host).
        tty = tty_path()
        given = self.env.get("OMAC_HERDR_TTY", "")
        if not tty and re.fullmatch(r"/dev/(pts/[0-9]{1,6}|ttys[0-9]{1,6})", given):
            tty = given
        return CoreFlag(self.hc, self.terminal, tty)

    def request_fields(self, flag: "CoreFlag") -> Dict[str, object]:
        return {"terminal": self.terminal, "tty": flag.tty, "saved": flag.saved, "ours": flag.ours}

    def remember_ask(self, req_file: Path) -> None:
        """Record our decision pane in the request, so the reaper can close it."""
        if self.ask_pane:
            try:
                data = json.loads(req_file.read_text())
                data["ask_pane"] = self.ask_pane
                tmp = req_file.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(data))
                os.replace(tmp, req_file)
            except (OSError, ValueError):
                pass

    def notify(self, title: str, body: str) -> None:
        pass  # the blocked status drives the app's own attention; the ask mod plays the sound

    def label(self, flag: "CoreFlag") -> str:
        return self.terminal or ""

    def overlay_open(self) -> bool:
        out = run([self.app, "status"], timeout=5)
        try:
            return ASK_MOD in (json.loads(out or "{}").get("overlays") or [])
        except ValueError:
            return False

    def app_json(self, *args: str) -> dict:
        try:
            return json.loads(run([self.app, *args], timeout=5) or "{}")
        except ValueError:
            return {}

    def agent_pane(self) -> Optional[str]:
        """The pane showing this agent's terminal, from `herdr-app ls` (None for a
        background sub-agent without a pane)."""
        found: list = []

        def walk(node):
            if isinstance(node, dict):
                if node.get("terminal") == self.terminal and node.get("pane"):
                    found.append(node["pane"])
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)
        walk(self.app_json("ls"))
        return found[0] if found else None

    def split_ask(self, req_file: Path) -> bool:
        """Show the decision as a pane in the agent's own tab: nothing else is blocked, and
        the agent's blocked status (!) points the user there. pane.split takes focus, so
        put the user's focus back where it was."""
        pane = getattr(self, "_agent_pane", None) or self.agent_pane()
        if not pane:
            return False
        focused = self.app_json("status").get("focused_pane")
        spec = {"direction": "down", "pane": pane, "mod": ASK_MOD, "props": {"request": req_file.stem}}
        self.ask_pane = self.app_json("do", "pane.split", json.dumps(spec)).get("pane")
        if self.ask_pane and focused and focused != self.ask_pane:
            run([self.app, "do", "pane.focus", "--pane", focused], timeout=5)
        return bool(self.ask_pane)

    def open_ask_terminal(self, req_file: Path) -> bool:
        """Remote machine: run the terminal decision UI (ask.py, the same one as in the herdr
        TUI) as a Herdr Core terminal in the agent's tab. The tab labels make the app show it
        there as a pane; it doesn't take focus (verified). It reads the request locally."""
        argv = [self.hc, "run", "--bg", "--json", "--no-parent", "--cwd", str(core.plugin_root())]
        for key, value in self.tab_labels().items():
            argv += ["--label", f"{key}={value}"]
        argv += ["--", sys.executable, str(core.plugin_root() / "plugin" / "ask.py"),
                 "--request", str(req_file), "--state-dir", str(self.state_dir())]
        try:
            self.ask_pane = "hc:" + json.loads(run(argv, timeout=10)).get("address", "")
        except ValueError:
            return False
        return self.ask_pane != "hc:"

    def close_ask(self) -> None:
        if self.ask_pane and self.ask_pane.startswith("hc:"):
            close_hc_terminal(self.hc, self.ask_pane[3:])
        elif self.ask_pane:
            run([self.app, "do", "pane.close", "--pane", self.ask_pane], timeout=5)
        self.ask_pane = None

    def ensure_ask(self, req_file: Path) -> bool:
        """Prefer a decision pane in the agent's tab; fall back to the app-wide dialog
        for agents without a pane. mod.open toggles, so check before opening (callers
        hold the lock so two relays can't toggle it shut)."""
        if self.ask_pane:
            return True
        if self.remote:
            if time.time() - self.last_open >= self.RETRY_SECONDS:
                self.last_open = time.time()
                return self.open_ask_terminal(req_file)
            return False
        if time.time() - self.last_open >= self.RETRY_SECONDS and self.split_ask(req_file):
            return True
        if self.overlay_open():
            return True
        if time.time() - self.last_open < self.RETRY_SECONDS:
            return False
        self.last_open = time.time()
        run([self.app, "do", "mod.open", "--name", ASK_MOD], timeout=5)
        return self.overlay_open()

    @staticmethod
    def reap(request: dict) -> None:
        app = shutil.which("herdr-app")
        hc = shutil.which("hc")
        pane = request.get("ask_pane")
        if hc and isinstance(pane, str) and pane.startswith("hc:") and re.fullmatch(r"t[0-9a-z]{1,12}", pane[3:]):
            close_hc_terminal(hc, pane[3:])
        elif app and isinstance(pane, str) and pane.isalnum():
            run([app, "do", "pane.close", "--pane", pane], timeout=5)
        if hc and request.get("terminal"):
            CoreFlag(hc, request["terminal"], request.get("tty"), saved=request.get("saved"),
                     ours=request.get("ours")).release()


def close_hc_terminal(hc: str, address: str) -> None:
    """End our decision terminal (it normally exits by itself) and remove it."""
    run([hc, "kill", address], timeout=5)
    run([hc, "rm", address], timeout=5)


def controlling_pts(stat: Optional[str] = None) -> Optional[str]:
    """Linux: the controlling terminal's real name from /proc/self/stat (ttyname() of /dev/tty
    is just "/dev/tty", which means nothing to another process)."""
    try:
        stat = stat if stat is not None else Path("/proc/self/stat").read_text()
        tty_nr = int(stat.rsplit(")", 1)[1].split()[4])
    except (OSError, ValueError, IndexError):
        return None
    major, minor = (tty_nr >> 8) & 0xfff, (tty_nr & 0xff) | ((tty_nr >> 12) & 0xfff00)
    if 136 <= major <= 143:
        return f"/dev/pts/{(major - 136) * 256 + minor}"
    return None


def tty_path() -> Optional[str]:
    """The controlling terminal shared with the agent (omac captures our stdout)."""
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
        try:
            return os.ttyname(fd)
        finally:
            os.close(fd)
    except OSError:
        return None


def run(argv, timeout: float = 5) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


class CoreFlag:
    """Show `blocked` in the Herdr app by overriding the agent's root OSC 7501 record
    (the app ignores child records, verified), re-asserting it while the decision is
    pending (the agent may report in between), and restoring the agent's previous
    status afterwards if the record is still ours."""

    REASSERT_SECONDS = 2.0

    def __init__(self, hc: str, terminal: str, tty: Optional[str], saved: Optional[dict] = None,
                 ours: Optional[str] = None):
        self.hc, self.terminal, self.tty = hc, terminal, tty
        self.saved, self.ours = saved, ours
        self.last = 0.0

    def status(self) -> Optional[dict]:
        out = run([self.hc, "get", self.terminal, "--json"], timeout=5)
        try:
            return json.loads(out).get("status") if out else None
        except ValueError:
            return None

    def write(self, status: Optional[dict]) -> None:
        if not self.tty:
            return
        try:
            with open(self.tty, "w") as tty:
                tty.write(osc7501(status))
        except OSError as exc:
            _log(f"cannot write status to {self.tty}: {exc}")

    def blocked_record(self) -> dict:
        app = (self.saved or {}).get("app") or "omac"
        return {"state": "blocked", "kind": "permission", "app": app, "msg": self.ours}

    def block(self, message: str) -> None:
        self.ours = (message if message.startswith("omac") else f"omac: {message}")[:200]
        current = self.status()
        # Never save one of our own records as "the agent's status" (e.g. a leftover).
        self.saved = None if str((current or {}).get("msg", "")).startswith("omac") else current
        self.write(self.blocked_record())
        self.last = time.time()

    def tick(self) -> None:
        if time.time() - self.last < self.REASSERT_SECONDS:
            return
        self.last = time.time()
        current = self.status() or {}
        if current.get("state") != "blocked" or current.get("msg") != self.ours:
            self.write(self.blocked_record())

    def release(self) -> None:
        if not self.ours:
            return
        current = self.status() or {}
        if current.get("msg") == self.ours:        # still ours: put the agent's status back
            self.write(self.saved)
