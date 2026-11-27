"""Health checks for omac-herdr (SPEC §4.5). Each check returns a Check; nothing here
changes the system. The sandbox probes run `omac sandbox run` in an empty temp workdir
to verify the security invariants on this machine (S1, S3)."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from . import core
from .herdr import Herdr, HerdrError

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"
MIN_HERDR = (0, 9, 5)
MIN_OMAC = (0, 14, 0)


@dataclass
class Check:
    status: str
    name: str
    detail: str = ""
    fix: str = ""


def version_tuple(text: str) -> Optional[Tuple[int, ...]]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in match.groups()) if match else None


def run(argv: List[str], timeout: float = 20, cwd: Optional[str] = None) -> Tuple[int, str]:
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return out.returncode, (out.stdout + out.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)


def tree_hash(root: Path) -> Optional[str]:
    if not root.is_dir():
        return None
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        digest.update(str(path.relative_to(root)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


# ---------------------------------------------------------------- checks
def check_python() -> Check:
    v = sys.version_info
    if v < (3, 9):
        return Check(FAIL, "Python", f"{v.major}.{v.minor} is too old", "install Python 3.9 or newer")
    return Check(OK, "Python", f"{v.major}.{v.minor}.{v.micro}")


def check_herdr() -> Check:
    binary = os.environ.get("HERDR_BIN_PATH") or shutil.which("herdr") or "herdr"
    _, out = run([binary, "--version"])
    version = version_tuple(out)
    if version is None:
        return Check(FAIL, "herdr", f"cannot read version ({out[:80]})")
    if version < MIN_HERDR:
        return Check(FAIL, "herdr", out, "herdr update")
    try:
        Herdr(timeout=2).call("ping")
    except HerdrError as exc:
        return Check(WARN, "herdr", f"{out}; socket: {exc.code}", "run the doctor from inside herdr")
    return Check(OK, "herdr", out)


def check_omac() -> Check:
    if not shutil.which("omac"):
        return Check(FAIL, "omac", "not on PATH", "install omac (oh-my-agentic-coder)")
    _, out = run(["omac", "version"])
    version = version_tuple(out)
    if version is None or "dev" in out:
        return Check(WARN, "omac", f"{out} (development build: version not checked)")
    if version < MIN_OMAC:
        return Check(FAIL, "omac", out, "omac update")
    return Check(OK, "omac", out)


def check_config() -> Check:
    try:
        cfg = core.load_config()
    except ValueError as exc:
        return Check(FAIL, "config", str(exc), f"fix {core.config_dir() / 'config.json'}")
    mode = core.effective_relay_mode(str(cfg["relay"]))
    return Check(OK, "config", f"harness={cfg['default_harness']} relay={mode} placement={cfg['placement']}")


def check_placement() -> Check:
    root = core.plugin_root()
    problem = core.relay_placement_problem(Path("/nonexistent-workdir"), root)
    if problem:
        return Check(FAIL, "plugin location", problem, "install or link the plugin from a non-temp directory")
    return Check(OK, "plugin location", str(root),
                 "never start agents in this directory or a parent of it (the launcher refuses)")


def sandbox_probe(script: str) -> Tuple[int, str]:
    with tempfile.TemporaryDirectory(prefix="omac-herdr-doctor-") as work:
        return run(["omac", "sandbox", "run", "--", "sh", "-c", script], timeout=60, cwd=work)


def check_sandbox_isolation() -> List[Check]:
    """Verify S1 and S3 on this machine with omac's own sandbox."""
    if not shutil.which("omac"):
        return [Check(WARN, "sandbox probes", "skipped: omac not on PATH")]
    targets = {"plugin": core.plugin_root(), "plugin state": core.state_dir(), "skill": core.skill_dir()}
    lines = []
    for label, path in targets.items():
        lines.append(f'if touch "{path}/.omac-herdr-probe" 2>/dev/null; then rm -f "{path}/.omac-herdr-probe"; '
                     f'echo "WRITABLE {label}"; fi')
    socket_path = os.environ.get("HERDR_SOCKET_PATH", "")
    lines.append('env | grep -q "^HERDR_" && echo "HERDR_ENV_VISIBLE"')
    if socket_path:
        lines.append(f'curl -s -m 2 --unix-socket "{socket_path}" http://herdr/ >/dev/null 2>&1; '
                     f'[ $? -ne 7 ] && echo "SOCKET_REACHABLE"')
    code, out = sandbox_probe("; ".join(lines) + "; true")
    if code != 0:
        return [Check(WARN, "sandbox probes", f"omac sandbox run failed: {out[-200:]}")]
    checks = []
    writable = [l.split(" ", 1)[1] for l in out.splitlines() if l.startswith("WRITABLE ")]
    checks.append(Check(FAIL, "sandbox cannot write our files", "writable: " + ", ".join(writable),
                        "move the plugin/skill out of any sandbox-writable path") if writable
                  else Check(OK, "sandbox cannot write our files", "plugin, state dir and skill are read-only"))
    leaked = "HERDR_ENV_VISIBLE" in out or "SOCKET_REACHABLE" in out
    checks.append(Check(FAIL, "sandbox cannot reach herdr", "HERDR_* env or herdr socket visible in the sandbox",
                        "remove herdr paths/vars from your omac sandbox grants (allow_vars, allow_unix_dir)")
                  if leaked else Check(OK, "sandbox cannot reach herdr", "no HERDR_* env, socket not connectable"))
    return checks


