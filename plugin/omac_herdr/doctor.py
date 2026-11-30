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

from . import core, frontends, install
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


def meta_for_hash(text: str) -> str:
    """omac.yaml without what a package adds (author, its install_scripts block)."""
    out, skipping = [], False
    for line in text.splitlines():
        stripped = line.strip()
        if skipping and (not stripped or line.startswith("    ")):
            continue
        skipping = False
        if stripped.startswith("install_scripts:"):
            skipping = True
            continue
        if line.startswith("author:"):
            continue
        out.append(line.rstrip())
    return "\n".join(l for l in out if l.strip())


def skill_hash(root: Path) -> Optional[str]:
    """The files the skill ships (a package manager's copy may add install scripts, a README)."""
    if not root.is_dir():
        return None
    digest = hashlib.sha256()
    skill_md, meta = root / "SKILL.md", root / "omac.yaml"
    digest.update(skill_md.read_bytes() if skill_md.is_file() else b"-")
    digest.update(meta_for_hash(meta.read_text(encoding="utf-8")).encode() if meta.is_file() else b"-")
    for sub in ("scripts", "hooks"):
        digest.update((tree_hash(root / sub) or "-").encode())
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


def check_core() -> List[Check]:
    """Herdr Core + Herdr app front end."""
    checks = []
    _, out = run(["hc", "--version"]) if shutil.which("hc") else (1, "")
    checks.append(Check(OK if out else FAIL, "Herdr Core (hc)", out or "hc not on PATH"))
    wrapper = Path.home() / ".local" / "bin" / "omac-herdr"
    ok = wrapper.is_file() and install.WRAPPER_MARK in wrapper.read_text(errors="ignore")
    checks.append(Check(OK if ok else WARN, "omac-herdr command", str(wrapper) if ok else "missing",
                        "" if ok else "python3 " + str(core.plugin_root() / "plugin" / "install_core.py") + " --agent"))
    if not shutil.which("herdr-app"):
        checks.append(Check(INFO, "Herdr app", "not on this machine: an agent machine (WSL or SSH server). "
                            "Decisions open as a terminal in the agent's tab in the Herdr app."))
        return checks
    code, _ = run(["herdr-app", "status"])
    checks.append(Check(OK if code == 0 else WARN, "Herdr app", "window running" if code == 0 else
                        "window not running: decisions wait until it is open, then omac denies on timeout"))
    target = install.herdr_app_home() / "mods" / frontends.ASK_MOD
    try:
        expected = install.render_mod(frontends.ASK_MOD)
        same = target.is_dir() and all((target / f).is_file() and (target / f).read_text() == t
                                       for f, t in expected.items())
    except (OSError, ValueError) as exc:
        same, expected = False, {}
        checks.append(Check(WARN, "omac-herdr mod", str(exc)))
    checks.append(Check(OK if same else WARN, "omac-herdr mod", str(target) if same else "missing or outdated",
                        "" if same else "python3 " + str(core.plugin_root() / "plugin" / "install_core.py")))
    return checks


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
    mode = core.effective_relay_mode(str(cfg["relay"]), sys.platform, frontends.detect(os.environ))
    name, prof = core.profile(cfg)
    return Check(OK, "config", f"harness={cfg['default_harness']} relay={mode} placement={cfg['placement']} "
                 f"profile={name} (auto_approve={'on' if prof['auto_approve'] else 'off'}, "
                 f"helpers={prof['max_children']}, depth={prof['max_depth']})")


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
    targets = {"plugin": core.plugin_root(), "plugin state": core.state_dir(), "omac's skill snapshots": core.omac_snapshot_dir(),
               "Core state": core.core_state_dir(), "Herdr app mods": install.herdr_app_home() / "mods"}
    lines = []
    for label, path in targets.items():
        lines.append(f'if touch "{path}/.omac-herdr-probe" 2>/dev/null; then rm -f "{path}/.omac-herdr-probe"; '
                     f'echo "WRITABLE {label}"; fi')
    socket_path = os.environ.get("HERDR_SOCKET_PATH", "")
    lines.append('env | grep -q "^HERDR_\\|^HC_" && echo "HERDR_ENV_VISIBLE"')
    sockets = [socket_path, os.environ.get("HC_TERMINAL_SOCKET", ""),
               str(install.herdr_app_home() / "herdr-app.sock")]
    for sock in filter(None, sockets):
        if os.path.exists(sock):
            lines.append(f'curl -s -m 2 --unix-socket "{sock}" http://herdr/ >/dev/null 2>&1; '
                         f'[ $? -ne 7 ] && echo "SOCKET_REACHABLE"')
    lines.append(f'ls "{core.core_state_dir()}/requests" >/dev/null 2>&1 && echo "REQUESTS_READABLE"')
    code, out = sandbox_probe("; ".join(lines) + "; true")
    if code != 0:
        return [Check(WARN, "sandbox probes", f"omac sandbox run failed: {out[-200:]}")]
    checks = []
    writable = [l.split(" ", 1)[1] for l in out.splitlines() if l.startswith("WRITABLE ")]
    checks.append(Check(FAIL, "sandbox cannot write our files", "writable: " + ", ".join(writable),
                        "move the plugin/skill out of any sandbox-writable path") if writable
                  else Check(OK, "sandbox cannot write our files",
                                 "plugin, state dirs and omac's skill snapshots (what the sidecar runs) are read-only"))
    leaked = any(m in out for m in ("HERDR_ENV_VISIBLE", "SOCKET_REACHABLE", "REQUESTS_READABLE"))
    checks.append(Check(FAIL, "sandbox cannot reach herdr", "herdr/Herdr Core env, a socket or the decision requests "
                        "are visible in the sandbox",
                        "remove herdr paths/vars from your omac sandbox grants (allow_vars, allow_unix_dir)")
                  if leaked else Check(OK, "sandbox cannot reach herdr",
                                       "no HERDR_*/HC_* env, no socket connectable, decision requests unreadable"))
    return checks


