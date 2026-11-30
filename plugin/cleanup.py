"""omac-herdr cleanup: remove what agents and helper agents left behind.

  python3 cleanup.py            show the plan, then clean (asks before discarding uncommitted work)
  python3 cleanup.py --dry-run  only show the plan
  python3 cleanup.py --yes      clean without asking; worktrees with uncommitted changes are kept

Runs on the host (a herdr pane, a Herdr app tab or any terminal); see omac_herdr/cleanup.py
for what counts as left behind.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))

from omac_herdr import cleanup  # noqa: E402

from omac_herdr.core import extend_path  # noqa: E402
os.environ["PATH"] = extend_path()       # ~/.local/bin etc. (core.extend_path)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if any(a not in ("--dry-run", "--yes") for a in argv):
        print(__doc__, file=sys.stderr)
        return 2
    interactive = sys.stdin.isatty() and "--yes" not in argv
    print("omac-herdr cleanup: checking (helper worktrees are checked inside the sandbox) …\n", flush=True)
    items = cleanup.plan()
    visible = [i for i in items if i.action != "prune"]
    if not visible:
        print("Nothing to clean up.")
    for item in visible:
        verb = {"delete": "delete", "remove": "remove", "ask": "ASK   ", "report": "note  "}[item.action]
        print(f"  {verb}  {item.kind}: {item.detail}" + (f"\n          {item.target}" if item.kind == "worktree" else ""))
        for change in item.data.get("changes", [])[:10] if item.action == "ask" else []:
            print(f"            {change}")
    if "--dry-run" in argv or not visible:
        return _pause(interactive)
    if interactive and input("\nClean up now? [y/N] ").strip().lower() not in ("y", "yes"):
        print("Nothing changed.")
        return _pause(interactive)

    def confirm(item: cleanup.Item) -> bool:
        if not interactive:
            return False
        answer = input(f"\nDiscard the uncommitted changes in {item.target}? [y/N] ")
        return answer.strip().lower() in ("y", "yes")
    print()
    done = cleanup.apply(items, confirm, log=lambda m: print(f"  {m}"))
    print(f"\nDone: {done} item(s) cleaned.")
    return _pause(interactive)


def _pause(interactive: bool) -> int:
    if interactive:
        input("\nPress Enter to close.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
