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
TARGET = f"ssh://dev@{os.environ.get('E2E_HOST', '127.0.0.1')}:{os.environ.get('E2E_PORT', '2222')}"
# Where things are on the test machine. Defaults: the e2e image (plugin preinstalled at /opt).
# The install-flow test (e2e/install-flow) points these at what the TNG installer and the pack
# installed, and E2E_LOCAL runs everything on this machine (no SSH; macOS / WSL).
ROOT = os.environ.get("E2E_PLUGIN_ROOT", "/opt/omac-herdr")
HOMEDIR = os.environ.get("E2E_HOME", "/home/dev")
FIX = os.environ.get("E2E_FIXTURES", "/opt/fixtures")
INSTALLED = os.environ.get("E2E_INSTALLED") == "1"   # installed by the pack: don't reinstall or relink
LOCAL = os.environ.get("E2E_LOCAL") == "1"
LAUNCH = f"python3 {ROOT}/plugin/launch.py start claude-code"
PROMPT_MARKER = "Press a key to select"
ANSI = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][0-9A-B]|\x1b\][^\x07]*\x07|\x1b[=>]")


class ScenarioTimeout(Exception):
    pass


def remote(cmd: str, check: bool = False, timeout: float = 30) -> str:  # noqa: C901
    try:
        # A login shell, like the user's terminal: installers put ~/.local/bin on PATH there.
        argv = ["bash", "-lc", cmd] if LOCAL else [SSH, "bash -lc " + shlex.quote(cmd)]
        out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                             cwd=os.path.expanduser("~") if LOCAL else None)
    except subprocess.TimeoutExpired:
        print(f"    (remote command timed out after {timeout}s: {cmd[:80]})")
        return ""
    if check and out.returncode:
        raise RuntimeError(f"remote failed: {cmd}\n{out.stderr}")
    return out.stdout