def install_hint() -> str:
    if frontends.detect(os.environ) == frontends.CORE:
        return "python3 " + str(core.plugin_root() / "plugin" / "install_core.py")
    return "herdr plugin action invoke omac-herdr.install-skill"


def check_skill() -> List[Check]:
    source = core.plugin_root() / "skill" / core.SKILL_NAME
    checks = []
    old = [str(path) for path, _ in core.legacy_skill_dirs() if core.skill_installed(path)]
    if old:
        checks.append(Check(WARN, "omac-herdr skill", "old herdr-bridge copies: " + ", ".join(old), install_hint()))
    targets = [core.skill_dir(h) for h in install.skill_harnesses()]
    missing = [t for t in targets if not core.skill_installed(t)]
    if missing:
        return checks + [Check(WARN, "omac-herdr skill", "not installed in " + ", ".join(map(str, missing)) +
                               ": restore/resume and helper agents are off", install_hint())]
    stale = [t for t in targets if skill_hash(t) != skill_hash(source)]
    if stale:
        checks.append(Check(WARN, "omac-herdr skill", ", ".join(map(str, stale)) + " differ from this plugin "
                            "version (changed, or not updated)", install_hint()))
    else:
        checks.append(Check(OK, "omac-herdr skill", "installed in " + ", ".join(map(str, targets))))
    _, out = run(["omac", "list"]) if shutil.which("omac") else (1, "")
    row = next((l for l in out.splitlines() if l.split()[:1] == [core.SKILL_NAME]), "")
    if not row:
        checks.append(Check(WARN, "omac-herdr skill registration", "not registered with omac",
                            install_hint()))
    elif "global" not in row:
        checks.append(Check(WARN, "omac-herdr skill registration", row, install_hint()))
    else:
        checks.append(Check(OK, "omac-herdr skill registration", "registered globally"))
    if shutil.which("opencode"):
        hook = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode" / "plugins" / \
            "omac-herdr-bridge.js"
        same = hook.is_file() and hook.read_bytes() == (source / "hooks" / "opencode-herdr-bridge.js").read_bytes()
        checks.append(Check(OK if same else WARN, "OpenCode hook", str(hook) if same else "missing or outdated",
                            "" if same else install_hint()))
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
    try:
        mode = core.effective_relay_mode(str(core.load_config()["relay"]), sys.platform, frontends.detect(os.environ))
    except ValueError:
        mode = "relay"
    if mode == "relay":
        return None          # the launcher gives omac a placeholder display; approvals are relayed
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return Check(WARN, "skill approvals (Linux, no display)",
                     "omac only asks skill-route approvals with a display; without one they are denied. "
                     "Network decisions are relayed to herdr regardless.")
    return None


def check_cleanup() -> Check:
    from . import cleanup
    try:
        items = cleanup.plan(check_worktrees=False)       # no sandbox runs here; cleanup checks them
    except OSError as exc:
        return Check(INFO, "cleanup", f"could not check: {exc}")
    text = cleanup.summary(items)
    hint = "herdr plugin action invoke omac-herdr.cleanup" if frontends.detect(os.environ) != frontends.CORE \
        else "omac-herdr cleanup"
    return Check(INFO, "cleanup", f"{text}; to clean up: {hint}") if text else Check(OK, "cleanup", "nothing left behind")


def run_all() -> List[Check]:
    frontend = frontends.detect(os.environ)
    checks: List[Check] = [check_python()]
    if frontend == frontends.CORE:
        checks.extend(check_core())
    else:
        checks.append(check_herdr())
    checks += [check_omac(), check_config(), check_placement()]
    groups: List[Callable[[], object]] = [check_sandbox_isolation, check_skill]
    if frontend != frontends.CORE:
        groups.append(check_restore_settings)
    for group in groups:
        result = group()
        checks.extend(result if isinstance(result, list) else [result])
    display = check_display()
    if display:
        checks.append(display)
    checks.append(check_cleanup())
    return checks
