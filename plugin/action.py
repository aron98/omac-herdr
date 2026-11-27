"""herdr plugin actions (run in the background by herdr, not in a pane).

  python3 action.py start [<harness>]   open a tab/split in the focused pane's cwd and launch an agent there
"""
from __future__ import annotations

import os
import shlex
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


def main(argv) -> int:
    if not argv or argv[0] != "start":
        print(__doc__, file=sys.stderr)
        return 2
    try:
        return start(argv[1] if len(argv) > 1 else None)
    except (HerdrError, ValueError) as exc:
        print(f"omac-herdr: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