def api(method: str, params: dict | None = None) -> dict:
    code = ("import json,os,sys; from omac_herdr.herdr import Herdr, HerdrError\n"
            "try: print(json.dumps(Herdr(os.path.expanduser('~/.config/herdr/herdr.sock')).call(sys.argv[1], json.loads(sys.argv[2]))))\n"
            "except HerdrError as e: print(json.dumps({'error': e.code}))")
    out = remote(f"PYTHONPATH={ROOT}/plugin python3 -c {shlex.quote(code)} {method} "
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
            # Its own client config: no first-run onboarding screen (it would swallow the keys on a
            # fresh HOME, e.g. in CI) and none of the developer's own keybindings.
            if LOCAL:     # attach to this machine's server (its config has onboarding = false)
                os.execvpe("herdr", ["herdr"], dict(os.environ))
            env = dict(os.environ, PATH=os.path.join(E2E, "sshwrap") + os.pathsep + os.environ["PATH"],
                       HERDR_CONFIG_PATH=os.path.join(E2E, "client-config.toml"))
            os.execvpe("herdr", ["herdr", "--remote", TARGET], env)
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


def new_pane(url: str | None, name: str = "") -> str:
    """New tab in its own workdir whose fake claude requests `url` (read from ./.fake-url).
    With url=None the fake makes no request (no decision popup)."""
    workdir = f"{HOMEDIR}/work/" + (name or re.sub(r"[^a-z0-9]+", "-", (url or "quiet").split("//")[-1]))
    remote(f"mkdir -p {workdir}" + (f" && printf '%s\\n' {shlex.quote(url)} > {workdir}/.fake-url" if url else ""),
           check=True)
    # Use the id tab.create returns: diffing pane lists once picked a decision pane that opened
    # at the same moment, and the launch command was typed into it.
    pane = api("tab.create", {"cwd": workdir, "focus": False}).get("root_pane", {}).get("pane_id")
    remote(f"herdr pane run {pane} {shlex.quote('clear; ' + LAUNCH)}")
    return pane


def focus_repo() -> None:
    """Plugin actions open agents in the focused pane's cwd: focus a pane in the repo
    (whose .fake-url triggers a decision). Only call while no popup is open."""
    api("workspace.create", {"cwd": f"{HOMEDIR}/work/repo", "label": "repo", "focus": True})


def popup_open() -> bool:
    return "ask" in remote("pgrep -f 'plugin/ask[.]py' >/dev/null && echo ask || true")


def decision_panes(agent_pane: str | None = None) -> list:
    """Decision panes (plugin panes run in the plugin dir), optionally only in the agent's tab."""
    panes = api("pane.list").get("panes", [])
    tab = next((p.get("tab_id") for p in panes if p["pane_id"] == agent_pane), None)
    return [p for p in panes if p.get("cwd") == ROOT and (tab is None or p.get("tab_id") == tab)]


def decide(client: Client, key: str, agent_pane: str, timeout: float = 40) -> bool:
    """Act like the user: go to the agent's tab, focus its decision pane, press one key."""
    found = wait_for(lambda: decision_panes(agent_pane), timeout)
    if not found:
        return False
    dp = found[0]
    api("tab.focus", {"tab_id": dp["tab_id"]})
    api("plugin.pane.focus", {"pane_id": dp["pane_id"]})
    client.buf = b""
    client.pump(1)
    client.wait_text(PROMPT_MARKER, 10)
    client.pump(1)                                  # let the countdown line draw
    client.seen = client.screen()                   # what the user saw before pressing the key
    if key not in ("\r", "\x1b"):
        client.type(key)                            # select (one key press at a time, like a person)
        client.pump(0.4)
    client.type("\r" if key != "\x1b" else key)   # Enter confirms
    return True


def install_agent_part() -> str:
    """The agent part (command + skill + registration), unless the pack installed it already."""
    if INSTALLED:
        listed = "omac-herdr" in remote("omac list 2>/dev/null")
        return ("command installed (by the pack)\nregistered omac-herdr (by the pack)" if listed
                else "omac-herdr is not registered")
    return remote(f"python3 {ROOT}/plugin/install_core.py --agent 2>&1", timeout=120)


# ------------------------------------------------------------------ scenarios
def s_action_allow(client: Client):
    """Plugin action opens a tab, omac starts claude-code, decision answered in the popup."""
    focus_repo()
    before = set(pane_states())
    print("    invoke:", api("plugin.action.invoke", {"plugin_id": "omac-herdr", "action_id": "start-claude"}))
    pane = wait_for(lambda: next(iter(set(pane_states()) - before), None), 15)
    check("action opened a new pane", pane, str(pane_states()))
    if not pane:
        return
    found = wait_for(lambda: decision_panes(pane), 40)
    check("decision pane opened in the agent's tab", found, pane_text(pane)[-400:])
    check("decision pane did not take focus", found and not found[0].get("focused"), str(found))
    check("pane blocked while waiting", pane_states().get(pane) == "blocked", str(pane_states()))
    check("agent detected as claude", agents().get(pane) == "claude", str(agents()))
    shown_as = json.dumps(api("pane.get", {"pane_id": pane}))
    check("shown as sandboxed (display name)", "Claude Code (omac)" in shown_as, shown_as[:300])
    answered = decide(client, "1", pane)
    check("countdown shown in the decision pane", answered and "denies in" in getattr(client, "seen", ""),
          getattr(client, "seen", "")[-300:])
    ok = wait_for(lambda: "RESULT HTTP 200" in pane_text(pane), 15)
    check("allow once -> request succeeded", ok, pane_text(pane)[-300:])
    check("pane released after answer", wait_for(lambda: pane_states().get(pane) != "blocked", 10),
          str(pane_states()))


def s_deny(client: Client):
    pane = new_pane("https://example.net")
    check("decision pane shown", decide(client, "\r", pane), pane_text(pane)[-300:])   # Enter = Deny once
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
        check("decision pane there after attach", decide(late, "1", pane, 30))
        check("answer after late attach works",
              wait_for(lambda: "RESULT HTTP 200" in pane_text(pane), 15), pane_text(pane)[-300:])
    finally:
        late.close()


def s_timeout(client: Client):
    pane = new_pane("https://example.edu")
    check("decision pane shown", wait_for(lambda: decision_panes(pane), 40))
    print("    (waiting out omac's 60 s timeout)")
    refused = wait_for(lambda: "RESULT HTTP" in pane_text(pane), 90, 2)
    check("omac denied on timeout", refused and "RESULT HTTP 000" in pane_text(pane), pane_text(pane)[-300:])
    check("stale decision pane closed itself", wait_for(lambda: not decision_panes(pane) and not popup_open(), 10),
          remote(procs("ask[.]py")))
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
    both_panes = wait_for(lambda: decision_panes(a) and decision_panes(b), 30)
    check("each agent has its own decision pane at the same time", both_panes)
    check("agent a answered", decide(client, "1", a))
    check("agent b answered", decide(client, "1", b))
    done = wait_for(lambda: "RESULT HTTP 200" in pane_text(a) and "RESULT HTTP 200" in pane_text(b), 20)
    check("both requests allowed", done, pane_text(a)[-120:] + " | " + pane_text(b)[-120:])


def s_same_agent_queue(client: Client):
    """One agent, two requests at once: never more than one decision pane for it."""
    pane = new_pane("https://example.org\nhttps://www.example.org", name="two-requests")
    seen_max = 0
    first = wait_for(lambda: decision_panes(pane), 40)
    for _ in range(6):
        seen_max = max(seen_max, len(decision_panes(pane)))
        time.sleep(0.5)
    check("one decision pane for the agent", first and seen_max == 1, f"max panes seen: {seen_max}")
    check("first request answered", decide(client, "1", pane))
    nxt = wait_for(lambda: decision_panes(pane), 20)
    check("second request follows in a pane", nxt)
    check("second request answered", decide(client, "1", pane))
    done = wait_for(lambda: pane_text(pane).count("HTTP 200") >= 2, 20)
    check("both requests allowed", done, pane_text(pane)[-300:])


def s_action_while_popup(client: Client):
    """Our start action must not steal keyboard input from an open decision popup."""
    focus_repo()
    pane = new_pane("https://example.org")
    check("decision pane shown", wait_for(lambda: decision_panes(pane), 40), pane_text(pane)[-300:])
    before = set(pane_states())
    api("plugin.action.invoke", {"plugin_id": "omac-herdr", "action_id": "start-claude"})
    new = wait_for(lambda: next(iter(set(pane_states()) - before), None), 15)
    check("action opened a pane while popup open", new)
    client.pump(2)
    check("first agent's decision answered", decide(client, "1", pane))
    check("answer reached the first agent", wait_for(lambda: "RESULT HTTP 200" in pane_text(pane), 15),
          pane_text(pane)[-200:])
    if new:  # the new agent got its own decision pane
        check("new agent's decision pane", decide(client, "6", new, 30))


def procs(pattern: str) -> str:
    """Shell command listing processes (pid and command line) matching an ERE; `pgrep -a` is
    Linux-only (macOS's pgrep prints only pids)."""
    return f"ps -axo pid=,command= | grep -E {shlex.quote(pattern)} | grep -v 'grep -E' || true"


def sidecar_reported(session_id: str) -> bool:
    """True once a herdr-bridge sidecar has reported exactly `session_id` to herdr. (Matching any
    "reported session" line once let another agent's report satisfy this check.)"""
    return f"reported session {session_id} " in remote(       # Linux: ~/.local/state; macOS: $TMPDIR
        'cat ~/.local/state/omac/run/*/logs/*.log "${TMPDIR:-/tmp}"/omac/omac-*/logs/*.log '
        '"${XDG_RUNTIME_DIR:-/nonexistent}"/omac/*/logs/*.log 2>/dev/null')    # ...; WSL/systemd: runtime dir


def pane_by_cwd(cwd: str) -> str | None:
    for p in api("pane.list").get("panes", []):
        if p.get("cwd") == cwd or p.get("foreground_cwd") == cwd:
            return p["pane_id"]
    return None


def s_resume(client: Client):
    """Session reported through the omac-herdr skill; after a herdr restart the pane resumes inside omac."""
    if not INSTALLED:            # the pack installed and registered it (the action would replace its copies)
        api("plugin.action.invoke", {"plugin_id": "omac-herdr", "action_id": "install-skill"})
    listed = wait_for(lambda: "omac-herdr" in remote("omac list 2>/dev/null"), 30)
    check("install-skill action registered omac-herdr", listed, remote("omac list 2>&1"))
    pane = new_pane(None, name="resume-me")
    started = wait_for(lambda: re.search(r"started session ([0-9a-f-]{36})", pane_text(pane)), 30)
    check("fake claude started with --settings hook", started, pane_text(pane)[-300:])
    if not started:
        return
    sid = started.group(1)
    check("SessionStart hook ran OK", "SessionStart hook exit 0" in pane_text(pane), pane_text(pane)[-300:])
    check("sidecar reported the session to herdr", wait_for(lambda: sidecar_reported(sid), 40))
    remote("herdr server stop >/dev/null 2>&1")          # persists session.json, ends all panes
    saved = json.loads(remote("cat ~/.config/herdr/session.json") or "{}")
    resumes = []

    def walk(node):
        if isinstance(node, dict):
            if "agent_resume" in node:
                resumes.append(node["agent_resume"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(saved)
    ours = [r for r in resumes if sid in r.get("argv", [])]
    check("resume command persisted via launcher",
          ours and ours[0]["argv"][:3] == ["python3", f"{ROOT}/plugin/launch.py", "resume"]
          and ours[0]["argv"][3:7] == ["--harness", "claude-code", "--session", sid]
          and ours[0]["source"] == "custom:omac-herdr", str(resumes))
    check("no bare harness resume persisted",
          not any(r.get("argv", [""])[0] in ("claude", "opencode", "omac") for r in resumes), str(resumes))
    client.close()
    again = Client()
    try:
        again.pump(8)

        def resumed_pane():
            for p in api("pane.list").get("panes", []):
                if f"resumed session {sid}" in pane_text(p["pane_id"]):
                    return p["pane_id"]
            return None
        restored = wait_for(resumed_pane, 40, 2)
        check("restored pane resumed the same session", restored)
        procs_ = remote(procs("omac continue"))
        check("resume runs inside omac (omac continue claude-code -s <id>)",
              f"omac continue claude-code -s {sid}" in procs_, procs_)
        check("resumed agent re-reported its session",
              restored and "SessionStart hook exit 0" in pane_text(restored))
    finally:
        again.close()


def s_moved_pane(client: Client):
    """Pane moved to another workspace: later reports and the blocked flag follow it (by terminal id)."""
    workdir = f"{HOMEDIR}/work/mover"
    remote(f"rm -rf {workdir}; mkdir -p {workdir} && cd {workdir} && echo https://example.org > .fake-url "
           "&& echo 10 > .fake-delay && touch .fake-clear", check=True)
    before = set(pane_states())
    api("tab.create", {"cwd": workdir, "focus": False})
    pane = wait_for(lambda: next(iter(set(pane_states()) - before), None), 10)
    remote(f"herdr pane run {pane} {shlex.quote('clear; ' + LAUNCH)}")
    check("agent started", wait_for(lambda: "started session" in pane_text(pane), 30), pane_text(pane)[-300:])
    terminal = next(p["terminal_id"] for p in api("pane.list")["panes"] if p["pane_id"] == pane)
    moved = api("pane.move", {"pane_id": pane, "destination": {"type": "new_workspace", "label": "moved"},
                              "focus": False}).get("move_result", {}).get("pane", {}).get("pane_id")
    check("pane id changed by the move", moved and moved != pane, f"{pane} -> {moved}")
    cleared = wait_for(lambda: re.search(r"new session ([0-9a-f-]{36})", pane_text(moved)), 30)
    check("agent started a new session after the move", cleared, pane_text(moved)[-300:])
    blocked = wait_for(lambda: pane_states().get(moved) == "blocked", 30)
    check("blocked flag on the moved pane", blocked, str(pane_states()))
    check("decision pane next to the moved agent", decide(client, "1", moved, 30))
    check("answer reached the moved agent", wait_for(lambda: "RESULT HTTP 200" in pane_text(moved), 15),
          pane_text(moved)[-200:])
    check("moved pane released", wait_for(lambda: pane_states().get(moved) != "blocked", 10), str(pane_states()))
    time.sleep(3)          # the decision's blocked/release must not have erased the resume command
    remote("herdr server stop >/dev/null 2>&1")
    saved = remote("cat ~/.config/herdr/session.json")
    new_sid = cleared.group(1) if cleared else "-"
    check("new session's resume stored on the moved pane", new_sid in saved and terminal,
          "new session id not in session.json")
    # Don't let this agent come back (and ask for network) in later scenarios.
    reset()
    client.close()


def s_doctor(client: Client):
    """Doctor popup opens on the remote client; its bwrap sandbox probes pass on Linux."""
    report = remote(f"HERDR_SOCKET_PATH=$HOME/.config/herdr/herdr.sock python3 {ROOT}/plugin/doctor.py",
                    timeout=90)
    for name in ("sandbox cannot write our files", "sandbox cannot reach herdr"):
        line = next((l for l in report.splitlines() if name in l), "")
        check(f"doctor: {name}", line.strip().startswith("✓"), line or report[-300:])
    check("doctor: no failures", "0 problem(s)" in report, report[-400:])
    api("plugin.action.invoke", {"plugin_id": "omac-herdr", "action_id": "doctor"})
    shown = client.wait_text("problem(s)", 90)
    check("doctor popup shown on remote client", shown)
    client.type("\r")


def s_worktree(client: Client):
    """worktree.created: we offer (notify), never start an agent."""
    before = set(pane_states())
    result = api("worktree.create", {"cwd": f"{HOMEDIR}/work/repo", "branch": f"wt-{int(time.time())}", "focus": False})
    check("worktree created", "error" not in result, str(result)[:300])
    time.sleep(4)
    logs = json.dumps(api("plugin.log.list", {"plugin_id": "omac-herdr", "limit": 20}))
    check("event hook found the worktree path", "worktree created: /" in logs, logs[-600:])
    new_agents = [p for p in set(pane_states()) - before if agents().get(p)]
    check("no agent auto-started", not new_agents, str(new_agents))


def screen_position(client: Client, text: bytes):
    """Where herdr drew `text` on the client's screen, as (row, col). herdr positions each
    word with its own cursor move (ESC[row;colH), optionally followed by styling."""
    pattern = rb"\x1b\[(\d+);(\d+)H(?:\x1b\[[0-9;]*m)*" + re.escape(text)
    matches = list(re.finditer(pattern, client.buf))
    if not matches:
        return None
    m = matches[-1]
    return int(m.group(1)), int(m.group(2))


def s_click(client: Client):
    """A real mouse click (as the outer terminal sends it) on a choice answers the decision."""
    pane = new_pane("https://example.com", name="click-me")
    found = wait_for(lambda: decision_panes(pane), 40)
    check("decision pane shown", found)
    if not found:
        return
    api("tab.focus", {"tab_id": found[0]["tab_id"]})       # make the agent's tab visible
    client.buf = b""
    client.pump(2)
    pos = screen_position(client, b"1)")      # the first choice's key: "1) Allow once" (unique, unlike
                                                # "Allow", which five choices contain)
    check("choice located on the client screen", pos, client.screen()[-400:])
    if not pos:
        return
    row, col = pos

    def style_of_first_choice():
        """The styling herdr emitted right before drawing '1)' (latest redraw)."""
        found = list(re.finditer(rb"\x1b\[" + str(row).encode() + rb";\d+H((?:\x1b\[[0-9;]*m)*) *1\)",
                                 client.buf))        # inverted lines draw their leading spaces too
        return found[-1].group(1) if found else None
    before = style_of_first_choice()
    client.buf = b""
    os.write(client.fd, f"\x1b[<35;{col + 4};{row}M".encode())        # pointer moves over the choice
    client.pump(1.5)
    hovered = style_of_first_choice()
    check("hover highlights the choice", hovered is not None and hovered != before,
          f"before={before!r} hovered={hovered!r}")
    client.buf = b""
    os.write(client.fd, f"\x1b[<35;{col + 4};{max(1, row - 6)}M".encode())   # ... and away again
    client.pump(1.5)
    check("highlight goes away with the pointer", style_of_first_choice() in (before, None))
    # press and release in one write: the way a terminal may deliver a quick click
    os.write(client.fd, f"\x1b[<0;{col + 4};{row}M\x1b[<0;{col + 4};{row}m".encode())
    check("click allowed the request", wait_for(lambda: "RESULT HTTP 200" in pane_text(pane), 15),
          pane_text(pane)[-300:])
    check("it answered the clicked choice (Allow once, nothing stored)",
          '"entries"' not in remote("cat ~/.config/omac/sandbox-profiles/default.pages.json 2>/dev/null")
          or '"entries": []' in remote("cat ~/.config/omac/sandbox-profiles/default.pages.json"))


def s_skill_approval(client: Client):
    """A skill route that needs approval (omac's radiolist dialog) reaches the decision pane over SSH."""
    remote("mkdir -p ~/.config/agents/skills && rm -rf ~/.config/agents/skills/approve-me && "
           f"cp -r {FIX}/approve-me ~/.config/agents/skills/ && "
           "omac register approve-me --global --force >/dev/null 2>&1", check=True)
    check("test skill registered", "approve-me" in remote("omac list"))
    workdir = f"{HOMEDIR}/work/skill-approval"
    remote(f"rm -rf {workdir}; mkdir -p {workdir} && touch {workdir}/.fake-skill", check=True)
    pane = api("tab.create", {"cwd": workdir, "focus": False}).get("root_pane", {}).get("pane_id")
    remote(f"herdr pane run {pane} {shlex.quote('clear; ' + LAUNCH)}")
    check("approval shown in the decision pane", decide(client, "1", pane, 40), pane_text(pane)[-400:])
    check("approved skill call succeeded", wait_for(lambda: "SKILL HTTP 200" in pane_text(pane), 20),
          pane_text(pane)[-400:])
    text = pane_text(pane)
    check("omac no longer says approvals are unavailable", "no dialog backend available" not in text, text[-400:])
    # Only our placeholder matters: a real DISPLAY (WSLg sets :0) is on omac's own env allowlist.
    check("placeholder display never reaches the sandbox",
          "WAYLAND_DISPLAY=-" in text and "omac-herdr-relay" not in text,
          next((l for l in text.splitlines() if "display env" in l), text[-200:]))
    remote("omac deregister approve-me >/dev/null 2>&1; rm -rf ~/.config/agents/skills/approve-me")


def hc_json(args: str) -> dict:
    try:
        return json.loads(remote(f"hc {args} --json") or "{}")
    except ValueError:
        return {}


def hc_terminals() -> list:
    return hc_json("ls").get("terminals", [])


def s_core_remote(client: Client):
    """Herdr Core on a machine without the Herdr app (WSL / SSH server): the decision opens as a
    terminal in the agent's tab (its herdr.space/herdr.tab labels), answered with key presses."""
    remote("hc server stop >/dev/null 2>&1; hc server start >/dev/null 2>&1; true")
    out = install_agent_part()
    check("agent part installed (command + skill)", "command installed" in out and "registered omac-herdr" in out,
          out[-400:])
    workdir = f"{HOMEDIR}/work/core-remote"
    remote(f"rm -rf {workdir}; mkdir -p {workdir} && echo https://example.org > {workdir}/.fake-url", check=True)
    # Exactly what the app would start: the palette entry's command, with the tab's labels.
    agent = hc_json(f"run --bg --cwd {workdir} --label herdr.space=sp-e2e --label herdr.tab=tb-e2e -- "
                    "sh -c '\"$HOME/.local/bin/omac-herdr\" start claude-code'").get("address")
    check("agent started in a labelled terminal", agent)
    blocked = wait_for(lambda: (hc_json(f"get {agent}").get("status") or {}).get("state") == "blocked", 60)
    check("agent shown as blocked (OSC 7501 root record)", blocked, str(hc_json(f"get {agent}").get("status")))

    def decision_terminal():
        for t in hc_terminals():
            full = hc_json(f"get {t['address']}")
            labels = full.get("labels") or {}
            if labels.get("herdr.tab") == "tb-e2e" and any("ask.py" in a for a in full.get("argv", [])):
                return t["address"]
        return None
    ask = wait_for(decision_terminal, 30)
    check("decision terminal opened in the agent's tab (same labels)", ask)
    if ask:
        time.sleep(1)
        check("decision terminal shows the countdown", "denies in" in remote(f"hc read {ask} --lines 0"))
        remote(f"hc keys {ask} 1")
        time.sleep(0.5)
        remote(f"hc keys {ask} enter")
    check("answer reached the agent", wait_for(lambda: "RESULT HTTP 200" in remote(f"hc read {agent}"), 20),
          remote(f"hc read {agent}")[-300:])
    check("decision terminal closed", wait_for(lambda: decision_terminal() is None, 15))
    check("blocked status cleared", wait_for(
        lambda: (hc_json(f"get {agent}").get("status") or {}).get("state") != "blocked", 15),
        str(hc_json(f"get {agent}").get("status")))
    check("no requests left", wait_for(lambda: not remote("ls ~/.local/state/omac-herdr/requests/ 2>/dev/null").strip(), 15))

    # No tab labels (e.g. a background sub-agent): nowhere to show it, so deny at once.
    work2 = f"{HOMEDIR}/work/core-nolabel"
    remote(f"rm -rf {work2}; mkdir -p {work2} && echo https://example.net > {work2}/.fake-url", check=True)
    started = time.time()
    lone = hc_json(f"run --bg --cwd {work2} -- sh -c '\"$HOME/.local/bin/omac-herdr\" start claude-code'").get("address")
    denied = wait_for(lambda: "RESULT HTTP 000" in remote(f"hc read {lone}"), 40)
    check("without tab labels: denied at once (not after omac's 60 s)", denied and time.time() - started < 40,
          remote(f"hc read {lone}")[-300:])
    remote(f"hc kill {agent}; hc kill {lone}; hc server stop >/dev/null 2>&1; true")


# ------------------------------------------------------------------ orchestration (SPEC §4.6)
def orch_repo(workdir: str) -> None:
    """A repo whose .git holds what a sandboxed agent could plant (omac#542): hooks and a smudge
    filter that record whether they ran on the host (HERDR_SOCKET_PATH is set there, never in
    the sandbox). The parent's .fake-script is untracked, so helpers don't get it."""
    marker = f"{HOMEDIR}/markers"
    hook = f'#!/bin/sh\necho "$0 herdr=${{HERDR_SOCKET_PATH:-none}} hc=${{HC_TERMINAL_ID:-none}}" >> {marker}/hooks.log 2>/dev/null\nexit 0\n'
    filt = f'sh -c \'echo "filter herdr=${{HERDR_SOCKET_PATH:-none}} hc=${{HC_TERMINAL_ID:-none}}" >> {marker}/hooks.log 2>/dev/null; cat\''
    script = (f"rm -rf {workdir} ~/.herdr/worktrees/{os.path.basename(workdir)} && mkdir -p {workdir} {marker} && cd {workdir} "
              "&& git init -q -b main && git config user.email dev@example.invalid && git config user.name dev "
              "&& echo hello > README && echo '* filter=probe' > .gitattributes && git add . && git commit -q -m init "
              f"&& git config filter.probe.smudge {shlex.quote(filt)} && git config filter.probe.clean cat "
              "&& for h in post-checkout reference-transaction post-index-change; do "
              f"printf %s {shlex.quote(hook)} > .git/hooks/$h; chmod +x .git/hooks/$h; done "
              f"&& cp {FIX}/orchestrate-parent.sh .fake-script")
    remote(script, check=True)


def host_ran_repo_code() -> str:
    """Lines of the hook/filter log written by a process outside the sandbox."""
    log = remote(f"cat {HOMEDIR}/markers/hooks.log 2>/dev/null")
    return "\n".join(l for l in log.splitlines() if "herdr=/" in l or ("hc=" in l and "hc=none" not in l))


def s_orchestrate(client: Client):
    """A sandboxed agent starts a helper agent: our confirmation (branch + task), a worktree made
    without running repo code, the helper sandboxed with its task, its message back; a denied one."""
    out = install_agent_part()
    check("skill (re)registered with the orchestration routes", "registered omac-herdr" in out, out[-300:])
    remote(f"rm -f {HOMEDIR}/markers/hooks.log")
    workdir = f"{HOMEDIR}/work/orch"
    orch_repo(workdir)
    pane = api("tab.create", {"cwd": workdir, "focus": False}).get("root_pane", {}).get("pane_id")
    remote(f"herdr pane run {pane} {shlex.quote('clear; ' + LAUNCH)}")
    found = wait_for(lambda: decision_panes(pane), 60)
    check("confirmation opened in the parent's tab", found)
    if not found:
        check("parent output", False, pane_text(pane)[-600:])
        return
    shown = wait_for(lambda: "helper-one" in remote(f"herdr pane read {found[0]['pane_id']}"), 10)
    text = remote(f"herdr pane read {found[0]['pane_id']}")
    check("confirmation shows branch, task and the #542 note",
          shown and "hello from the helper" in text and "omac#542" in text and "Allow" in text, text[-800:])
    check("parent shown as blocked while it waits", pane_states().get(pane) == "blocked", str(pane_states()))
    decide(client, "1", pane)                       # 1) Allow
    worktree = f"{HOMEDIR}/.herdr/worktrees/orch/helper-one"
    child = wait_for(lambda: next((p["pane_id"] for p in api("pane.list").get("panes", [])
                                   if (p.get("cwd") or "").startswith(worktree)
                                   and "task: INBOX" in pane_text(p["pane_id"])), None), 60)
    check("helper started in its worktree with its task", child,
          json.dumps([(p["pane_id"], p.get("cwd")) for p in api("pane.list").get("panes", [])]))
    if child:
        ctext = pane_text(child)
        check("helper runs under omac (sandboxed)", "fake-claude: started" in ctext and "omac" in remote(
            procs("omac start claude-code") + " | head -5"), ctext[-400:])
        check("helper's files checked out (inside the sandbox)",
              remote(f"cat {worktree}/README 2>/dev/null").strip() == "hello", remote(f"ls -la {worktree}"))
        check("helper is on its own branch", remote(f"git -C {worktree} branch --show-current").strip() == "helper-one")
        check("helper's message posted", "HTTP 202" in ctext, ctext[-300:])
    check("parent received the helper's message",
          wait_for(lambda: "INBOX" in pane_text(pane) and "hello from the helper" in pane_text(pane), 40),
          pane_text(pane)[-600:])
    wait_for(lambda: "LIST " in remote(f"herdr pane read {pane} --source recent-unwrapped --lines 200"), 20)
    listing = remote(f"herdr pane read {pane} --source recent-unwrapped --lines 200")
    # herdr can't classify the fake agent's screen ("unknown"); a real Claude Code shows idle.
    check("parent lists its helper (running, with a state)",
          re.search(r'"branch": "helper-one"[^}]*"status": "running", "state": "(idle|done|unknown)"', listing),
          listing[-600:])
    check("parent stopped its helper and removed the worktree",
          wait_for(lambda: '"worktree_removed": true' in remote(f"herdr pane read {pane} --source recent-unwrapped --lines 200"), 30),
          remote(f"herdr pane read {pane} --source recent-unwrapped --lines 200")[-600:])
    check("helper's pane closed", child and wait_for(lambda: child not in pane_states(), 15), str(pane_states()))
    check("worktree gone, branch kept", not remote(f"ls -d {worktree} 2>/dev/null").strip()
          and remote(f"git -C {workdir} branch --list helper-one").strip())
    check("skill visible to Claude Code (~/.claude/skills)", remote("ls ~/.claude/skills/omac-herdr/SKILL.md 2>/dev/null").strip())
    # second request: the user denies it; nothing is created
    found = wait_for(lambda: decision_panes(pane), 40)
    check("second confirmation shown", found)
    if found:
        decide(client, "2", pane)                   # 2) Deny
    check("parent sees the denial", wait_for(lambda: "DENIED-OK" in pane_text(pane), 30), pane_text(pane)[-400:])
    check("denied helper: no worktree, no branch",
          not remote(f"ls -d {HOMEDIR}/.herdr/worktrees/orch/helper-two 2>/dev/null").strip()
          and not remote(f"git -C {workdir} branch --list helper-two").strip())
    check("no repo hook or filter ran outside the sandbox", not host_ran_repo_code(), host_ran_repo_code())


def s_core_orchestrate(client: Client):
    """Herdr Core (machine without the app): the helper is a child terminal of the parent, started
    with --no-notify; confirmation in the parent's tab; message back through the mailbox."""
    remote("hc server stop >/dev/null 2>&1; hc server start >/dev/null 2>&1; true")
    install_agent_part()
    remote(f"rm -f {HOMEDIR}/markers/hooks.log")
    workdir = f"{HOMEDIR}/work/orch-core"
    orch_repo(workdir)
    parent = hc_json(f"run --bg --cwd {workdir} --label herdr.space=sp-orch --label herdr.tab=tb-orch -- "
                     "sh -c '\"$HOME/.local/bin/omac-herdr\" start claude-code'").get("address")
    check("parent started", parent)

    def ask_terminal():
        for t in hc_terminals():
            full = hc_json(f"get {t['address']}")
            if (full.get("labels") or {}).get("herdr.tab") == "tb-orch" and any("ask.py" in a for a in full.get("argv", [])):
                return t["address"]
        return None
    ask = wait_for(ask_terminal, 60)
    check("confirmation terminal in the parent's tab", ask, remote(f"hc read {parent}")[-500:])
    if not ask:
        return
    time.sleep(1)
    check("confirmation shows the task", "hello from the helper" in remote(f"hc read {ask} --lines 0"))
    check("parent shown as blocked while it waits",
          (hc_json(f"get {parent}").get("status") or {}).get("state") == "blocked", str(hc_json(f"get {parent}").get("status")))
    remote(f"hc keys {ask} 1"); time.sleep(0.5); remote(f"hc keys {ask} enter")

    def child():
        for t in hc_terminals():
            full = hc_json(f"get {t['address']}")
            if (full.get("labels") or {}).get("omac-herdr.agent"):
                return full
        return None
    info = wait_for(child, 40)
    check("helper is a child terminal of the parent", info and info.get("parent") in (parent, f"{parent}"),
          json.dumps(info)[:400] if info else "none")
    if info:
        check("helper got its task", wait_for(lambda: "task: INBOX" in remote(f"hc read {info['address']}"), 40),
              remote(f"hc read {info['address']}")[-400:])
    check("parent received the helper's message",
          wait_for(lambda: "hello from the helper" in remote(f"hc read {parent}"), 40), remote(f"hc read {parent}")[-500:])
    check("nothing typed into the parent by Herdr Core (--no-notify)", "<hc>" not in remote(f"hc read {parent}"))
    check("parent stopped its helper and removed the worktree",
          wait_for(lambda: '"worktree_removed": true' in remote(f"hc read {parent} --lines 200").replace("\n", ""), 30),
          remote(f"hc read {parent}")[-500:])
    if info:
        check("helper terminal gone", wait_for(lambda: info["address"] not in [t["address"] for t in hc_terminals()], 15))
    ask = wait_for(ask_terminal, 40)
    if ask:
        time.sleep(1)
        remote(f"hc keys {ask} 2"); time.sleep(0.5); remote(f"hc keys {ask} enter")
    check("second helper denied", wait_for(lambda: "DENIED-OK" in remote(f"hc read {parent}"), 30))
    check("no repo hook or filter ran outside the sandbox", not host_ran_repo_code(), host_ran_repo_code())
    remote("for t in $(hc ls --json | python3 -c 'import json,sys;[print(t[\"address\"]) for t in json.load(sys.stdin)[\"terminals\"]]'); "
           "do hc kill $t; done; hc server stop >/dev/null 2>&1; true")


SCENARIO_LIMIT = {"orchestrate": 300, "core_orchestrate": 300, "core_remote": 240, "doctor": 150, "moved_pane": 150, "resume": 150, "timeout": 180, "queue": 150, "late_attach": 150}
SCENARIOS = {"orchestrate": s_orchestrate, "core_orchestrate": s_core_orchestrate, "core_remote": s_core_remote, "skill_approval": s_skill_approval, "click": s_click, "same_agent_queue": s_same_agent_queue, "doctor": s_doctor, "worktree": s_worktree, "resume": s_resume, "moved_pane": s_moved_pane, "action_while_popup": s_action_while_popup, "action_allow": s_action_allow, "deny": s_deny, "late_attach": s_late_attach,
             "queue": s_queue, "timeout": s_timeout}


def reset() -> None:
    """Fresh server state: stop herdr, wait until it has written its session file on
    shutdown, then delete it (deleting earlier races the write and restores old agents)."""
    remote("herdr server stop >/dev/null 2>&1; for i in $(seq 1 50); do "
           "herdr status 2>/dev/null | grep -q 'status: running' || break; sleep 0.2; done; sleep 1; "
           + ("" if LOCAL else "pkill -f 'omac [s]tart|omac [c]ontinue'; pkill -f '[f]ake-claude|bin/[c]laude'; ") +
           "rm -rf ~/.local/state/herdr/plugins/omac-herdr/requests ~/work/example* ~/work/mover "
           "~/.config/omac/sandbox-profiles/default.pages.json "
           "~/.local/state/herdr/plugins/omac-herdr/sessions "
           "~/.config/herdr/session.json ~/.config/herdr/session-snapshots")


def main(names: list[str]) -> int:
    names = names or list(SCENARIOS)
    reset()
    client = Client()
    try:
        check("client attached (server started by herdr --remote)",
              wait_for(lambda: "running" in remote("herdr status"), 20))
        check("fresh server: nothing restored", not any(pane_states().get(p) == "blocked" for p in pane_states())
              and len(pane_states()) <= 1, str(pane_states()))
        if not INSTALLED:
            remote(f"herdr plugin uninstall omac-herdr >/dev/null 2>&1; herdr plugin link {ROOT} >/dev/null",
                   check=True)                         # always test the image's copy, never a GitHub install
        api("workspace.create", {"cwd": f"{HOMEDIR}/work/repo", "label": "repo", "focus": True})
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
                      remote(procs("ask[.]py|zenity|omac start") + " | cut -c1-100; "
                             "ls ~/.local/state/herdr/plugins/omac-herdr/requests/"))
            finally:
                signal.alarm(0)
            if name in ("late_attach", "resume", "moved_pane"):
                client = Client()
                client.pump(5)
    finally:
        client.close()
    learned = remote("cat ~/.config/omac/sandbox-profiles/default.pages.json 2>/dev/null")
    check("no permanent network rule was learned (no stray keys)", '"entries": []' in learned or not learned.strip()
          or '"entries"' not in learned, learned[:300])
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
