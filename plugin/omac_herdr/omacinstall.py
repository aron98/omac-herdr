"""Installing omac itself, the documented way (omac docs/getting-started/quick-start.md).

Only ever run in a terminal the user watches (setup.py asks first): it uses Homebrew on macOS
and `sudo dpkg -i` on Debian/Ubuntu (incl. WSL). The .deb is checked against the release's
checksums.txt before it is installed.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional

REPO = "TNG/oh-my-agentic-coder"
DOCS = f"https://github.com/{REPO}/blob/main/docs/getting-started/quick-start.md"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
# bubblewrap: the sandbox; libsecret: omac's secret store; jq: omac's helper scripts. zenity is
# not needed for omac-herdr (decisions appear in herdr), so servers don't pull in GTK.
APT_PACKAGES = ["bubblewrap", "libsecret-1-0", "jq"]


def kind(system: Optional[str] = None, which: Callable[[str], Optional[str]] = shutil.which) -> str:
    system = system or sys.platform
    if system == "darwin":
        return "brew" if which("brew") else "manual"
    if system.startswith("linux") and which("dpkg") and which("apt-get"):
        return "deb"
    return "manual"


def brew_steps() -> List[List[str]]:
    return [["brew", "tap", "TNG-release/tap"], ["brew", "trust", "tng-release/tap"],
            ["brew", "install", "oh-my-agentic-coder"]]


def deb_arch(machine: Optional[str] = None) -> Optional[str]:
    machine = (machine or platform.machine()).lower()
    return {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}.get(machine)


def deb_asset(assets: List[Dict[str, str]], version: str, arch: str) -> "tuple[Optional[str], Optional[str]]":
    """(.deb url, checksums.txt url) from the release's assets."""
    name = f"oh-my-agentic-coder_{version}_linux_{arch}.deb"
    by_name = {a.get("name"): a.get("browser_download_url") for a in assets}
    return by_name.get(name), by_name.get("checksums.txt")


def expected_sha256(checksums: str, filename: str) -> Optional[str]:
    for line in checksums.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == filename and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            return parts[0]
    return None


def _get(url: str, timeout: float = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "omac-herdr-setup",
                                                "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:    # noqa: S310 (https only, fixed host)
        return resp.read()


def install_deb(run: Callable[[List[str]], int] = subprocess.call, log=print) -> bool:
    arch = deb_arch()
    if arch is None:
        log(f"omac-herdr: no omac package for {platform.machine()}; see {DOCS}")
        return False
    release = json.loads(_get(API))
    version = str(release.get("tag_name", "")).lstrip("v")
    deb_url, sums_url = deb_asset(release.get("assets") or [], version, arch)
    if not (version and deb_url and sums_url):
        log(f"omac-herdr: the latest omac release has no .deb for {arch}; see {DOCS}")
        return False
    filename = f"oh-my-agentic-coder_{version}_linux_{arch}.deb"     # the asset's name in checksums.txt
    log(f"omac-herdr: downloading omac {version} ({filename}) and its checksums …")
    data, sums = _get(deb_url, timeout=300), _get(sums_url).decode()
    want = expected_sha256(sums, filename)
    got = hashlib.sha256(data).hexdigest()
    if want is None or got != want:
        log(f"omac-herdr: checksum mismatch for {filename} (expected {want}, got {got}); not installing")
        return False
    log(f"omac-herdr: sha256 ok ({got[:16]}…)")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / filename
        path.write_bytes(data)
        os.chmod(tmp, 0o755)
        os.chmod(path, 0o644)
        steps = [["sudo", "apt-get", "install", "-y", *APT_PACKAGES], ["sudo", "dpkg", "-i", str(path)]]
        for step in steps:
            log("omac-herdr: $ " + " ".join(step))
            if run(step) != 0:
                log("omac-herdr: that failed; omac is not installed")
                return False
    return True


def install(log=print, run: Callable[[List[str]], int] = subprocess.call) -> bool:
    how = kind()
    if how == "brew":
        for step in brew_steps():
            log("omac-herdr: $ " + " ".join(step))
            if run(step) != 0:
                log("omac-herdr: that failed; omac is not installed")
                return False
        return True
    if how == "deb":
        return install_deb(run, log)
    log(f"omac-herdr: install omac yourself for this system: {DOCS}")
    return False


def sandbox_works() -> "tuple[bool, str]":
    """omac's sandbox actually starts (Ubuntu 23.10+ may block bubblewrap's user namespaces)."""
    try:
        with tempfile.TemporaryDirectory() as work:
            out = subprocess.run(["omac", "sandbox", "run", "--", "true"], cwd=work, capture_output=True,
                                 text=True, timeout=60)
        return out.returncode == 0, (out.stderr or out.stdout).strip()[-400:]
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
