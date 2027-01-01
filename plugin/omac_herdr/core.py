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
# `start --model ID` / `--effort LEVEL` (SPEC §4.1 step 5a). Each is one value checked against a
# strict pattern; it can never become a flag (the first character is a letter or digit) and never
# reaches a shell. Claude Code gets `--model ID --effort LEVEL` on its command line; OpenCode, whose
# interactive command has no model flag, gets them through the herdr-bridge sidecar and the
# OpenCode plugin (env OMAC_HERDR_MODEL / OMAC_HERDR_EFFORT, env_passthrough; spike S7).
# Keep in sync with skill/omac-herdr/scripts/sidecar.py and hooks/opencode-herdr-bridge.js.
MODEL_RE = r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,127}"        # opus, claude-opus-4-5, provider/model
VARIANT_RE = r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}"          # OpenCode's `provider/model#variant`
EFFORT_LEVELS = {
    "claude-code": ("low", "medium", "high", "xhigh", "max"),            # `claude --help` (2.1.332)
    # OpenCode: the model's variant (`#<level>`); the names OpenCode gives reasoning variants. A
    # level the chosen model has no variant for falls back to its default variant (checked, v2.3.2).
    "opencode": ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
}
# `start --sandbox-profile NAME` (SPEC §4.1 step 5b): omac's grants file
# <omac config dir>/sandbox-profiles/NAME.json, given to omac as `--profile NAME`. A plain file
# name, never a path or a flag. Not ours: `--profile` here is an orchestration profile.
SANDBOX_PROFILE_RE = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
LAUNCH_ENV = {"model": "OMAC_HERDR_MODEL", "effort": "OMAC_HERDR_EFFORT"}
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


def validate_model(harness: str, value: object) -> str:
    """`start --model`. Letters, digits and . _ - / : @ (first a letter or digit), at most 128
    characters, plus an optional `#variant` for OpenCode, which also needs `provider/model`.
    Raises ValueError (S2)."""
    harness = normalize_harness(harness)
    if not isinstance(value, str):
        raise ValueError("--model must be a string")
    base, hash_, variant = value.partition("#")
    if not re.fullmatch(MODEL_RE, base) or (hash_ and not re.fullmatch(VARIANT_RE, variant)):
        raise ValueError(f"--model {value!r}: use letters, digits and . _ - / : @ (starting with a "
                         "letter or digit, at most 128), with an optional #variant for OpenCode")
    if harness == "claude-code" and hash_:
        raise ValueError(f"--model {value!r}: Claude Code takes no #variant; use --effort")
    if harness == "opencode":
        provider, slash, model = base.partition("/")
        if not slash or not model or model.startswith("/"):
            raise ValueError(f"--model {value!r}: OpenCode needs provider/model (e.g. anthropic/claude-sonnet-4-5)")
    return value


def validate_effort(harness: str, value: object) -> str:
    """`start --effort`: one of EFFORT_LEVELS for the harness. Raises ValueError (S2)."""
    harness = normalize_harness(harness)
    levels = EFFORT_LEVELS[harness]
    if not isinstance(value, str) or value not in levels:
        raise ValueError(f"--effort {value!r}: {harness} accepts {', '.join(levels)}")
    return value


def validate_launch_options(harness: str, model: object = None, effort: object = None) -> Dict[str, Optional[str]]:
    """Both options together: {"model": ..., "effort": ...}, None where not given."""
    out = {"model": None if model is None else validate_model(harness, model),
           "effort": None if effort is None else validate_effort(harness, effort)}
    if out["effort"] and out["model"] and "#" in out["model"]:
        raise ValueError("give the effort either as --effort or as the model's #variant, not both")
    if out["effort"] and not out["model"] and normalize_harness(harness) == "opencode":
        raise ValueError("OpenCode: --effort needs --model (it picks that model's variant, provider/model#effort)")
    return out


def validate_sandbox_profile(value: object) -> str:
    """`start --sandbox-profile`: a plain file name without its .json. Names ending in .json
    (omac reads those as paths) or .pages (omac's learned decisions, NAME.pages.json) are
    refused, in any case, because file systems may ignore case. Raises ValueError (S2)."""
    if not isinstance(value, str) or not re.fullmatch(SANDBOX_PROFILE_RE, value):
        raise ValueError(f"--sandbox-profile {value!r}: use the name of a file in omac's sandbox-profiles "
                         "folder, without .json: letters, digits and . _ - (starting with a letter or "
                         "digit, at most 128)")
    if value.lower().endswith((".json", ".pages")):
        raise ValueError(f"--sandbox-profile {value!r}: give the name without .json or .pages")
    return value


