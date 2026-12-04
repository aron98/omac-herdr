"""Shared, side-effect-free rules: harnesses, validation, argv/env building, path checks.

Everything security-relevant that can be unit-tested lives here (SPEC §2).
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Mapping, Optional

PLUGIN_ID = "omac-herdr"
# One source for the sidecar's session reports and the relay's blocked flag. herdr drops a
# stored resume command when *another* source takes the pane (reconcile_reported_resume) and
# when the same source releases it (forget_reported_resume_of). Sharing the source keeps the
# command while the pane is blocked; the relay re-reports the session after releasing it.
SOURCE = "custom:omac-herdr"
SKILL_NAME = "omac-herdr"   # mount (and $OMAC_HERDR_BRIDGE_BASE) stays herdr-bridge
OLD_SKILL_NAME = "herdr-bridge"

# omac harness name -> herdr agent label + harness-native session id format.
HARNESSES: Dict[str, Dict[str, str]] = {
    "claude-code": {
        "agent": "claude",
        "session_re": r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    },
    "opencode": {"agent": "opencode", "session_re": r"ses_[A-Za-z0-9]{1,64}"},
}
HARNESS_ALIASES = {"claude": "claude-code", "cc": "claude-code"}

RELAY_MODES = ("auto", "relay", "observe", "native")
# Herdr Core: app names the agents report (OSC 7501) -> names for the sandboxed variants,
# mapped to the "behind bars" icons in programs.json (install.install_programs).
SANDBOXED_APPS = {"claude-code": "omac-claude-code", "opencode": "omac-opencode"}
PLACEMENTS = ("tab", "split")
DEFAULT_CONFIG = {"default_harness": "claude-code", "relay": "auto", "placement": "tab", "omac_args": [],
                  "core_icons": True, "default_profile": "default", "profiles": {}}
# Orchestration profiles (SPEC §4.6): limits for agents started under them and their children.
DEFAULT_PROFILE = {"max_children": 3, "max_depth": 1, "harnesses": ["claude-code", "opencode"],
                   "auto_approve": True}
# auto_approve: the harness's own permission prompts are skipped (omac's sandbox is the boundary;
# omac's prompts for network, protected files and skill routes are unaffected).
AUTO_APPROVE_ARGS = {"claude-code": ["--permission-mode", "bypassPermissions"], "opencode": ["--auto"]}
PROFILE_KEYS = {"max_children": (0, 10), "max_depth": (0, 3)}
NAME_RE = r"[a-z0-9][a-z0-9_-]{0,31}"
AGENT_ID_RE = r"[a-z0-9]{10}"
TASK_MAX = 4000
# Flags users may add to `omac start|continue` via config. Anything that weakens the
# sandbox (--no-sandbox, --sandbox, --open-port, --inner, ...) is deliberately absent.
OMAC_ARG_ALLOWLIST = {
    "--ephemeral-cache": None,
    "--cache-scope": ("global", "config", "workdir"),
}
# Extra harness arguments a user may pass with `start --harness-arg` (SPEC §4.1). An allowlist,
# not a denylist: only flags that choose the model, each with one value. Everything else is
# refused, in particular flags that change permissions, settings, hooks, tools, MCP servers,
# extra directories, the session or the working directory (Claude Code's --permission-mode,
# --settings, --add-dir, --mcp-config, --resume; OpenCode's --auto, positional <directory>,
# --server), and bare positional values (Claude Code's prompt, OpenCode's project directory).
# OpenCode: none. Its interactive command (v2.3.2) has no --model/-m (only `opencode run` and
# `opencode mini` do): it prints its usage and exits, so the agent and every resume would fail.
# Its config route (OPENCODE_CONFIG_CONTENT) is stripped by omac in the sandbox. Claude Code only for now.
HARNESS_ARG_ALLOWLIST: Dict[str, Dict[str, str]] = {
    "claude-code": {"--model": "model", "--fallback-model": "model", "--effort": "word"},
    "opencode": {},
}
HARNESS_ARG_VALUE_RE = {
    "model": r"[A-Za-z0-9][A-Za-z0-9._:/@#+\[\]-]{0,127}",   # opus, anthropic/claude-sonnet-4-5#high, x[1m]
    "word": r"[a-z][a-z0-9_-]{0,31}",
}
HARNESS_ARGS_MAX = 16
# herdr's rules for a reported resume_argv (src/agent_resume.rs).
RESUME_MAX_ELEMENTS = 64
RESUME_MAX_BYTES = 8192
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class ConfigError(ValueError):
    pass


# ---------------------------------------------------------------- PATH
def extend_path(path: Optional[str] = None) -> str:
    """PATH plus the usual user install dirs that exist but are missing (appended, so the user's
    order wins). Installers put omac, claude and opencode in ~/.local/bin, which many shells only
    add for login shells; `herdr --remote` starts its server (and so every pane) without one."""
    parts = [p for p in (path if path is not None else os.environ.get("PATH", "")).split(os.pathsep) if p]
    for extra in (str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin"):
        if extra not in parts and os.path.isdir(extra):
            parts.append(extra)
    return os.pathsep.join(parts)


# ---------------------------------------------------------------- harnesses
def normalize_harness(name: str) -> str:
    name = HARNESS_ALIASES.get(name, name)
    if name not in HARNESSES:
        raise ValueError(f"unsupported harness {name!r} (supported: {', '.join(HARNESSES)})")
    return name


def agent_label(harness: str) -> str:
    return HARNESSES[normalize_harness(harness)]["agent"]


def valid_session_id(harness: str, session_id: str) -> bool:
    pattern = HARNESSES[normalize_harness(harness)]["session_re"]
    return isinstance(session_id, str) and re.fullmatch(pattern, session_id) is not None


# ---------------------------------------------------------------- paths
def plugin_root() -> Path:
    return Path(__file__).resolve().parents[2]


def relay_dir() -> Path:
    return plugin_root() / "relay"


def launcher_path() -> Path:
    return plugin_root() / "plugin" / "launch.py"


def _xdg(var: str, default: str) -> Path:
    value = os.environ.get(var)
    return Path(value) if value else Path.home() / default


def state_dir() -> Path:
    """Plugin state dir. The relay runs under omac (not as a herdr plugin command),
    so it can't rely on HERDR_PLUGIN_STATE_DIR and derives herdr's default."""
    env = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    path = Path(env) if env else _xdg("XDG_STATE_HOME", ".local/state") / "herdr" / "plugins" / PLUGIN_ID
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def decision_pending() -> bool:
    """True while a relayed decision waits for the user. herdr 0.9.5 moves keyboard
    input away from an open popup when anything focuses a pane/tab via the API, so
    callers must not focus new panes while this is true (notes/findings.md)."""
    requests = state_dir() / "requests"
    return requests.is_dir() and any(p.suffix == ".json" and not p.name.startswith("observe-")
                                     for p in requests.iterdir())


def core_state_dir() -> Path:
    """State for the Herdr Core front end (requests, sessions). Not a herdr plugin dir:
    Herdr Core has no plugins. Must stay unreadable from the sandbox (verified)."""
    path = _xdg("XDG_STATE_HOME", ".local/state") / "omac-herdr"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def session_file(terminal: str) -> Optional[Path]:
    """Last session report for a terminal, written by the herdr-bridge sidecar into the
    plugin state dir (not writable from the sandbox). None for an unsafe terminal id."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", terminal or ""):
        return None
    return state_dir() / "sessions" / f"{terminal}.json"


