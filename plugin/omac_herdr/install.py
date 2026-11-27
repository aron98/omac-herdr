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


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def install_skill() -> List[str]:
    """Copy the herdr-bridge skill (read-only in the sandbox) and the OpenCode hook."""
    source = core.plugin_root() / "skill" / core.SKILL_NAME
    target = core.skill_dir()
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
    notes = [f"skill copied to {target}"]
    plugins = config_home() / "opencode" / "plugins"
    if shutil.which("opencode") or plugins.parent.is_dir():
        plugins.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / "hooks" / "opencode-herdr-bridge.js", plugins / "omac-herdr-bridge.js")
        notes.append(f"OpenCode hook installed in {plugins}")
    return notes


def herdr_app_home() -> Path:
    return Path(os.environ.get("HERDR_APP_HOME") or config_home() / "herdr-app")


def render_mod(name: str, root: Optional[Path] = None, state: Optional[Path] = None) -> dict:
    """Return {filename: text} for a Core mod with the install paths (`root`, `state`) filled in."""
    root = root or core.plugin_root()
    state = state or core.core_state_dir()
    for path in (root, state):
        if any(c in str(path) for c in '"\\\n'):
            raise ValueError(f"unsupported character in path: {path}")
    files = {}
    for src in sorted((core.plugin_root() / "mod" / name).iterdir()):   # sources: always this checkout
        if src.is_dir():
            continue
        text = src.read_text().replace("@ROOT@", str(root)).replace("@STATE_DIR@", str(state))
        files[src.name[: -len(".template")] if src.name.endswith(".template") else src.name] = text
    if "mod.json" in files:
        json.loads(files["mod.json"])            # never install a broken manifest
    return files


def program_entries(root: Optional[Path] = None) -> dict:
    """programs.json entries for the sandboxed agents: their own name and "behind bars"
    icon (matched on the app name the pty proxy reports), plus `run` so they appear in the
    app's own new-agent menu."""
    root = root or core.plugin_root()
    launcher = str(root / "plugin" / "launch.py")
    entries = {}
    for harness, (name, icon) in {"claude-code": ("Claude Code (omac)", "claude-omac.svg"),
                                  "opencode": ("OpenCode (omac)", "opencode-omac.svg")}.items():
        app = core.SANDBOXED_APPS[harness]
        entries[app] = {"name": name, "icon": f"mods/omac-herdr/{icon}", "tint": False,
                        "match": [app], "run": ["python3", launcher, "start", harness]}
    return entries


def install_programs(app_home: Optional[Path] = None) -> List[str]:
    """Merge our entries into programs.json, keeping everything else the user has there."""
    path = (app_home or herdr_app_home()) / "programs.json"
    data = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text())
        except ValueError as exc:
            raise RuntimeError(f"{path} is not valid JSON ({exc}); fix it and run the installer again")
        if not isinstance(data, dict):
            raise RuntimeError(f"{path}: expected a JSON object")
    programs = data.setdefault("programs", {})
    if not isinstance(programs, dict):
        raise RuntimeError(f"{path}: \"programs\" must be an object")
    programs.update(program_entries())
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)
    error = path.with_suffix(".error")
    return [f"programs updated: {path}" + (f" (the app reports: {error.read_text().strip()})" if error.is_file() else "")]


def install_core_mods(app_home: Optional[Path] = None) -> List[str]:
    """Write the Herdr app mods (palette entries + decision dialog) and check them."""
    mods = (app_home or herdr_app_home()) / "mods"
    notes = []
    for name in CORE_MODS:
        target = mods / name
        target.mkdir(parents=True, exist_ok=True)
        for filename, text in render_mod(name).items():
            (target / filename).write_text(text)
        notes.append(f"mod installed: {target}")
        if shutil.which("herdr-app"):
            out = subprocess.run(["herdr-app", "check", str(target)], capture_output=True, text=True, timeout=60)
            notes.append((out.stdout + out.stderr).strip() or f"herdr-app check {name}: exit {out.returncode}")
            if out.returncode != 0:
                raise RuntimeError(f"herdr-app check failed for {name}: {out.stdout}{out.stderr}")
    return notes
