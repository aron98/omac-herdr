"""herdr plugin actions (run in the background by herdr, not in a pane).

  python3 action.py start [<harness>]   open a tab/split in the focused pane's cwd and launch an agent there
  python3 action.py install-skill       install the herdr-bridge omac skill (+ OpenCode hook) and register it
  python3 action.py doctor              open the doctor report in a popup
  python3 action.py worktree-created    (event hook) offer to start an agent in a new worktree
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))

from omac_herdr import core                    # noqa: E402
from omac_herdr.herdr import Herdr, HerdrError  # noqa: E402


def _new_pane_id(result: dict) -> str:
    for key in ("root_pane", "pane"):
        if isinstance(result.get(key), dict) and result[key].get("pane_id"):
            return result[key]["pane_id"]
    raise HerdrError("bad_response", f"no pane id in {sorted(result)}")


def start(harness_arg: "str | None") -> int:
    config = core.load_config()
    harness = core.normalize_harness(harness_arg or str(config["default_harness"]))
    herdr = Herdr()
    focused = os.environ.get("HERDR_PANE_ID")
    cwd = None
    if focused:
        pane = herdr.call("pane.get", {"pane_id": focused}).get("pane", {})
        cwd = pane.get("foreground_cwd") or pane.get("cwd")
    cwd = cwd or os.path.expanduser("~")
    problem = core.relay_placement_problem(Path(cwd))
    if problem:
        herdr.call("notification.show", {"title": "omac-herdr: not launched", "body": problem[:240]})
        return 2
    # Never steal keyboard input from an open decision popup (herdr focus bug).
    focus = not core.decision_pending()
    if config["placement"] == "split" and focused:
        result = herdr.call("pane.split", {"target_pane_id": focused, "direction": "right", "cwd": cwd, "focus": focus})
    else:
        params = {"cwd": cwd, "focus": focus, "label": core.agent_label(harness)}
        if os.environ.get("HERDR_WORKSPACE_ID"):
            params["workspace_id"] = os.environ["HERDR_WORKSPACE_ID"]
        result = herdr.call("tab.create", params)
    pane_id = _new_pane_id(result)
    # A normal shell pane (not a plugin pane): herdr restore types resume commands into its shell.
    command = shlex.join(["python3", str(core.launcher_path()), "start", harness])
    herdr.call("pane.send_input", {"pane_id": pane_id, "text": command, "keys": ["Enter"]})
    return 0


def install_skill() -> int:
    """Copy the skill to the user-global skill root (read-only inside the sandbox),
    install the OpenCode hook, then run `omac register` visibly in a new tab: the
    user sees exactly what omac registers and answers any prompt themselves."""
    herdr = Herdr()
    source = core.plugin_root() / "skill" / core.SKILL_NAME
    target = core.skill_dir()
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)
    notes = [f"skill copied to {target}"]
    opencode_plugins = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode" / "plugins"
    if shutil.which("opencode") or opencode_plugins.parent.is_dir():
        opencode_plugins.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / "hooks" / "opencode-herdr-bridge.js", opencode_plugins / "omac-herdr-bridge.js")
        notes.append(f"OpenCode hook installed in {opencode_plugins}")
    params = {"cwd": str(Path.home()), "focus": not core.decision_pending(), "label": "omac register"}
    if os.environ.get("HERDR_WORKSPACE_ID"):
        params["workspace_id"] = os.environ["HERDR_WORKSPACE_ID"]
    pane_id = _new_pane_id(herdr.call("tab.create", params))
    script = "; ".join([*(f"echo {shlex.quote('omac-herdr: ' + n)}" for n in notes),
                        f"omac register {core.SKILL_NAME} --global --force",
                        "echo; echo 'omac-herdr: done. You can close this tab.'"])
    herdr.call("pane.send_input", {"pane_id": pane_id, "text": script, "keys": ["Enter"]})
    return 0


def doctor() -> int:
    Herdr().call("plugin.pane.open", {"plugin_id": core.PLUGIN_ID, "entrypoint": "doctor", "placement": "popup"})
    return 0


def worktree_path(context: dict, event: dict) -> "str | None":
    """Find the new worktree's path in herdr's event/context JSON (shape not documented)."""
    for blob in (event, context):
        stack = [blob]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                for key in ("worktree_path", "path", "worktree_cwd", "cwd"):
                    value = node.get(key)
                    if isinstance(value, str) and os.path.isabs(value):
                        return value
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)
    return None


def worktree_created() -> int:
    """Offer, never start: a new worktree is a new omac project (fresh registrations,
    cache and approvals), and starting an agent is the user's call."""
    def load(name):
        try:
            return json.loads(os.environ.get(name) or "{}")
        except ValueError:
            return {}
    path = worktree_path(load("HERDR_PLUGIN_CONTEXT_JSON"), load("HERDR_PLUGIN_EVENT_JSON"))
    print(f"omac-herdr: worktree created: {path}")
    if path and core.relay_placement_problem(Path(path)) is None:
        Herdr().call("notification.show", {
            "title": "omac-herdr: new worktree",
            "body": f"{os.path.basename(path)}: start a sandboxed agent there: herdr plugin action invoke omac-herdr.start-claude"[:240]})
    return 0


def main(argv) -> int:
    commands = {"start": lambda: start(argv[1] if len(argv) > 1 else None), "install-skill": install_skill,
                "doctor": doctor, "worktree-created": worktree_created}
    if not argv or argv[0] not in commands:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        return commands[argv[0]]()
    except (HerdrError, ValueError) as exc:
        print(f"omac-herdr: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