def valid_session_report(params: object) -> bool:
    """Re-check a stored report before sending it again: our source, a supported
    harness, a valid id, and a resume command that is exactly our launcher."""
    if not isinstance(params, dict) or params.get("source") != SOURCE:
        return False
    harness = next((h for h, v in HARNESSES.items() if v["agent"] == params.get("agent")), None)
    if harness is None or not valid_session_id(harness, params.get("agent_session_id")):
        return False
    argv = params.get("resume_argv")
    if argv is None:
        return True
    return (isinstance(argv, list) and resume_argv_ok(argv) and argv[:5] == [
        "python3", str(launcher_path()), "resume", "--harness", harness]
        and argv[5:7] == ["--session", params["agent_session_id"]])


def config_dir() -> Path:
    env = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
    return Path(env) if env else _xdg("XDG_CONFIG_HOME", ".config") / "herdr" / "plugins" / "config" / PLUGIN_ID


# omac's --harness names for `omac register/deregister`.
OMAC_HARNESS_FLAG = {"claude-code": "claude", "opencode": "opencode"}


def skill_dir(harness: str = "claude-code", name: str = SKILL_NAME) -> Path:
    """Where the harness's own loader reads global skills, so the agent sees SKILL.md (omac
    registers one entry per harness; the sidecar always runs from omac's snapshot in
    ~/.config/omac/skills-v2, never from here)."""
    if normalize_harness(harness) == "claude-code":
        home = os.environ.get("CLAUDE_CONFIG_DIR")
        return (Path(home) if home else Path.home() / ".claude") / "skills" / name
    return _xdg("XDG_CONFIG_HOME", ".config") / "opencode" / "skills" / name


