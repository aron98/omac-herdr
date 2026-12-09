"""Launch or resume an omac-sandboxed agent in the current herdr pane (SPEC §4.1, §4.4).

  python3 launch.py start  <harness> [--workdir DIR] [--profile NAME] [--model ID] [--effort LEVEL] [--dry-run]
  python3 launch.py start  <harness> --child ID      (a helper agent started by the orchestrator)
  python3 launch.py resume --harness H --session ID --workdir DIR [--agent-id ID] [--dry-run]

This is the single code path for start and resume, so a restored pane always
gets the same sandboxed setup (S2). It execs omac; omac's own messages
(e.g. "refusing to start") stay visible in the pane.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))

from omac_herdr import core  # noqa: E402
from omac_herdr import frontends, gitwt, registry  # noqa: E402
from omac_herdr.herdr import Herdr, HerdrError  # noqa: E402

from omac_herdr.core import extend_path  # noqa: E402
os.environ["PATH"] = extend_path()       # ~/.local/bin etc. (core.extend_path)


class Once(argparse.Action):
    """Store an option's value; giving the option twice is an error (not "the last one wins")."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            parser.error(f"{option_string} may be given only once")
        setattr(namespace, self.dest, values)


def parse(argv):
    # allow_abbrev=False: no prefix matching (`--mod opus` is an error, not --model).
    parser = argparse.ArgumentParser(prog="omac-herdr launch", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start", allow_abbrev=False)
    start.add_argument("harness", nargs="?")
    start.add_argument("--workdir")
    start.add_argument("--profile", help="orchestration profile from config.json (default: default_profile)")
    start.add_argument("--model", metavar="ID", action=Once,
                       help="the model, e.g. opus (Claude Code) or provider/model[#variant] (OpenCode)")
    start.add_argument("--effort", metavar="LEVEL", action=Once,
                       help="reasoning effort: low, medium, high, xhigh, max (OpenCode also none, minimal)")
    start.add_argument("--child", help=argparse.SUPPRESS)
    start.add_argument("--dry-run", action="store_true")
    resume = sub.add_parser("resume", allow_abbrev=False)
    resume.add_argument("--harness")
    resume.add_argument("--session")
    resume.add_argument("--workdir")
    resume.add_argument("--last", action="store_true",
                        help="resume the newest stored session for this folder (Herdr Core)")
    resume.add_argument("--agent-id", help=argparse.SUPPRESS)
    resume.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def agent_state_dir(frontend: "str | None") -> Path:
    return core.core_state_dir() if frontend == frontends.CORE else core.state_dir()


def child_record(state: Path, child_id: str, harness: str, workdir: Path) -> "tuple[dict | None, str]":
    """A helper agent's record, written by the orchestrator after the user allowed it.
    Started once, in its own worktree, with the harness the user saw."""
    record = registry.load(state, child_id) if core.valid_agent_id(child_id) else None
    if record is None or not record.get("parent"):
        return None, "unknown helper agent"
    if record.get("status") != "starting" or record.get("started"):
        return None, f"helper agent {child_id} was already started or not allowed"
    if record.get("harness") != harness:
        return None, "harness does not match the allowed one"
    if os.path.realpath(str(record.get("worktree"))) != str(workdir):
        return None, "not in the helper agent's worktree"
    return record, ""


def checkout_in_sandbox(workdir: Path) -> bool:
    """Fill the new worktree (added with --no-checkout) inside the sandbox, so filters and
    other repo-defined commands never run on the host (SPEC §4.6)."""
    print("omac-herdr: checking out the files (inside the sandbox) …", file=sys.stderr)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR_", "HC_", "GIT_"))}
    code = subprocess.call(["omac", "sandbox", "run", "--", *gitwt.CHECKOUT_ARGV], cwd=str(workdir), env=env)
    return code == 0


def pane_terminal(pane_id: str) -> "str | None":
    try:
        return Herdr(timeout=2).call("pane.get", {"pane_id": pane_id}).get("pane", {}).get("terminal_id")
    except HerdrError:
        return None


def mark_sandboxed(pane_id: str, harness: str) -> None:
    """herdr TUI: show the agent as e.g. "Claude Code (omac)" (display-only metadata; herdr
    draws text, not icons). Herdr Core gets its icon from the pty proxy instead."""
    name = {"claude-code": "Claude Code (omac)", "opencode": "OpenCode (omac)"}[harness]
    try:
        Herdr(timeout=2).call("pane.report_metadata", {"pane_id": pane_id, "source": core.SOURCE,
                                                       "display_agent": name})
    except HerdrError:
        pass


def fail(message: str) -> int:
    print(f"omac-herdr: {message}", file=sys.stderr)
    return 2


def last_session(workdir: Path) -> "dict | None":
    """Newest session the herdr-bridge sidecar stored (Core mode) for this folder."""
    folder = core.core_state_dir() / "sessions"
    best = None
    for path in folder.glob("core-*.json") if folder.is_dir() else []:
        try:
            rec = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or os.path.realpath(str(rec.get("workdir", ""))) != str(workdir):
            continue
        try:
            harness = core.normalize_harness(str(rec.get("harness")))
        except ValueError:
            continue
        if core.valid_session_id(harness, rec.get("session_id")) and (best is None or rec.get("updated", 0) > best.get("updated", 0)):
            best = {**rec, "harness": harness}
    return best


def stored_options(harness: str, record: "dict | None") -> dict:
    """A resumed agent's recorded --model/--effort (host state), each kept only if it still
    validates. One that doesn't (an older release accepted it, or the record was changed) is
    dropped with a warning: that only loses the choice, failing would fail every restore.
    Helper agents never have any (they don't inherit them)."""
    out = {"model": None, "effort": None}
    if not record or record.get("parent"):
        return out
    for name, check in (("model", core.validate_model), ("effort", core.validate_effort)):
        value = record.get(name)
        if value is None:
            continue
        try:
            out[name] = check(harness, value)
        except ValueError as exc:
            print(f"omac-herdr: resuming without the stored --{name} ({exc})", file=sys.stderr)
    try:
        return core.validate_launch_options(harness, **out)
    except ValueError as exc:
        print(f"omac-herdr: resuming without the stored --effort ({exc})", file=sys.stderr)
        return {**out, "effort": None}


def main(argv=None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    if args.command == "start" and args.child and (args.model is not None or args.effort is not None):
        return fail("refusing to start: helper agents take no --model or --effort")
    if args.command == "resume":
        if args.last:
            rec = last_session(Path(os.path.realpath(args.workdir or os.getcwd())))
            if rec is None:
                return fail("no stored sandboxed session for this folder")
            args.harness, args.session, args.workdir = rec["harness"], rec["session_id"], rec["workdir"]
            args.agent_id = rec.get("agent_id") if core.valid_agent_id(rec.get("agent_id")) else None
            print(f"omac-herdr: resuming {args.harness} session {args.session}", file=sys.stderr)
        elif not (args.harness and args.session and args.workdir):
            return fail("resume needs --harness, --session and --workdir (or --last)")
    try:
        config = core.load_config()
        harness = core.normalize_harness(args.harness or str(config["default_harness"]))
    except ValueError as exc:
        return fail(str(exc))
    workdir = Path(os.path.realpath(args.workdir or os.getcwd()))
    if not workdir.is_dir():
        return fail(f"workdir does not exist: {workdir}")
    problem = core.relay_placement_problem(workdir)
    if problem:
        return fail(f"refusing to launch: {problem}. Install or link the plugin elsewhere.")
    if shutil.which("omac") is None:
        return fail("omac is not on PATH")

    frontend = frontends.detect(os.environ)
    state = agent_state_dir(frontend)
    child = None
    task = None
    if args.command == "start" and args.child:
        child, problem = child_record(state, args.child, harness, workdir)
        if child is None:
            return fail(f"refusing to start: {problem}")
        task = child.get("task")
    # The profile: a helper's and a resumed agent's come from their record (host state), a new
    # agent's from --profile or default_profile. An unknown name fails (no looser fallback).
    resumed = (registry.load(state, args.agent_id) if args.command == "resume"
               and core.valid_agent_id(getattr(args, "agent_id", None) or "") else None)
    wanted = (child or resumed or {}).get("profile") or getattr(args, "profile", None)
    try:
        profile_name, limits = core.profile(config, wanted)
    except core.ConfigError as exc:
        return fail(str(exc))

    # --model/--effort: a new agent's from the command line, a resumed agent's from its record
    # (host state), validated again either way. Helpers never get any.
    try:
        if args.command == "start":
            chosen = core.validate_launch_options(harness, args.model, args.effort)
        else:
            chosen = stored_options(harness, resumed)
        extra = core.harness_args(harness, task=task, auto_approve=bool(limits["auto_approve"]), **chosen)
        if args.command == "start":
            argv_ = core.omac_argv("start", harness, config["omac_args"], harness_args=extra)
        else:
            argv_ = core.omac_argv("continue", harness, config["omac_args"],
                                   session_id=args.session, harness_args=extra)
    except ValueError as exc:
        return fail(str(exc))

    mode = core.effective_relay_mode(str(config["relay"]), sys.platform, frontend)
    env = core.launch_env(os.environ, harness, mode, **chosen)
    env["OMAC_HERDR_FRONTEND"] = frontend or "none"
    if frontend == frontends.CORE:
        env["OMAC_HERDR_STATE_DIR"] = str(core.core_state_dir())
    if args.dry_run:
        print(json.dumps({"argv": argv_, "cwd": str(workdir), "relay": mode, "frontend": frontend,
                          "profile": profile_name, "auto_approve": limits["auto_approve"], "child": bool(child),
                          "model": chosen["model"], "effort": chosen["effort"],
                          "env": {k: env[k] for k in ("HERDR_AGENT", "OMAC_HERDR_HARNESS", "PATH",
                                                      *core.LAUNCH_ENV.values()) if k in env}},
                         indent=2))
        return 0
    if frontend is None:
        print("omac-herdr: not inside herdr or Herdr Core; starting without integration.", file=sys.stderr)
    elif frontend == frontends.TUI:
        terminal = pane_terminal(os.environ["HERDR_PANE_ID"])
        if terminal:
            env["OMAC_HERDR_TERMINAL"] = terminal   # stable across pane moves (relay + sidecar)
        mark_sandboxed(os.environ["HERDR_PANE_ID"], harness)
    # Orchestration identity (SPEC §4.6): the sidecar acts only as this agent.
    if child is not None:
        if not checkout_in_sandbox(workdir):
            registry.update(state, child["id"], status="failed", error="checkout failed")
            return fail("checking out the worktree failed; not starting the helper agent")
        record = registry.update(state, child["id"], status="running", started=True, pid=os.getpid())
    elif resumed is not None:
        record = registry.update(state, resumed["id"], status="running", pid=os.getpid())
    else:
        record = registry.create_root(state, harness, str(workdir), profile_name, frontend)
        record = registry.update(state, record["id"], pid=os.getpid(),   # we exec omac: same pid
                                 **{k: v for k, v in chosen.items() if v is not None})
    if record is not None:
        env["OMAC_HERDR_AGENT_ID"] = record["id"]
    os.chdir(workdir)
    env["PWD"] = str(workdir)
    if frontend == frontends.CORE and config.get("core_icons", True):
        # Herdr Core: relay through a pseudo-terminal that renames the agent's reported app
        # (omac-claude-code / omac-opencode), so the Herdr app shows the sandbox icon.
        from omac_herdr import ptyproxy
        return ptyproxy.run(argv_, env, str(workdir), core.SANDBOXED_APPS)
    os.execvpe(argv_[0], argv_, env)     # HERDR_AGENT must be in omac's own environ block
    return 0                             # not reached


if __name__ == "__main__":
    sys.exit(main())
