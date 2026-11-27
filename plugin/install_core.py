"""Install omac-herdr for Herdr Core + the Herdr app (Herdr Core has no plugin system).

  python3 plugin/install_core.py

Installs the Herdr app mods (command palette entries and the decision dialog), the
herdr-bridge omac skill and the OpenCode hook, then runs `omac register herdr-bridge
--global --force` in this terminal so you see what omac registers. Run it again after
updating omac-herdr.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))

from omac_herdr import core, install  # noqa: E402


def main() -> int:
    problem = core.relay_placement_problem(Path("/nonexistent-workdir"))
    if problem:
        print(f"omac-herdr: {problem}", file=sys.stderr)
        return 2
    try:
        for note in install.install_core_mods() + install.install_programs() + install.install_skill():
            print(f"omac-herdr: {note}")
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"omac-herdr: install failed: {exc}", file=sys.stderr)
        return 1
    print("omac-herdr: registering the herdr-bridge skill with omac …")
    code = subprocess.call(["omac", "register", core.SKILL_NAME, "--global", "--force"])
    if code == 0:
        print("\nomac-herdr: done. In the Herdr app, open the command palette and search for \"omac\".")
    return code


if __name__ == "__main__":
    sys.exit(main())