def legacy_skill_dirs() -> "List[tuple[Path, Optional[str]]]":
    """Earlier installs, as (folder, omac --harness flag or None): the skill was called
    herdr-bridge, first in omac's shared root (which Claude Code doesn't read), then per harness."""
    out: "List[tuple[Path, Optional[str]]]" = [
        (_xdg("XDG_CONFIG_HOME", ".config") / "agents" / "skills" / OLD_SKILL_NAME, None)]
    for harness, flag in OMAC_HARNESS_FLAG.items():
        out.append((skill_dir(harness, OLD_SKILL_NAME), flag))
    return out


def omac_snapshot_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "omac" / "skills-v2"


def is_within(child: Path, parent: Path) -> bool:
    child, parent = Path(os.path.realpath(child)), Path(os.path.realpath(parent))
    return child == parent or parent in child.parents


def relay_placement_problem(workdir: Path, root: Optional[Path] = None) -> Optional[str]:
    """S3: our executables must not be writable from the sandbox. The sandbox can
    write the workdir and temp dirs, so refuse when the plugin lives in either."""
    root = root or plugin_root()
    if is_within(root, workdir):
        return f"the omac-herdr plugin ({root}) is inside the workdir ({workdir}); a sandboxed agent could rewrite it"
    temp_roots = {tempfile.gettempdir(), "/tmp", "/private/tmp", "/var/tmp"}
    for temp in temp_roots:
        if os.path.isdir(temp) and is_within(root, Path(temp)):
            return f"the omac-herdr plugin ({root}) is inside a temp dir ({temp}) the sandbox can write"
    return None


# ---------------------------------------------------------------- config
def load_config(path: Optional[Path] = None) -> Dict[str, object]:
    path = path or config_dir() / "config.json"
    config = dict(DEFAULT_CONFIG)
    if path.is_file():
        try:
            user = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ConfigError(f"{path}: invalid JSON: {exc}") from exc
        if not isinstance(user, dict):
            raise ConfigError(f"{path}: expected a JSON object")
        unknown = set(user) - set(DEFAULT_CONFIG)
        if unknown:
            raise ConfigError(f"{path}: unknown keys: {', '.join(sorted(unknown))}")
        config.update(user)
    config["default_harness"] = normalize_harness(str(config["default_harness"]))
    if config["relay"] not in RELAY_MODES:
        raise ConfigError(f"relay must be one of {RELAY_MODES}")
    if config["placement"] not in PLACEMENTS:
        raise ConfigError(f"placement must be one of {PLACEMENTS}")
    config["omac_args"] = validate_omac_args(config["omac_args"])
    if not isinstance(config["core_icons"], bool):
        raise ConfigError("core_icons must be true or false")
    config["profiles"] = validate_profiles(config["profiles"])
    if config["default_profile"] not in config["profiles"]:
        raise ConfigError(f"default_profile {config['default_profile']!r} is not a profile "
                          f"(profiles: {', '.join(config['profiles'])})")
    return config


