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
from omac_herdr.herdr import Herdr, HerdrError  # noqa: E402


def parse(argv):
    parser = argparse.ArgumentParser(prog="omac-herdr launch")
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start")
    start.add_argument("harness", nargs="?")
    start.add_argument("--workdir")
    start.add_argument("--dry-run", action="store_true")
    resume = sub.add_parser("resume")
    resume.add_argument("--harness", required=True)
    resume.add_argument("--session", required=True)
    resume.add_argument("--workdir", required=True)
    resume.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def pane_terminal(pane_id: str) -> "str | None":
    try:
        return Herdr(timeout=2).call("pane.get", {"pane_id": pane_id}).get("pane", {}).get("terminal_id")
    except HerdrError:
        return None


def fail(message: str) -> int:
    print(f"omac-herdr: {message}", file=sys.stderr)
    return 2


def main(argv=None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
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

    mode = core.effective_relay_mode(str(config["relay"]))
    env = core.launch_env(os.environ, harness, mode)
    if args.dry_run:
        print(json.dumps({"argv": argv_, "cwd": str(workdir), "relay": mode,
                          "env": {k: env[k] for k in ("HERDR_AGENT", "OMAC_HERDR_HARNESS", "PATH") if k in env}},
                         indent=2))
        return 0
    if "HERDR_PANE_ID" not in os.environ:
        print("omac-herdr: not inside a herdr pane; starting without herdr integration.", file=sys.stderr)
    else:
        terminal = pane_terminal(os.environ["HERDR_PANE_ID"])
        if terminal:
            env["OMAC_HERDR_TERMINAL"] = terminal   # stable across pane moves (relay + sidecar)
    os.chdir(workdir)
    env["PWD"] = str(workdir)
    os.execvpe(argv_[0], argv_, env)     # HERDR_AGENT must be in omac's own environ block
    return 0                             # not reached


if __name__ == "__main__":
    sys.exit(main())
