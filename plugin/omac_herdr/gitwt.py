"""Git on the host without running the repo's code (SPEC §4.6).

A sandboxed agent in a normal checkout can write `.git/hooks` and `.git/config` (omac#542).
Anything we run on the host in that repo must not execute what it planted:

- hooks: `core.hooksPath=/dev/null` (command-line config beats repo config);
- `core.fsmonitor`: off;
- checkout (smudge filters from config + .gitattributes): never on the host, the worktree is
  added with `--no-checkout` and filled in by the child's launcher inside the sandbox;
- environment: no inherited GIT_* variables (GIT_DIR, GIT_CONFIG_PARAMETERS, ...), no prompts.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Dict, List, Mapping, Optional

from . import core

SAFE_CONFIG = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
               "-c", "core.untrackedCache=false", "-c", "advice.detachedHead=false"]


class GitError(RuntimeError):
    pass


def safe_env(base: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env = {k: v for k, v in (base or os.environ).items() if not k.startswith("GIT_")}
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"})
    return env


def git_argv(cwd: str, *args: str) -> List[str]:
    return ["git", *SAFE_CONFIG, "-C", cwd, *args]


def git(cwd: str, *args: str, timeout: float = 30) -> str:
    try:
        out = subprocess.run(git_argv(cwd, *args), capture_output=True, text=True, timeout=timeout,
                             env=safe_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git {args[0]}: {exc}") from exc
    if out.returncode != 0:
        raise GitError((out.stderr or out.stdout).strip() or f"git {args[0]} failed ({out.returncode})")
    return out.stdout.strip()


def repo_info(workdir: str) -> Dict[str, object]:
    """The repo the agent works in: top level, common git dir, current commit, a name for the
    worktree folder, and whether the workdir is itself a linked worktree."""
    top = git(workdir, "rev-parse", "--show-toplevel")
    git_dir = Path(os.path.realpath(os.path.join(workdir, git(workdir, "rev-parse", "--git-dir"))))
    common = Path(os.path.realpath(os.path.join(workdir, git(workdir, "rev-parse", "--git-common-dir"))))
    head = git(workdir, "rev-parse", "--verify", "HEAD^{commit}")
    name = common.parent.name if common.name == ".git" else common.name.removesuffix(".git")
    return {"toplevel": top, "common_dir": str(common), "head": head, "name": name or "repo",
            "linked": git_dir != common}


def branch_exists(repo: str, branch: str) -> bool:
    try:
        git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
        return True
    except GitError:
        return False


def add_worktree(repo: str, path: str, branch: str, base: str) -> None:
    """New branch `branch` at commit `base`, registered at `path`, files not checked out."""
    if os.path.lexists(path):
        raise GitError(f"{path} already exists")
    if branch_exists(repo, branch):
        raise GitError(f"branch {branch!r} already exists")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "--no-checkout", "-b", branch, path, base, timeout=60)


# Run by the child's launcher inside the sandbox (omac sandbox run), in the new worktree.
CHECKOUT_ARGV = ["git", "reset", "--quiet", "--hard"]


def sandboxed_status(worktree: str, timeout: float = 60,
                     sandbox_profile: Optional[str] = None) -> "tuple[bool, List[str]]":
    """`git status` of a helper's worktree, run INSIDE the sandbox: status runs the repo's clean
    filters (filter.*.clean, from config a sandboxed agent may have written) on changed files.
    `sandbox_profile`: the helper's (an invalid one is not ok). Returns (ok, porcelain lines)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR_", "HC_", "GIT_"))}
    try:
        argv = core.sandbox_run_argv(["git", "status", "--porcelain", "--untracked-files=all"], sandbox_profile)
        out = subprocess.run(argv, cwd=worktree, env=env, capture_output=True,
                             text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False, []
    return out.returncode == 0, [line for line in out.stdout.splitlines() if line.strip()]


def remove_worktree(repo: str, path: str) -> None:
    """Remove a helper's worktree (its branch stays). `--force` because git's own cleanliness
    check would run `git status` on the host (and with it the repo's filters): callers check
    with sandboxed_status() first."""
    git(repo, "worktree", "remove", "--force", path, timeout=120)
