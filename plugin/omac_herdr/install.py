"""Installation steps shared by the herdr TUI action and the Herdr Core installer.

Nothing here runs `omac register`: callers do that visibly, so the user sees
what omac registers and answers any prompt themselves.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional

from . import core

CORE_MODS = ("omac-herdr",)
WRAPPER_MARK = "# installed by omac-herdr"
# Palette entries and programs.json run this on whichever machine the space belongs to (this
# computer, WSL, an SSH server). Plain `sh -c` keeps the app's / core's environment (a login
# /bin/sh on macOS wouldn't read ~/.zprofile, where Homebrew's PATH usually lives); the
# wrapper adds the usual install dirs to PATH itself.
PORTABLE = '"$HOME/.local/bin/omac-herdr" {}'


def portable_argv(*args: str) -> List[str]:
    return ["sh", "-c", PORTABLE.format(" ".join(args))]


def wrapper_text(root: Optional[Path] = None) -> str:
    root = root or core.plugin_root()
    if any(c in str(root) for c in '"\\$`\n'):
        raise ValueError(f"unsupported character in path: {root}")
    return f"""#!/bin/sh
{WRAPPER_MARK} ({root}); re-run its installer after moving the checkout.
ROOT="{root}"
PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; export PATH
case "$1" in
  start|resume) exec python3 "$ROOT/plugin/launch.py" "$@" ;;
  doctor) shift; exec python3 "$ROOT/plugin/doctor.py" "$@" ;;
  cleanup) shift; exec python3 "$ROOT/plugin/cleanup.py" "$@" ;;
  setup) shift; exec python3 "$ROOT/plugin/setup.py" "$@" ;;
  install) shift; exec python3 "$ROOT/plugin/install_core.py" "$@" ;;
  *) echo "usage: omac-herdr start <claude-code|opencode> [--workdir DIR] [--profile P] [--model ID] [--effort LEVEL] [--sandbox-profile NAME] | resume --last | doctor | cleanup | setup | install [--app|--agent]" >&2; exit 2 ;;
esac
"""


def install_wrapper(bin_dir: Optional[Path] = None) -> List[str]:
    """~/.local/bin/omac-herdr (not writable from the sandbox, verified). Never overwrites a
    file we didn't install."""
    bin_dir = bin_dir or Path.home() / ".local" / "bin"
    target = bin_dir / "omac-herdr"
    if target.exists() and WRAPPER_MARK not in target.read_text(encoding="utf-8", errors="ignore"):
        raise RuntimeError(f"{target} exists and wasn't installed by omac-herdr; not overwriting it")
    bin_dir.mkdir(parents=True, exist_ok=True)
    target.write_text(wrapper_text(), encoding="utf-8")
    target.chmod(0o755)
    notes = [f"command installed: {target}"]
    if str(bin_dir) not in os.environ.get("PATH", "").split(os.pathsep):
        notes.append(f"note: {bin_dir} is not on PATH in this shell (palette entries use the full path)")
    return notes


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def skill_harnesses() -> List[str]:
    """Harnesses to install the skill for: those present on this machine (Claude Code at least)."""
    found = [h for h, binary, home in (("claude-code", "claude", Path.home() / ".claude"),
                                       ("opencode", "opencode", config_home() / "opencode"))
             if shutil.which(binary) or home.is_dir()]
    return found or ["claude-code"]


def remove_legacy_skill() -> List[str]:
    """Deregister and remove earlier copies (the skill was called herdr-bridge), only if they are
    ours: two registered copies would start two sidecars with the same mount."""
    notes = []
    for legacy, flag in core.legacy_skill_dirs():
        meta = legacy / "omac.yaml"
        if not meta.is_file() or "author: omac-herdr" not in meta.read_text(encoding="utf-8", errors="ignore"):
            continue
        if shutil.which("omac"):
            argv = ["omac", "deregister", core.OLD_SKILL_NAME, "--global", "--yes"] + (["--harness", flag] if flag else [])
            subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        shutil.rmtree(legacy)
        notes.append(f"removed the old skill copy {legacy}")
    return notes


def install_skill(harnesses: Optional[List[str]] = None) -> List[str]:
    """Copy the omac-herdr skill where each harness's own loader finds it (so the agent sees
    SKILL.md), and the OpenCode hook. The sidecar never runs from these copies: omac runs a
    snapshot taken at `omac register` (~/.config/omac/skills-v2), so an agent editing them
    can't change host code; omac reports the drift instead."""
    source = core.plugin_root() / "skill" / core.SKILL_NAME
    notes = remove_legacy_skill()
    for harness in harnesses or skill_harnesses():
        target = core.skill_dir(harness)
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
        notes.append(f"skill copied to {target}")
    return notes + install_opencode_hook()


def opencode_hook_path() -> Path:
    return config_home() / "opencode" / "plugins" / "omac-herdr-bridge.js"


def install_opencode_hook() -> List[str]:
    """OpenCode reports its session through this plugin (Claude Code's hook is passed inline)."""
    target = opencode_hook_path()
    if not (shutil.which("opencode") or target.parent.parent.is_dir()):
        return []
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(core.plugin_root() / "skill" / core.SKILL_NAME / "hooks" / "opencode-herdr-bridge.js", target)
    return [f"OpenCode hook installed in {target.parent}"]