def check_skill() -> List[Check]:
    target, source = core.skill_dir(), core.plugin_root() / "skill" / core.SKILL_NAME
    if not core.skill_installed(target):
        return [Check(WARN, "herdr-bridge skill", "not installed: restore/resume is off",
                      "herdr plugin action invoke omac-herdr.install-skill")]
    checks = []
    if tree_hash(target) != tree_hash(source):
        checks.append(Check(WARN, "herdr-bridge skill", f"{target} differs from this plugin version",
                            "herdr plugin action invoke omac-herdr.install-skill"))
    else:
        checks.append(Check(OK, "herdr-bridge skill", f"installed at {target}"))
    _, out = run(["omac", "list"]) if shutil.which("omac") else (1, "")
    row = next((l for l in out.splitlines() if l.split()[:1] == [core.SKILL_NAME]), "")
    if not row:
        checks.append(Check(WARN, "herdr-bridge registration", "not registered with omac",
                            f"omac register {core.SKILL_NAME} --global"))
    elif "global" not in row:
        checks.append(Check(WARN, "herdr-bridge registration", row, f"omac register {core.SKILL_NAME} --global"))
    else:
        checks.append(Check(OK, "herdr-bridge registration", "registered globally"))
    if shutil.which("opencode"):
        hook = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode" / "plugins" / \
            "omac-herdr-bridge.js"
        same = hook.is_file() and hook.read_bytes() == (source / "hooks" / "opencode-herdr-bridge.js").read_bytes()
        checks.append(Check(OK if same else WARN, "OpenCode hook", str(hook) if same else "missing or outdated",
                            "" if same else "herdr plugin action invoke omac-herdr.install-skill"))
    return checks


def check_restore_settings() -> List[Check]:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "herdr" / "config.toml"
    text = config.read_text() if config.is_file() else ""
    off = re.search(r"^\s*resume_agents_on_restore\s*=\s*false", text, re.M)
    checks = [Check(INFO, "herdr restore", "agent resume on restore is off" if off else
                    "agent resume on restore is on (default)")]
    claude_settings = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
    if claude_settings.is_file() and "herdr-agent-state" in claude_settings.read_text(errors="ignore") and not off:
        checks.append(Check(INFO, "herdr's own Claude integration",
                            "installed: Claude panes you start *without* omac resume without omac, as before. "
                            "Panes started through omac-herdr always resume inside omac."))
    return checks


def check_display() -> Optional[Check]:
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return Check(WARN, "skill approvals (Linux, no display)",
                     "omac only asks skill-route approvals with a display; without one they are denied. "
                     "Network decisions are relayed to herdr regardless.")
    return None


def run_all() -> List[Check]:
    checks: List[Check] = [check_python(), check_herdr(), check_omac(), check_config(), check_placement()]
    groups: List[Callable[[], object]] = [check_sandbox_isolation, check_skill, check_restore_settings]
    for group in groups:
        result = group()
        checks.extend(result if isinstance(result, list) else [result])
    display = check_display()
    if display:
        checks.append(display)
    return checks
