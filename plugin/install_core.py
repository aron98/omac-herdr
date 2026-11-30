"""Install omac-herdr for Herdr Core + the Herdr app (Herdr Core has no plugin system).

  python3 plugin/install_core.py            # this machine: app part if the Herdr app is here, agent part
                                            # too (except on Windows: agents run inside WSL)
  python3 plugin/install_core.py --app      # only the app part (mod, programs.json)
  python3 plugin/install_core.py --agent    # only the agent part (command, skill, omac registration)
  python3 plugin/install_core.py --agent --no-skill   # ... without the skill (a package manager such as
                                            # the TNG installer copies and registers it)
  python3 plugin/install_core.py --uninstall [--with-skill]   # remove what this installed

App part (the machine running the Herdr app): the mod (command palette entries, decision
dialog) and programs.json entries with the sandbox icons.
Agent part (every machine agents run on: this computer, WSL, an SSH server added with
`hc machine add`): the `omac-herdr` command in ~/.local/bin, the omac-herdr omac skill,
the OpenCode hook, then `omac register omac-herdr --global --harness … --force` in this terminal so
you see what omac registers. Run it again after updating omac-herdr.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))

from omac_herdr import core, install  # noqa: E402

from omac_herdr.core import extend_path  # noqa: E402
os.environ["PATH"] = extend_path()       # ~/.local/bin etc. (core.extend_path)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    unknown = [a for a in argv if a not in ("--app", "--agent", "--no-skill", "--uninstall", "--with-skill")]
    if unknown:
        print(__doc__, file=sys.stderr)
        return 2
    if "--uninstall" in argv:
        for note in install.uninstall(with_skill="--with-skill" in argv) or ["nothing to remove"]:
            print(f"omac-herdr: {note}")
        return 0
    skill = "--no-skill" not in argv
    has_app = bool(shutil.which("herdr-app"))
    windows = os.name == "nt"          # the Herdr app on Windows; agents (and omac) run inside WSL
    app = "--app" in argv or (not argv and has_app)
    agent = "--agent" in argv or (not argv and not windows)
    problem = core.relay_placement_problem(Path("/nonexistent-workdir"))
    if problem:
        print(f"omac-herdr: {problem}", file=sys.stderr)
        return 2
    try:
        notes = []
        if app:
            notes += install.install_core_mods() + install.install_programs()
        if agent:
            notes += install.install_wrapper()
            notes += install.install_skill() if skill else install.remove_legacy_skill() + install.install_opencode_hook()
        for note in notes:
            print(f"omac-herdr: {note}")
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"omac-herdr: install failed: {exc}", file=sys.stderr)
        return 1
    if not agent or not skill:
        return 0
    if not shutil.which("omac"):
        print("omac-herdr: omac is not installed on this machine. Run `python3 "
              f"{core.plugin_root() / 'plugin' / 'setup.py'}` (it can install omac), then this again.", file=sys.stderr)
        return 1
    print("omac-herdr: registering the omac-herdr skill with omac …")
    code = 0
    for argv_ in install.register_argvs():
        print("omac-herdr: " + " ".join(argv_))
        code = code or subprocess.call(argv_)
    if code == 0:
        where = "the command palette (⌘⇧P / Ctrl+Shift+P): search \"omac\"" if app or has_app else \
            "the Herdr app on your computer: its omac palette entries now work in spaces on this machine"
        print(f"\nomac-herdr: done. Use {where}.")
    return code


if __name__ == "__main__":
    sys.exit(main())
