"""Orchestration: sandboxed agents start and talk to sandboxed helper agents (SPEC §4.6).

Runs on the host, started by the herdr-bridge sidecar (plugin/orchestrate.py) with the sidecar's
environment. The caller is always the sidecar's own agent (OMAC_HERDR_AGENT_ID, set by the
launcher on the host); request bodies only carry validated values (branch, harness, task, text,
numbers) and never name panes, terminals, commands or other agents' ids except a child id that
is checked against our records.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

from . import core, frontends, gitwt, registry
from .herdr import Herdr, HerdrError

SPAWN_TITLE = "omac-herdr: start a helper agent"
DISCARD_TITLE = "omac-herdr: discard a helper's changes"
SPAWN_TIMEOUT = 120
WAIT_MAX = 25           # omac's facade gives a sidecar 30 s to answer
READ_MAX = 200
SETTLED = ("idle", "done", "blocked")

Result = Tuple[int, dict]


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- context
class Context:
    def __init__(self, env: Mapping[str, str]):
        self.env = env
        self.frontend = frontends.detect(env)
        if self.frontend is None:
            raise Refused(409, "not running inside herdr or Herdr Core")
        default = core.core_state_dir if self.frontend == frontends.CORE else core.state_dir
        self.state = frontends._state_dir(env, default)
        agent_id = env.get("OMAC_HERDR_AGENT_ID", "")
        self.me = registry.load(self.state, agent_id) if core.valid_agent_id(agent_id) else None
        if self.me is None:
            raise Refused(409, "this agent was not started by omac-herdr (no agent record)")

    def config(self) -> dict:
        try:
            return core.load_config()
        except core.ConfigError as exc:
            raise Refused(500, f"omac-herdr config: {exc}")

    def limits(self) -> Dict[str, object]:
        try:
            return core.profile(self.config(), self.me.get("profile"))[1]
        except core.ConfigError as exc:
            raise Refused(403, str(exc))

    def child(self, child_id: str) -> dict:
        record = registry.load(self.state, child_id) if core.valid_agent_id(child_id) else None
        if record is None or record.get("parent") != self.me["id"]:
            raise Refused(404, "no such helper agent")       # same answer for "not yours"
        return record


# ---------------------------------------------------------------- front-end control
class TuiControl:
    def __init__(self, env: Mapping[str, str]):
        self.herdr = Herdr(env.get("HERDR_SOCKET_PATH"))

    def pane_of(self, record: dict) -> Optional[dict]:
        terminal = record.get("terminal")
        if not terminal:
            return None
        for pane in self.herdr.call("pane.list", {}).get("panes", []):
            if pane.get("terminal_id") == terminal:
                return pane
        return None

    def state(self, record: dict) -> str:
        pane = self.pane_of(record)
        if pane is None:
            return "exited"
        if not pane.get("agent"):
            return "starting" if time.time() - record.get("launched", 0) < 60 else "exited"
        return str(pane.get("agent_status") or "unknown")

    def launch(self, record: dict, repo: str, command: List[str]) -> dict:
        result = self.herdr.call("worktree.open", {"cwd": repo, "path": record["worktree"], "focus": False,
                                                   "label": record["branch"][:40]})
        root = result.get("root_pane") or {}
        pane = root.get("pane_id")
        if not pane:
            raise HerdrError("bad_response", "worktree.open returned no pane")
        terminal = root.get("terminal_id") or self.herdr.call("pane.get", {"pane_id": pane}).get(
            "pane", {}).get("terminal_id")
        # exec: when the helper's agent exits, its pane goes with it
        self.herdr.call("pane.send_input", {"pane_id": pane, "text": "exec " + shlex.join(command), "keys": ["Enter"]})
        return {"terminal": terminal, "workspace": (result.get("workspace") or {}).get("workspace_id")}

    def stop(self, record: dict) -> None:
        pane = self.pane_of(record)
        if pane is not None:
            self.herdr.call("pane.close", {"pane_id": pane["pane_id"]})

    def prompt(self, record: dict, text: str) -> None:
        pane = self.pane_of(record)
        if pane is None:
            raise Refused(409, "the helper agent has exited")
        self.herdr.call("agent.prompt", {"target": pane["pane_id"], "text": text})

    def read(self, record: dict, lines: int) -> str:
        pane = self.pane_of(record)
        if pane is None:
            raise Refused(409, "the helper agent has exited")
        result = self.herdr.call("pane.read", {"pane_id": pane["pane_id"], "source": "recent_unwrapped",
                                               "lines": lines, "format": "text"})
        return _find_text(result)

    def wait(self, record: dict, timeout: int) -> str:
        pane = self.pane_of(record)
        if pane is None:
            return "exited"
        if not pane.get("agent"):
            return self.state(record)
        try:
            self.herdr.timeout = timeout + 5
            self.herdr.call("agent.wait", {"target": pane["pane_id"], "until": list(SETTLED),
                                           "timeout_ms": timeout * 1000})
        except HerdrError as exc:
            if exc.code not in ("timeout", "wait_timeout"):
                raise
        return self.state(record)


class CoreControl:
    def __init__(self, env: Mapping[str, str]):
        self.env = env
        self.hc = shutil.which("hc", path=env.get("PATH"))
        if not self.hc:
            raise Refused(500, "hc not found")

    def run(self, *args: str, timeout: float = 10) -> "tuple[int, str]":
        try:
            out = subprocess.run([self.hc, *args], capture_output=True, text=True, timeout=timeout,
                                 stdin=subprocess.DEVNULL)
            return out.returncode, out.stdout
        except (OSError, subprocess.TimeoutExpired):
            return 1, ""

    def info(self, record: dict) -> Optional[dict]:
        address = record.get("terminal")
        if not address:
            return None
        code, out = self.run("get", address, "--json")
        try:
            return json.loads(out) if code == 0 else None
        except ValueError:
            return None

    def state(self, record: dict) -> str:
        info = self.info(record)
        if info is None or info.get("state") not in (None, "live", "running"):
            return "exited"
        status = info.get("status") or {}
        state = status.get("state") if isinstance(status, dict) else None
        if not state:
            return "starting" if time.time() - record.get("launched", 0) < 60 else "unknown"
        return {"needs-input": "blocked"}.get(state, state)

    def launch(self, record: dict, repo: str, command: List[str]) -> dict:
        parent = self.env.get("HC_TERMINAL_ID", "")
        argv = ["run", "--bg", "--json", "--no-notify", "--outlive-parent", "--rm", "--cwd", record["worktree"]]
        if parent:
            argv += ["--parent", parent]
        space = frontends.Core(self.env).tab_labels().get("herdr.space")
        if space:
            argv += ["--label", f"herdr.space={space}"]
        argv += ["--label", f"omac-herdr.agent={record['id']}", "--", *command]
        code, out = self.run(*argv, timeout=15)
        try:
            address = json.loads(out).get("address") if code == 0 else None
        except ValueError:
            address = None
        if not address:
            raise Refused(500, "hc run failed")
        return {"terminal": address}

    def stop(self, record: dict) -> None:
        if record.get("terminal"):
            self.run("kill", record["terminal"], timeout=10)
            self.run("rm", record["terminal"], timeout=10)

    def prompt(self, record: dict, text: str) -> None:
        if not record.get("terminal"):
            raise Refused(409, "the helper agent has not started yet")
        code, out = self.run("send", "--if", "idle", record["terminal"], text, "--json", timeout=15)
        if code != 0:
            raise Refused(409, "the helper agent is not idle (it may be waiting for the user)")

    def read(self, record: dict, lines: int) -> str:
        if not record.get("terminal"):
            return ""
        code, out = self.run("read", record["terminal"], "--lines", str(lines), timeout=10)
        return "\n".join(out.splitlines()[-lines:])

    def wait(self, record: dict, timeout: int) -> str:
        if record.get("terminal"):
            self.run("wait", record["terminal"], "--timeout", str(timeout), "--json", timeout=timeout + 5)
        return self.state(record)


def control(ctx: Context):
    return CoreControl(ctx.env) if ctx.frontend == frontends.CORE else TuiControl(ctx.env)


def _find_text(node) -> str:
    if isinstance(node, dict):
        if isinstance(node.get("text"), str):
            return node["text"]
        for value in node.values():
            found = _find_text(value)
            if found:
                return found
    return ""


# ---------------------------------------------------------------- routes
def summary(record: dict, state: Optional[str] = None) -> dict:
    out = {k: record.get(k) for k in ("id", "harness", "branch", "worktree", "status")}
    if record.get("worktree_removed"):
        out["worktree_removed"] = True
    if record.get("error"):
        out["error"] = record["error"]
    if state:
        out["state"] = state
    return out


def live_state(ctx: Context, record: dict) -> str:
    if record.get("status") in ("awaiting-approval", "denied", "failed", "starting", "stopped", "removing"):
        return str(record["status"])
    try:
        state = control(ctx).state(record)
    except (HerdrError, Refused):
        return "unknown"
    if state == "exited" and record.get("status") != "exited":
        registry.update(ctx.state, record["id"], status="exited")
    return state


def spawn(ctx: Context, body: dict) -> Result:
    limits = ctx.limits()
    harness = body.get("harness") or ctx.me.get("harness")
    try:
        harness = core.normalize_harness(str(harness))
    except ValueError as exc:
        raise Refused(400, str(exc))
    if harness not in limits["harnesses"]:      # type: ignore[operator]
        raise Refused(403, f"harness {harness} is not allowed in profile {ctx.me.get('profile')!r}")
    if "sandbox_profile" in ctx.me:             # inherited in registry.create_child, never chosen here
        try:
            core.validate_sandbox_profile(ctx.me["sandbox_profile"])
        except ValueError as exc:
            raise Refused(409, f"this agent's recorded sandbox profile is not valid: {exc}")
    branch = body.get("branch")
    if not core.valid_branch(branch):
        raise Refused(400, "branch: letters, digits and . _ / - (max 64, no '..', no leading '-')")
    task = core.clean_task(body.get("task"))
    # More than one word: `claude <word>` would run a Claude Code subcommand (update, doctor, mcp…).
    if task is None or len(task.split()) < 2:
        raise Refused(400, f"task: at least two words, at most {core.TASK_MAX} characters, not starting with '-'")
    workdir = ctx.me.get("workdir")
    if not isinstance(workdir, str) or not os.path.isabs(workdir):
        raise Refused(409, "unknown workdir")
    try:
        repo = gitwt.repo_info(workdir)
    except gitwt.GitError as exc:
        raise Refused(409, f"not a git repository with a commit: {exc}")
    worktree = str(core.worktrees_root() / str(repo["name"]) / core.branch_slug(branch))
    if os.path.lexists(worktree) or gitwt.branch_exists(str(repo["toplevel"]), branch):
        raise Refused(409, f"branch {branch!r} or folder {worktree} already exists")
    if core.relay_placement_problem(Path(worktree)):
        raise Refused(409, "the worktree folder would contain omac-herdr itself")
    record, reason = registry.create_child(ctx.state, ctx.me, limits, harness=harness, branch=branch,
                                           task=task, worktree=worktree, repo=repo["toplevel"],
                                           base=repo["head"], parent_linked=repo["linked"])
    if record is None:
        raise Refused(429, reason)
    start_background(ctx.env, record["id"])
    return 202, {**summary(record), "note": "waiting for the user to allow it; poll GET /agents"}


def start_background(env: Mapping[str, str], child_id: str, op: str = "run-spawn") -> None:
    script = core.plugin_root() / "plugin" / "orchestrate.py"
    env = dict(env)
    tty = frontends.tty_path()      # the agent's terminal (we share it), for Herdr Core's blocked flag
    if tty == "/dev/tty":
        tty = frontends.controlling_pts()
    if tty:
        env["OMAC_HERDR_TTY"] = tty
    subprocess.Popen([sys.executable, str(script), op, child_id], env=env,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, cwd=str(core.plugin_root()))


def confirmation_text(ctx: Context, record: dict) -> str:
    lines = [
        f"A sandboxed {ctx.me.get('harness')} agent in {ctx.me.get('workdir')} wants to start a helper agent.",
        "",
        f"Harness:  {record['harness']} (sandboxed by omac)",
        f"Branch:   {record['branch']} (new, from {str(record['base'])[:12]})",
        f"Folder:   {record['worktree']}",
        *([f"Sandbox:  omac profile {record['sandbox_profile']} (the same as the agent's)"]
          if record.get("sandbox_profile") else []),
        "",
        "Task:",
        *record["task"].splitlines(),
    ]
    if not record.get("parent_linked"):
        lines += ["", "Note: the parent works in a normal checkout, where a sandboxed agent can change",
                  ".git/hooks and .git/config (omac#542). Starting the helper doesn't run them."]
    return "\n".join(lines)


def run_spawn(env: Mapping[str, str], child_id: str) -> int:
    """Background part of POST /agents: ask, create the worktree, start the child."""
    from . import relay
    ctx = Context(env)
    record = ctx.child(child_id)
    if record.get("status") != "awaiting-approval":
        return 1
    dialog = relay.Dialog(title=SPAWN_TITLE, text=confirmation_text(ctx, record),
                          labels=["Allow", "Deny"], default="Deny")
    try:
        answer = relay.relay_decision(dialog, env=env, deadline=SPAWN_TIMEOUT)
    except Exception as exc:          # fail closed (S6)
        answer = None
        print(f"omac-herdr orchestrate: decision failed: {exc}", file=sys.stderr)
    if answer != "Allow":
        registry.update(ctx.state, child_id, status="denied")
        return 0
    try:
        gitwt.add_worktree(record["repo"], record["worktree"], record["branch"], record["base"])
    except gitwt.GitError as exc:
        registry.update(ctx.state, child_id, status="failed", error=f"worktree: {exc}"[:300])
        return 1
    registry.update(ctx.state, child_id, status="starting", launched=time.time())
    command = [sys.executable, str(core.launcher_path()), "start", record["harness"], "--child", child_id]
    if ctx.frontend == frontends.CORE:
        command = ["/usr/bin/env", f"PATH={env.get('PATH', '')}", *command]
    try:
        handle = control(ctx).launch(record, record["repo"], command)
    except (HerdrError, Refused) as exc:
        registry.update(ctx.state, child_id, status="failed", error=f"launch: {exc}"[:300])
        return 1
    registry.update(ctx.state, child_id, **handle)
    return 0


def stop(ctx: Context, child_id: str, body: dict) -> Result:
    """Stop an own helper (close its pane/terminal); with remove_worktree, also remove its
    worktree. The branch always stays (its commits are the helper's result). Uncommitted changes
    are never discarded without the user: discard_changes asks first."""
    record = ctx.child(child_id)
    remove, discard = body.get("remove_worktree") is True, body.get("discard_changes") is True
    if record.get("status") == "awaiting-approval":
        raise Refused(409, "the user hasn't answered yet; nothing to stop")
    if record.get("status") == "removing":
        raise Refused(409, "already waiting for the user to allow discarding its changes")
    try:
        control(ctx).stop(record)
    except (HerdrError, Refused):
        pass                                         # already gone
    if record.get("status") not in ("denied", "failed"):
        registry.update(ctx.state, child_id, status="stopped")
    worktree = record.get("worktree")
    if not remove or record.get("worktree_removed") or not worktree or not os.path.isdir(worktree):
        return 200, {**summary(ctx.child(child_id)), "stopped": True}
    if not core.is_within(Path(worktree), core.worktrees_root()):
        raise Refused(409, "not a helper worktree")
    ok, changes = gitwt.sandboxed_status(worktree, sandbox_profile=record.get("sandbox_profile"))
    if not ok:
        raise Refused(502, "could not check the worktree for uncommitted changes")
    if changes and not discard:
        return 409, {**summary(ctx.child(child_id)), "stopped": True,
                     "error": f"{len(changes)} uncommitted change(s) in the worktree; commit them on the branch "
                              "first (prompt the helper before stopping it), or ask again with "
                              "discard_changes: true (the user must allow it)", "changes": changes[:20]}
    if changes:
        registry.update(ctx.state, child_id, status="removing", changes=changes[:20])
        start_background(ctx.env, child_id, "run-remove")
        return 202, {**summary(ctx.child(child_id)), "note": "waiting for the user to allow discarding the changes"}
    try:
        gitwt.remove_worktree(record["repo"], worktree)
    except gitwt.GitError as exc:
        raise Refused(500, f"could not remove the worktree: {exc}"[:300])
    registry.update(ctx.state, child_id, worktree_removed=True)
    return 200, {**summary(ctx.child(child_id)), "stopped": True, "worktree_removed": True,
                 "note": f"branch {record.get('branch')} kept"}


def run_remove(env: Mapping[str, str], child_id: str) -> int:
    """Background part of stop with discard_changes: ask, then remove."""
    from . import relay
    ctx = Context(env)
    record = ctx.child(child_id)
    if record.get("status") != "removing":
        return 1
    changes = record.get("changes") or []
    text = "\n".join([f"A sandboxed {ctx.me.get('harness')} agent wants to remove its helper's worktree",
                      f"{record['worktree']} (branch {record['branch']} stays),",
                      f"discarding {len(changes)} uncommitted change(s):", "", *changes[:20]])
    dialog = relay.Dialog(title=DISCARD_TITLE, text=text, labels=["Discard", "Keep"], default="Keep")
    try:
        answer = relay.relay_decision(dialog, env=env, deadline=SPAWN_TIMEOUT)
    except Exception:                 # fail closed (S6)
        answer = None
    if answer != "Discard":
        registry.update(ctx.state, child_id, status="stopped", error="the user kept the worktree")
        return 0
    try:
        gitwt.remove_worktree(record["repo"], record["worktree"])
    except gitwt.GitError as exc:
        registry.update(ctx.state, child_id, status="stopped", error=f"remove: {exc}"[:300])
        return 1
    registry.update(ctx.state, child_id, status="stopped", worktree_removed=True, error=None)
    return 0


def list_children(ctx: Context) -> Result:
    return 200, {"agents": [summary(c, live_state(ctx, c)) for c in registry.children(ctx.state, ctx.me["id"])]}


def prompt(ctx: Context, child_id: str, body: dict) -> Result:
    record = ctx.child(child_id)
    text = core.clean_task(body.get("text"))
    if text is None:
        raise Refused(400, f"text: non-empty, at most {core.TASK_MAX} characters, not starting with '-'")
    state = live_state(ctx, record)
    if state not in ("idle", "done"):
        raise Refused(409, f"the helper agent is {state}; prompt it when it is idle")
    try:
        control(ctx).prompt(record, text)
    except HerdrError as exc:
        raise Refused(409, f"not sent: {exc.code}")
    return 200, {"sent": True}


def read(ctx: Context, child_id: str, query: Mapping[str, str]) -> Result:
    record = ctx.child(child_id)
    try:
        lines = max(1, min(READ_MAX, int(query.get("lines") or 60)))
    except ValueError:
        raise Refused(400, "lines must be a number")
    try:
        text = control(ctx).read(record, lines)
    except HerdrError as exc:
        raise Refused(409, f"cannot read: {exc.code}")
    return 200, {"id": child_id, "text": text}


def wait(ctx: Context, child_id: str, body: dict) -> Result:
    record = ctx.child(child_id)
    try:
        timeout = max(1, min(WAIT_MAX, int(body.get("timeout") or WAIT_MAX)))
    except (TypeError, ValueError):
        raise Refused(400, "timeout must be a number of seconds")
    if record.get("status") in ("awaiting-approval", "starting"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            record = ctx.child(child_id)
            if record.get("status") not in ("awaiting-approval",) and record.get("terminal"):
                break
            time.sleep(1)
        else:
            return 200, summary(record, live_state(ctx, record))
        timeout = max(1, int(deadline - time.time()))
    try:
        state = control(ctx).wait(record, timeout)
    except HerdrError:
        state = live_state(ctx, record)
    return 200, summary(ctx.child(child_id), state)


def inbox_post(ctx: Context, body: dict) -> Result:
    parent = ctx.me.get("parent")
    if not parent:
        raise Refused(409, "this agent has no parent agent")
    text = body.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > registry.MESSAGE_MAX:
        raise Refused(400, f"text: non-empty, at most {registry.MESSAGE_MAX} characters")
    ok, reason = registry.post(ctx.state, parent, ctx.me["id"], text)
    if not ok:
        raise Refused(429, reason)
    return 202, {"queued": True}


def inbox_get(ctx: Context) -> Result:
    return 200, {"messages": registry.take(ctx.state, ctx.me["id"])}


def handle(env: Mapping[str, str], method: str, path: str, query: Mapping[str, str], body: dict) -> Result:
    try:
        ctx = Context(env)
        parts = [p for p in path.split("/") if p]
        if parts == ["agents"] and method == "GET":
            return list_children(ctx)
        if parts == ["agents"] and method == "POST":
            return spawn(ctx, body)
        if len(parts) == 3 and parts[0] == "agents":
            child, action = parts[1], parts[2]
            if action == "prompt" and method == "POST":
                return prompt(ctx, child, body)
            if action == "read" and method == "GET":
                return read(ctx, child, query)
            if action == "wait" and method == "POST":
                return wait(ctx, child, body)
            if action == "stop" and method == "POST":
                return stop(ctx, child, body)
        if parts == ["inbox"]:
            if method == "POST":
                return inbox_post(ctx, body)
            if method == "GET":
                return inbox_get(ctx)
        return 404, {"error": "not found"}
    except Refused as exc:
        return exc.status, {"error": str(exc)}
    except (HerdrError, OSError) as exc:
        return 502, {"error": f"{type(exc).__name__}: {exc}"[:300]}