def validate_profiles(profiles: object) -> Dict[str, Dict[str, object]]:
    """{name: {max_children, max_depth, harnesses}}; missing keys take DEFAULT_PROFILE's value.
    A "default" profile always exists."""
    if not isinstance(profiles, dict):
        raise ConfigError("profiles must be an object")
    out = {"default": dict(DEFAULT_PROFILE)}
    for name, prof in profiles.items():
        if not isinstance(name, str) or not re.fullmatch(NAME_RE, name):
            raise ConfigError(f"profiles: invalid name {name!r} (lowercase letters, digits, - and _)")
        if not isinstance(prof, dict):
            raise ConfigError(f"profiles.{name}: expected an object")
        unknown = set(prof) - set(DEFAULT_PROFILE)
        if unknown:
            raise ConfigError(f"profiles.{name}: unknown keys: {', '.join(sorted(unknown))}")
        merged = {**DEFAULT_PROFILE, **prof}
        for key, (low, high) in PROFILE_KEYS.items():
            value = merged[key]
            if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
                raise ConfigError(f"profiles.{name}.{key} must be a whole number from {low} to {high}")
        if not isinstance(merged["auto_approve"], bool):
            raise ConfigError(f"profiles.{name}.auto_approve must be true or false")
        harnesses = merged["harnesses"]
        if not isinstance(harnesses, list) or not all(isinstance(h, str) for h in harnesses):
            raise ConfigError(f"profiles.{name}.harnesses must be a list of harness names")
        try:
            merged["harnesses"] = sorted({normalize_harness(h) for h in harnesses})
        except ValueError as exc:
            raise ConfigError(f"profiles.{name}.harnesses: {exc}") from exc
        out[name] = merged
    return out


def profile(config: Mapping[str, object], name: Optional[str] = None) -> "tuple[str, Dict[str, object]]":
    """(name, limits) of a profile; unknown names raise ConfigError (never fall back to looser limits)."""
    profiles = config["profiles"]
    name = name or str(config["default_profile"])
    if name not in profiles:   # type: ignore[operator]
        raise ConfigError(f"unknown profile {name!r} (profiles: {', '.join(profiles)})")  # type: ignore[arg-type]
    return name, profiles[name]   # type: ignore[index]


# ---------------------------------------------------------------- orchestration
def valid_agent_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(AGENT_ID_RE, value) is not None


def valid_branch(name: object) -> bool:
    """A conservative subset of git's ref rules: lowercase-ish words separated by / - _ .,
    no leading -, no .., no //, no .lock, at most 64 characters."""
    return (isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,63}", name) is not None
            and ".." not in name and "//" not in name and not name.endswith(("/", ".", ".lock"))
            and "/." not in name and "@{" not in name)


def branch_slug(branch: str) -> str:
    """herdr's folder name for a branch (src/worktree.rs branch_to_path_slug)."""
    slug = re.sub(r"[^a-z0-9]+", "-", branch.lower()).strip("-")
    return slug or "worktree"


def worktrees_root() -> Path:
    return Path.home() / ".herdr" / "worktrees"


def clean_task(task: object) -> Optional[str]:
    """The task text for a child: printable text (newlines and tabs allowed), at most TASK_MAX.
    It becomes one argv element of the harness, so it must not look like an option ("-…")."""
    if not isinstance(task, str):
        return None
    task = task.replace("\r\n", "\n").strip()
    if (not task or len(task) > TASK_MAX or task.startswith("-")
            or re.search(r"[\x00-\x08\x0b-\x1f\x7f]", task)):
        return None
    return task


def validate_omac_args(args: object) -> List[str]:
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ConfigError("omac_args must be a list of strings")
    out: List[str] = []
    for arg in args:
        flag, _, value = arg.partition("=")
        if flag not in OMAC_ARG_ALLOWLIST:
            raise ConfigError(f"omac_args: {flag!r} is not allowed (allowed: {', '.join(OMAC_ARG_ALLOWLIST)})")
        choices = OMAC_ARG_ALLOWLIST[flag]
        if choices is None and value:
            raise ConfigError(f"omac_args: {flag} takes no value")
        if choices is not None and value not in choices:
            raise ConfigError(f"omac_args: {flag} must be {flag}=<{'|'.join(choices)}>")
        out.append(arg)
    return out


