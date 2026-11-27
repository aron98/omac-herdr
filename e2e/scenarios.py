"""End-to-end scenarios: a local herdr client attached over SSH to the e2e container.

  e2e/run.sh && python3 e2e/scenarios.py [scenario ...]

Each scenario drives the real plugin (installed at /opt/omac-herdr in the
container) through `omac start claude-code` with a fake `claude` that makes one
network request, and answers omac's decision through the herdr popup that
appears on this local client.
"""
from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import shlex
import signal
import struct
import subprocess
import sys
import termios
import time

E2E = os.path.dirname(os.path.abspath(__file__))
SSH = os.path.join(E2E, "ssh.sh")
TARGET = f"ssh://dev@127.0.0.1:{os.environ.get('E2E_PORT', '2222')}"
LAUNCH = "python3 /opt/omac-herdr/plugin/launch.py start claude-code"
PROMPT_MARKER = "Enter alone = default"
ANSI = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][0-9A-B]|\x1b\][^\x07]*\x07|\x1b[=>]")


class ScenarioTimeout(Exception):
    pass


def remote(cmd: str, check: bool = False, timeout: float = 30) -> str:
    try:
        out = subprocess.run([SSH, cmd], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"    (remote command timed out after {timeout}s: {cmd[:80]})")
        return ""
    if check and out.returncode:
        raise RuntimeError(f"remote failed: {cmd}\n{out.stderr}")
    return out.stdout


def api(method: str, params: dict | None = None) -> dict:
    code = ("import json,sys; from omac_herdr.herdr import Herdr, HerdrError\n"
            "try: print(json.dumps(Herdr('/home/dev/.config/herdr/herdr.sock').call(sys.argv[1], json.loads(sys.argv[2]))))\n"
            "except HerdrError as e: print(json.dumps({'error': e.code}))")
    out = remote(f"PYTHONPATH=/opt/omac-herdr/plugin python3 -c {shlex.quote(code)} {method} "
                 f"{shlex.quote(json.dumps(params or {}))}")
    return json.loads(out or "{}")


def pane_states() -> dict:
    return {p["pane_id"]: p.get("agent_status") for p in api("pane.list").get("panes", [])}


def agents() -> dict:
    return {a["pane_id"]: a.get("agent") for a in api("agent.list").get("agents", [])}


def pane_text(pane: str) -> str:
    return remote(f"herdr pane read {pane}")


def wait_for(predicate, timeout: float, step: float = 0.5):
    end = time.time() + timeout
    while time.time() < end:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return None