def uninstall(with_skill: bool = False) -> List[str]:
    """Undo the installer: the command, the OpenCode hook, the Herdr app mod and our programs.json
    entries; with_skill also the skill copies (deregistered). Only what we installed."""
    notes = []
    wrapper = Path.home() / ".local" / "bin" / "omac-herdr"
    if wrapper.is_file() and WRAPPER_MARK in wrapper.read_text(encoding="utf-8", errors="ignore"):
        wrapper.unlink()
        notes.append(f"removed {wrapper}")
    hook = opencode_hook_path()
    if hook.is_file():
        hook.unlink()
        notes.append(f"removed {hook}")
    for name in CORE_MODS:
        mod = herdr_app_home() / "mods" / name
        if (mod / "mod.json").is_file():
            shutil.rmtree(mod)
            notes.append(f"removed {mod}")
    programs = herdr_app_home() / "programs.json"
    if programs.is_file():
        try:
            data = json.loads(programs.read_text(encoding="utf-8"))
            ours = [k for k in program_entries() if k in (data.get("programs") or {})]
            for key in ours:
                del data["programs"][key]
            if ours:
                programs.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                notes.append(f"removed our entries from {programs}")
        except (ValueError, AttributeError, TypeError):
            notes.append(f"left {programs} alone (not valid JSON)")
    if with_skill:
        for harness in core.OMAC_HARNESS_FLAG:
            target = core.skill_dir(harness)
            meta = target / "omac.yaml"
            if meta.is_file() and "author: omac-herdr" in meta.read_text(encoding="utf-8", errors="ignore"):
                if shutil.which("omac"):
                    subprocess.run(["omac", "deregister", core.SKILL_NAME, "--global", "--yes", "--harness",
                                    core.OMAC_HARNESS_FLAG[harness]], stdin=subprocess.DEVNULL,
                                   capture_output=True, timeout=60)
                shutil.rmtree(target)
                notes.append(f"removed {target}")
    return notes


def register_argvs(harnesses: Optional[List[str]] = None) -> List[List[str]]:
    """`omac register` for each harness's copy (run visibly, so the user sees what omac registers)."""
    return [["omac", "register", core.SKILL_NAME, "--global", "--harness", core.OMAC_HARNESS_FLAG[h], "--force"]
            for h in harnesses or skill_harnesses()]


def herdr_app_home() -> Path:
    return Path(os.environ.get("HERDR_APP_HOME") or config_home() / "herdr-app")


def render_mod(name: str, root: Optional[Path] = None, state: Optional[Path] = None) -> dict:
    """Return {filename: text} for a Core mod with the install paths (`root`, `state`) filled in."""
    # Forward slashes on every platform: the app's file functions take C:/Users/... on Windows,
    # and a backslash would be an escape inside the JavaScript/JSON strings these paths land in.
    root_s = (root or core.plugin_root()).as_posix()
    state_s = (state or core.core_state_dir()).as_posix()
    for path in (root_s, state_s):
        if any(c in path for c in '"\\\n'):
            raise ValueError(f"unsupported character in path: {path}")
    files = {}
    for src in sorted((core.plugin_root() / "mod" / name).iterdir()):   # sources: always this checkout
        if src.is_dir():
            continue
        text = src.read_text(encoding="utf-8").replace("@ROOT@", root_s).replace("@STATE_DIR@", state_s)
        files[src.name[: -len(".template")] if src.name.endswith(".template") else src.name] = text
    if "mod.json" in files:
        json.loads(files["mod.json"])            # never install a broken manifest
    return files


def program_entries(root: Optional[Path] = None) -> dict:
    """programs.json entries for the sandboxed agents: their own name and "behind bars"
    icon (matched on the app name the pty proxy reports), plus `run` so they appear in the
    app's own new-agent menu."""
    entries = {}
    for harness, (name, icon) in {"claude-code": ("Claude Code (omac)", "claude-omac.svg"),
                                  "opencode": ("OpenCode (omac)", "opencode-omac.svg")}.items():
        app = core.SANDBOXED_APPS[harness]
        entries[app] = {"name": name, "icon": f"mods/omac-herdr/{icon}", "tint": False,
                        "match": [app], "run": portable_argv("start", harness)}
    return entries


def install_programs(app_home: Optional[Path] = None) -> List[str]:
    """Merge our entries into programs.json, keeping everything else the user has there."""
    path = (app_home or herdr_app_home()) / "programs.json"
    data = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise RuntimeError(f"{path} is not valid JSON ({exc}); fix it and run the installer again")
        if not isinstance(data, dict):
            raise RuntimeError(f"{path}: expected a JSON object")
    programs = data.setdefault("programs", {})
    if not isinstance(programs, dict):
        raise RuntimeError(f"{path}: \"programs\" must be an object")
    programs.update(program_entries())
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    error = path.with_suffix(".error")
    note = f"programs updated: {path}"
    if error.is_file():
        note += " (the app reports: " + error.read_text(encoding="utf-8").strip() + ")"
    return [note]


def install_core_mods(app_home: Optional[Path] = None) -> List[str]:
    """Write the Herdr app mods (palette entries + decision dialog) and check them."""
    mods = (app_home or herdr_app_home()) / "mods"
    notes = []
    for name in CORE_MODS:
        target = mods / name
        target.mkdir(parents=True, exist_ok=True)
        for filename, text in render_mod(name).items():
            (target / filename).write_text(text, encoding="utf-8")
        notes.append(f"mod installed: {target}")
        if shutil.which("herdr-app"):
            out = subprocess.run(["herdr-app", "check", str(target)], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=60)
            text = (out.stdout + out.stderr).strip()
            if out.returncode != 0 and "headless" in text:
                # e.g. installing over SSH on Windows: no desktop session to load the mod in
                notes.append(f"herdr-app check skipped (no desktop session here): run "
                             f"`herdr-app check {target}` in a desktop terminal to verify")
                continue
            notes.append(text or f"herdr-app check {name}: exit {out.returncode}")
            if out.returncode != 0:
                raise RuntimeError(f"herdr-app check failed for {name}: {text}")
    return notes
