"""Launch or resume an omac-sandboxed agent in the current herdr pane (SPEC §4.1, §4.4).

  python3 launch.py start  <harness> [--workdir DIR] [--dry-run]
  python3 launch.py resume --harness H --session ID --workdir DIR [--dry-run]

This is the single code path for start and resume, so a restored pane always
gets the same sandboxed setup (S2). It execs omac; omac's own messages
(e.g. "refusing to start") stay visible in the pane.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))

from omac_herdr import core  # noqa: E402
from omac_herdr import frontends  # noqa: E402
from omac_herdr.herdr import Herdr, HerdrError  # noqa: E402


def parse(argv):
    parser = argparse.ArgumentParser(prog="omac-herdr launch")
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start")
    start.add_argument("harness", nargs="?")
    start.add_argument("--workdir")
    start.add_argument("--dry-run", action="store_true")
    resume = sub.add_parser("resume")
    resume.add_argument("--harness")
    resume.add_argument("--session")
    resume.add_argument("--workdir")
    resume.add_argument("--last", action="store_true",
                        help="resume the newest stored session for this folder (Herdr Core)")
    resume.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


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


def main(argv=None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    if args.command == "resume":
        if args.last:
            rec = last_session(Path(os.path.realpath(args.workdir or os.getcwd())))
            if rec is None:
                return fail("no stored sandboxed session for this folder")
            args.harness, args.session, args.workdir = rec["harness"], rec["session_id"], rec["workdir"]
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

    extra = core.harness_args(harness)
    try:
        if args.command == "start":
            argv_ = core.omac_argv("start", harness, config["omac_args"], harness_args=extra)
        else:
            argv_ = core.omac_argv("continue", harness, config["omac_args"],
                                   session_id=args.session, harness_args=extra)
    except ValueError as exc:
        return fail(str(exc))

    frontend = frontends.detect(os.environ)
    mode = core.effective_relay_mode(str(config["relay"]), sys.platform, frontend)
    env = core.launch_env(os.environ, harness, mode)
    env["OMAC_HERDR_FRONTEND"] = frontend or "none"
    if frontend == frontends.CORE:
        env["OMAC_HERDR_STATE_DIR"] = str(core.core_state_dir())
    if args.dry_run:
        print(json.dumps({"argv": argv_, "cwd": str(workdir), "relay": mode, "frontend": frontend,
                          "env": {k: env[k] for k in ("HERDR_AGENT", "OMAC_HERDR_HARNESS", "PATH") if k in env}},
                         indent=2))
        return 0
    if frontend is None:
        print("omac-herdr: not inside herdr or Herdr Core; starting without integration.", file=sys.stderr)
    elif frontend == frontends.TUI:
        terminal = pane_terminal(os.environ["HERDR_PANE_ID"])
        if terminal:
            env["OMAC_HERDR_TERMINAL"] = terminal   # stable across pane moves (relay + sidecar)
        mark_sandboxed(os.environ["HERDR_PANE_ID"], harness)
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