class Client:
    """herdr --remote in a pty, like a user's local terminal."""

    def __init__(self):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.execvp("herdr", ["herdr", "--remote", TARGET])
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 45, 160, 0, 0))
        self.buf = b""

    def pump(self, seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end:
            ready, _, _ = select.select([self.fd], [], [], 0.2)
            if ready:
                try:
                    self.buf += os.read(self.fd, 65536)
                except OSError:
                    return

    def screen(self) -> str:
        return ANSI.sub(b" ", self.buf).decode(errors="replace")

    def wait_text(self, text: str, timeout: float) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            self.pump(0.5)
            if text in self.screen():
                return True
        return False

    def type(self, text: str) -> None:
        self.buf = b""
        os.write(self.fd, text.encode())
        self.pump(1)

    def close(self) -> None:
        try:
            os.kill(self.pid, 9)
            for _ in range(20):                      # never block on a stuck child
                if os.waitpid(self.pid, os.WNOHANG)[0]:
                    break
                time.sleep(0.1)
        except OSError:
            pass


# ------------------------------------------------------------------ helpers
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{('  — ' + detail) if detail and not ok else ''}")
    return bool(ok)


def new_pane(url: str) -> str:
    """New tab in its own workdir whose fake claude requests `url` (read from ./.fake-url)."""
    workdir = "/home/dev/work/" + re.sub(r"[^a-z0-9]+", "-", url.split("//")[-1])
    remote(f"mkdir -p {workdir} && echo {shlex.quote(url)} > {workdir}/.fake-url", check=True)
    before = set(pane_states())
    api("tab.create", {"cwd": workdir, "focus": False})   # focus would steal popup input
    pane = wait_for(lambda: next(iter(set(pane_states()) - before), None), 10)
    remote(f"herdr pane run {pane} {shlex.quote('clear; ' + LAUNCH)}")
    return pane


def popup_open() -> bool:
    return "ask" in remote("pgrep -f 'plugin/ask[.]py' >/dev/null && echo ask || true")


# ------------------------------------------------------------------ scenarios
def s_action_allow(client: Client):
    """Plugin action opens a tab, omac starts claude-code, decision answered in the popup."""
    before = set(pane_states())
    print("    invoke:", api("plugin.action.invoke", {"plugin_id": "omac-herdr", "action_id": "start-claude"}))
    pane = wait_for(lambda: next(iter(set(pane_states()) - before), None), 15)
    check("action opened a new pane", pane, str(pane_states()))
    if not pane:
        return
    shown = client.wait_text(PROMPT_MARKER, 40)
    check("popup shown on remote client", shown, pane_text(pane)[-400:])
    check("pane blocked while waiting", pane_states().get(pane) == "blocked", str(pane_states()))
    check("agent detected as claude", agents().get(pane) == "claude", str(agents()))
    client.type("1\r")
    ok = wait_for(lambda: "RESULT HTTP 200" in pane_text(pane), 15)
    check("allow once -> request succeeded", ok, pane_text(pane)[-300:])
    check("pane released after answer", wait_for(lambda: pane_states().get(pane) != "blocked", 10),
          str(pane_states()))


def s_deny(client: Client):
    pane = new_pane("https://example.net")
    check("popup shown", client.wait_text(PROMPT_MARKER, 40), pane_text(pane)[-300:])
    client.type("\r")                                   # Enter = default = Deny once
    check("default (deny) -> request refused",
          wait_for(lambda: "RESULT HTTP 000" in pane_text(pane), 15), pane_text(pane)[-300:])


def s_late_attach(client: Client):
    client.close()
    pane = new_pane("https://example.com")
    blocked = wait_for(lambda: pane_states().get(pane) == "blocked", 30)
    check("blocked while no client attached", blocked, str(pane_states()))
    time.sleep(5)
    late = Client()
    try:
        check("popup appears after attach", late.wait_text(PROMPT_MARKER, 30))
        late.type("1\r")
        check("answer after late attach works",
              wait_for(lambda: "RESULT HTTP 200" in pane_text(pane), 15), pane_text(pane)[-300:])
    finally:
        late.close()


def s_timeout(client: Client):
    pane = new_pane("https://example.edu")
    check("popup shown", client.wait_text(PROMPT_MARKER, 40))
    print("    (waiting out omac's 60 s timeout)")
    refused = wait_for(lambda: "RESULT HTTP" in pane_text(pane), 90, 2)
    check("omac denied on timeout", refused and "RESULT HTTP 000" in pane_text(pane), pane_text(pane)[-300:])
    check("stale popup closed itself", wait_for(lambda: not popup_open(), 10), remote("pgrep -fa ask.py"))
    check("pane released after timeout", wait_for(lambda: pane_states().get(pane) != "blocked", 15),
          str(pane_states()))
    check("no pending requests left",
          wait_for(lambda: not remote("ls ~/.local/state/herdr/plugins/omac-herdr/requests/ 2>/dev/null").strip(), 15),
          remote("ls ~/.local/state/herdr/plugins/omac-herdr/requests/"))


def s_queue(client: Client):
    a = new_pane("https://example.org")
    b = new_pane("https://www.example.org")
    both = wait_for(lambda: pane_states().get(a) == "blocked" and pane_states().get(b) == "blocked", 30)
    check("both panes blocked", both, str(pane_states()))
    for i in (1, 2):
        shown = client.wait_text(PROMPT_MARKER, 30)
        check(f"popup {i} shown", shown)
        client.type("1\r")
    done = wait_for(lambda: "RESULT HTTP 200" in pane_text(a) and "RESULT HTTP 200" in pane_text(b), 20)
    check("both requests answered in sequence", done, pane_text(a)[-120:] + " | " + pane_text(b)[-120:])


def s_action_while_popup(client: Client):
    """Our start action must not steal keyboard input from an open decision popup."""
    pane = new_pane("https://example.org")
    check("popup shown", client.wait_text(PROMPT_MARKER, 40), pane_text(pane)[-300:])
    before = set(pane_states())
    api("plugin.action.invoke", {"plugin_id": "omac-herdr", "action_id": "start-claude"})
    new = wait_for(lambda: next(iter(set(pane_states()) - before), None), 15)
    check("action opened a pane while popup open", new)
    client.pump(2)
    client.type("1\r")
    check("answer still reached the popup", wait_for(lambda: "RESULT HTTP 200" in pane_text(pane), 15),
          pane_text(pane)[-200:])
    if new:  # the new agent's own decision comes next in the queue
        check("queued popup for the new agent", client.wait_text(PROMPT_MARKER, 30))
        client.type("6\r")


SCENARIO_LIMIT = {"timeout": 180, "queue": 150, "late_attach": 150}
SCENARIOS = {"action_while_popup": s_action_while_popup, "action_allow": s_action_allow, "deny": s_deny, "late_attach": s_late_attach,
             "queue": s_queue, "timeout": s_timeout}


def main(names: list[str]) -> int:
    names = names or list(SCENARIOS)
    remote("herdr server stop >/dev/null 2>&1; pkill -f 'omac start'; pkill -f fixtures; rm -rf ~/.local/state/herdr/plugins/omac-herdr/requests ~/work/example* ~/.config/herdr/session.json")
    client = Client()
    try:
        check("client attached (server started by herdr --remote)",
              wait_for(lambda: "running" in remote("herdr status"), 20))
        remote("herdr plugin link /opt/omac-herdr >/dev/null", check=True)
        api("workspace.create", {"cwd": "/home/dev/work/repo", "label": "repo", "focus": True})
        client.pump(3)
        for name in names:
            print(f"\n[{name}] {SCENARIOS[name].__doc__ or ''}".rstrip())
            if name != "late_attach" and client is None:
                client = Client()
                client.pump(5)
            signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(ScenarioTimeout()))
            signal.alarm(SCENARIO_LIMIT.get(name, 120))
            try:
                SCENARIOS[name](client)
            except ScenarioTimeout:
                check(f"{name} finished within {SCENARIO_LIMIT.get(name, 120)}s", False,
                      remote("pgrep -fa 'ask.py|zenity|omac start' | cut -c1-100; "
                             "ls ~/.local/state/herdr/plugins/omac-herdr/requests/"))
            finally:
                signal.alarm(0)
            if name == "late_attach":
                client = Client()
                client.pump(5)
    finally:
        client.close()
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