def help_has_profile_option(text: str) -> bool:
    """True if `omac start|continue --help` lists omac's own `--profile NAME`. Go's flag package
    prints "  -profile string" (or the name quoted in the option's description) on a line of its
    own. Other options (`-sandbox string`), the indented descriptions, the usage line and a
    `-profile` switch without a value don't count."""
    return re.search(r"^ {2}--?profile \S.*$", text, re.MULTILINE) is not None


def effective_relay_mode(mode: str, platform: str = sys.platform, frontend: Optional[str] = None) -> str:
    """auto = relay on every platform and front end: decisions appear in herdr / the Herdr
    app. On macOS that needs omac's AppleScript to parse; anything unexpected falls back to
    the native dialog (observe). `observe` keeps omac's native dialogs on purpose."""
    if mode != "auto":
        return mode
    return "relay"


# ---------------------------------------------------------------- launch
def sandbox_run_argv(command: List[str], sandbox_profile: Optional[str] = None) -> List[str]:
    """argv that runs one of our own commands for an agent (git in a helper's worktree) in the
    same sandbox as that agent: what it runs can be code the agent wrote (git filters)."""
    chosen = [] if sandbox_profile is None else ["--profile", validate_sandbox_profile(sandbox_profile)]
    return ["omac", "sandbox", "run", *chosen, "--", *command]


def omac_argv(command: str, harness: str, omac_args: List[str], session_id: Optional[str] = None,
              harness_args: Optional[List[str]] = None, sandbox_profile: Optional[str] = None) -> List[str]:
    """argv for `omac start|continue`. Always names the harness: omac defaults to
    opencode, so `omac continue -s <claude-id>` would resume the wrong harness.
    `sandbox_profile` (`start --sandbox-profile`) is validated again here."""
    if command not in ("start", "continue"):
        raise ValueError(command)
    harness = normalize_harness(harness)
    argv = ["omac", command, harness, *validate_omac_args(omac_args)]
    if sandbox_profile is not None:
        argv += ["--profile", validate_sandbox_profile(sandbox_profile)]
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
                 auto_approve: bool = False, model: Optional[str] = None,
                 effort: Optional[str] = None) -> List[str]:
    """Extra harness args. Claude gets the session hook inline via --settings, so
    nothing is written to the agent-writable ~/.claude and the hook definition
    always comes from the host. OpenCode loads its hook as a plugin (SPEC §4.3).
    `model`/`effort` (`start --model/--effort`) are validated again here; only Claude Code
    takes them as flags (OpenCode gets them through launch_env and its plugin).
    `task` (a child's first prompt, SPEC §4.6) is passed as one argv element, never
    typed into a terminal."""
    harness = normalize_harness(harness)
    args: List[str] = []
    if harness == "claude-code" and skill_installed(skill):
        args += ["--settings", claude_settings()]
    if auto_approve:
        args += AUTO_APPROVE_ARGS[harness]
    chosen = validate_launch_options(harness, model, effort)
    if harness == "claude-code":
        for name in ("model", "effort"):
            if chosen[name]:
                args += [f"--{name}", chosen[name]]
    if task is not None:                 # last: Claude Code takes the prompt as its final argument
        args += ["--prompt", task] if harness == "opencode" else [task]
    return args


def launch_env(base: Mapping[str, str], harness: str, relay_mode: str,
               relay: Optional[Path] = None, model: Optional[str] = None,
               effort: Optional[str] = None) -> Dict[str, str]:
    env = dict(base)
    harness = normalize_harness(harness)
    # OpenCode's model/effort reach only the host-side sidecar (env_passthrough), which hands them
    # to the OpenCode plugin (spike S7). Never inherited from the caller's environment.
    chosen = validate_launch_options(harness, model, effort)
    for name, var in LAUNCH_ENV.items():
        env.pop(var, None)
        if harness == "opencode" and chosen[name]:
            env[var] = chosen[name]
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