def validate_harness_args(harness: str, args: object) -> List[str]:
    """`start --harness-arg` values, each one argv element of the harness (never a shell word).
    Allowed: the flags in HARNESS_ARG_ALLOWLIST, each at most once, with its value as the next
    element or as `--flag=value`. Raises ValueError for anything else (S2)."""
    harness = normalize_harness(harness)
    allowed = HARNESS_ARG_ALLOWLIST[harness]
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValueError("harness args must be a list of strings")
    if args and not allowed:
        raise ValueError(f"--harness-arg is Claude Code only for now: {harness}'s interactive interface "
                         "has no supported way to choose the model")
    if len(args) > HARNESS_ARGS_MAX:
        raise ValueError(f"at most {HARNESS_ARGS_MAX} --harness-arg values")
    out: List[str] = []
    seen = set()
    i = 0
    while i < len(args):
        arg = args[i]
        flag, eq, value = arg.partition("=")
        if flag not in allowed:
            kind = "value without a flag" if not arg.startswith("-") else "flag"
            raise ValueError(f"--harness-arg {arg!r}: {kind} not allowed for {harness} "
                             f"(allowed: {', '.join(allowed)}, each with one value)")
        if not eq:
            if i + 1 >= len(args):
                raise ValueError(f"--harness-arg {flag} needs a value (another --harness-arg)")
            i += 1
            value = args[i]
        if not re.fullmatch(HARNESS_ARG_VALUE_RE[allowed[flag]], value):
            raise ValueError(f"--harness-arg {flag}: invalid value {value!r}")
        name = "--model" if flag == "-m" else flag
        if name in seen:
            raise ValueError(f"--harness-arg {flag} given twice")
        seen.add(name)
        out += [flag, value]
        i += 1
    return out


def effective_relay_mode(mode: str, platform: str = sys.platform, frontend: Optional[str] = None) -> str:
    """auto = relay on every platform and front end: decisions appear in herdr / the Herdr
    app. On macOS that needs omac's AppleScript to parse; anything unexpected falls back to
    the native dialog (observe). `observe` keeps omac's native dialogs on purpose."""
    if mode != "auto":
        return mode
    return "relay"


# ---------------------------------------------------------------- launch
def omac_argv(command: str, harness: str, omac_args: List[str], session_id: Optional[str] = None,
              harness_args: Optional[List[str]] = None) -> List[str]:
    """argv for `omac start|continue`. Always names the harness: omac defaults to
    opencode, so `omac continue -s <claude-id>` would resume the wrong harness."""
    if command not in ("start", "continue"):
        raise ValueError(command)
    harness = normalize_harness(harness)
    argv = ["omac", command, harness, *validate_omac_args(omac_args)]
    if session_id is not None:
        if command != "continue" or not valid_session_id(harness, session_id):
            raise ValueError(f"invalid {harness} session id: {session_id!r}")
        argv += ["-s", session_id]
    if harness_args:
        argv += ["--", *harness_args]
    return argv


# Runs inside the sandbox (as a Claude SessionStart hook): posts Claude's hook JSON,
# which carries session_id, to the herdr-bridge sidecar through omac's facade.
# Never fails the hook; a no-op when the skill is not mounted.
# omac exposes the skill as OMAC_HERDR_BRIDGE_BASE (omac start) or, for a user-global
# skill in some modes, OMAC_G_HERDR_BRIDGE_BASE: accept either.
CLAUDE_SESSION_HOOK = (
    'b="${OMAC_HERDR_BRIDGE_BASE:-$OMAC_G_HERDR_BRIDGE_BASE}"; '
    '[ -n "$b" ] && curl -s -m 3 -o /dev/null '
    '-H "X-Omac-Facade-Token: $OMAC_FACADE_TOKEN" -H "Content-Type: application/json" '
    '--data-binary @- "$b/session"; exit 0'
)


