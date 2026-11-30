"""omac-herdr setup: everything in one go, in a terminal you watch.

  python3 setup.py           (the herdr "omac: set up" action opens it in a new tab)

1. omac: if it is missing, offers to install it the documented way (Homebrew on macOS; on
   Debian/Ubuntu/WSL the latest .deb, checked against the release's checksums, with sudo).
2. checks that omac's sandbox starts on this machine.
3. the rest, as `install_core.py`: the omac-herdr skill (+ OpenCode hook) registered with omac,
   the `omac-herdr` command, and the Herdr app part when the app is here.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))

import install_core  # noqa: E402
from omac_herdr import omacinstall  # noqa: E402

from omac_herdr.core import extend_path  # noqa: E402
os.environ["PATH"] = extend_path()       # ~/.local/bin etc. (core.extend_path)


def ask(question: str) -> bool:
    if not sys.stdin.isatty():
        return False
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def main() -> int:
    print("omac-herdr setup\n")
    if shutil.which("omac"):
        print(f"omac-herdr: omac is installed ({shutil.which('omac')})")
    else:
        print("omac-herdr: omac (the sandbox) is not installed. omac-herdr needs it.")
        how = omacinstall.kind()
        plan = {"brew": "with Homebrew: brew tap TNG-release/tap; brew install oh-my-agentic-coder",
                "deb": "the latest release's .deb (checksum-verified), with sudo apt-get/dpkg"}.get(how)
        if plan is None or not ask(f"Install omac now ({plan})?"):
            print(f"\nInstall omac, then run this again: {omacinstall.DOCS}")
            return _close(1)
        if not omacinstall.install() or not shutil.which("omac"):
            return _close(1)
    ok, detail = omacinstall.sandbox_works()
    if not ok:
        print(f"\nomac-herdr: omac's sandbox doesn't start here:\n  {detail}")
        print(f"On Ubuntu 23.10+ bubblewrap may need an AppArmor exception: see {omacinstall.DOCS}")
        return _close(1)
    print("omac-herdr: omac's sandbox works\n")
    code = install_core.main([])
    print("\nomac-herdr: setup " + ("done. Check everything with the doctor." if code == 0 else "failed (see above)."))
    return _close(code)


def _close(code: int) -> int:
    if sys.stdin.isatty():
        input("\nPress Enter to close.")
    return code


if __name__ == "__main__":
    sys.exit(main())