def skill_installed(skill: Optional[Path] = None) -> bool:
    return ((skill or skill_dir()) / "omac.yaml").is_file()


def claude_settings() -> str:
    hook = {"type": "command", "command": CLAUDE_SESSION_HOOK, "timeout": 5}
    return json.dumps({"hooks": {"SessionStart": [{"hooks": [hook]}]}}, separators=(",", ":"))


def harness_args(harness: str, skill: Optional[Path] = None, task: Optional[str] = None,
                 auto_approve: bool = False, user_args: Optional[List[str]] = None) -> List[str]:
    """Extra harness args. Claude gets the session hook inline via --settings, so
    nothing is written to the agent-writable ~/.claude and the hook definition
    always comes from the host. OpenCode loads its hook as a plugin (SPEC §4.3).
    `user_args` (`start --harness-arg`) are validated again here.
    `task` (a child's first prompt, SPEC §4.6) is passed as one argv element, never
    typed into a terminal."""
    harness = normalize_harness(harness)
    args: List[str] = []
    if harness == "claude-code" and skill_installed(skill):
        args += ["--settings", claude_settings()]
    if auto_approve:
        args += AUTO_APPROVE_ARGS[harness]
    if user_args:
        args += validate_harness_args(harness, user_args)
    if task is not None:                 # last: Claude Code takes the prompt as its final argument
        args += ["--prompt", task] if harness == "opencode" else [task]
    return args


def launch_env(base: Mapping[str, str], harness: str, relay_mode: str,
               relay: Optional[Path] = None) -> Dict[str, str]:
    env = dict(base)
    harness = normalize_harness(harness)
    env["HERDR_AGENT"] = agent_label(harness)        # detection hint, read from the omac process environ
    env["OMAC_HERDR_HARNESS"] = harness              # for the herdr-bridge sidecar (env_passthrough)
    env["OMAC_HERDR_LAUNCHER"] = str(launcher_path())  # sidecar builds resume commands with it
    env["OMAC_HERDR_STATE_DIR"] = str(state_dir())     # sidecar stores its last report there (TUI)
    if relay_mode == "relay" and sys.platform.startswith("linux") and not (
            env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        # omac only asks skill-route approvals when it thinks a display exists
        # (netprompt hasDisplay: DISPLAY or WAYLAND_DISPLAY). Our zenity stand-in needs no
        # display, so give omac a placeholder. WAYLAND_DISPLAY, not DISPLAY: DISPLAY is on
        # omac's sandbox env allowlist and would reach the agent; WAYLAND_DISPLAY is not.
        env["WAYLAND_DISPLAY"] = "omac-herdr-relay"
    if relay_mode != "native":
        relay = relay or relay_dir()
        parts = [p for p in env.get("PATH", "").split(os.pathsep) if p and Path(p) != relay]
        env["PATH"] = os.pathsep.join([str(relay), *parts])
        env["OMAC_HERDR_RELAY"] = relay_mode
    else:
        env.pop("OMAC_HERDR_RELAY", None)
    return env


def resume_argv(harness: str, session_id: str, workdir: str) -> Optional[List[str]]:
    """Command herdr types into the restored pane's shell. Built from host values only.
    Returns None (no resume => pane restores as a shell) if herdr's rules can't be met."""
    harness = normalize_harness(harness)
    if not valid_session_id(harness, session_id):
        return None
    argv = ["python3", str(launcher_path()), "resume", "--harness", harness,
            "--session", session_id, "--workdir", workdir]
    return argv if resume_argv_ok(argv) else None


def resume_argv_ok(argv: List[str]) -> bool:
    if not argv or len(argv) > RESUME_MAX_ELEMENTS:
        return False
    if "/" in argv[0] or not argv[0]:
        return False
    if any("'" in a or _CONTROL.search(a) for a in argv):
        return False
    return sum(len(a.encode()) for a in argv) <= RESUME_MAX_BYTES
