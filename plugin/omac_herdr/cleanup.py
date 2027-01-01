"""Find and remove what omac-herdr leaves behind (state records, helper worktrees, ...).

`plan()` changes nothing (the doctor reports it); `apply()` removes the safe items and asks
before anything that could lose work. Only things omac-herdr created are touched: worktrees
are only those our helper records name, never other folders under ~/.herdr/worktrees.

  delete  agent records: not running, nothing can resume them (no stored session names the id),
          not changed for RECORD_DAYS; helpers only once their worktree is gone
  delete  mailboxes without a record; decision requests whose relay is dead; stored sessions
          older than SESSION_DAYS
  remove  worktrees of helpers that no longer run, when clean (checked inside the sandbox);
          with uncommitted changes only after the user says yes
  prune   `git worktree prune` (hooks/fsmonitor off) in repos of removed helpers
  report  branches of removed helpers (merged or not): branches are the user's to delete
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import core, gitwt, registry

RECORD_DAYS = 14
SESSION_DAYS = 30
REQUEST_MINUTES = 10
DAY = 86400


@dataclass
class Item:
    kind: str                 # record | mailbox | request | session | worktree | prune | branch
    action: str               # delete | remove | ask | prune | report
    target: str
    detail: str = ""
    data: Dict[str, object] = field(default_factory=dict)


def state_dirs() -> List[Path]:
    seen, out = set(), []
    for path in (core.state_dir(), core.core_state_dir()):
        key = os.path.realpath(path)
        if key not in seen:
            seen.add(key)
            out.append(path)
    return out


def process_alive(pid: object) -> bool:
    """The pid runs and is still an omac agent (omac, or our launcher in Herdr Core), so a
    reused pid of some other program doesn't count."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    try:
        command = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                                 timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return True                                  # can't tell: keep it
    return "omac" in command or "launch.py" in command


def _records(state: Path) -> List[dict]:
    out = []
    folder = state / "agents"
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and core.valid_agent_id(record.get("id")) and path.stem == record["id"]:
            out.append(record)
    return out


def _referenced_ids(state: Path) -> set:
    """Agent ids a stored session can still resume (TUI: the resume command; Core: agent_id)."""
    ids = set()
    folder = state / "sessions"
    for path in folder.glob("*.json") if folder.is_dir() else []:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if core.valid_agent_id(data.get("agent_id")):
            ids.add(data["agent_id"])
        argv = data.get("resume_argv")
        if isinstance(argv, list) and "--agent-id" in argv[:-1]:
            ids.add(argv[argv.index("--agent-id") + 1])
    return ids


def _age_days(record: dict, now: float) -> float:
    return (now - float(record.get("updated") or record.get("created") or now)) / DAY


def _worktree_live(record: dict) -> bool:
    worktree = record.get("worktree")
    return bool(worktree) and not record.get("worktree_removed") and os.path.isdir(str(worktree)) \
        and core.is_within(Path(str(worktree)), core.worktrees_root())


def plan(now: Optional[float] = None, check_worktrees: bool = True) -> List[Item]:
    now = now or time.time()
    items: List[Item] = []
    for state in state_dirs():
        records = _records(state)
        by_id = {r["id"]: r for r in records}
        referenced = _referenced_ids(state)
        for record in records:
            if record.get("pid"):
                alive = process_alive(record["pid"])
            else:   # recorded before pids were: unknown, so running unless ended or old
                alive = record.get("status") not in registry.ENDED and _age_days(record, now) < RECORD_DAYS
            if record.get("parent") and _worktree_live(record):
                if alive or record.get("status") in ("awaiting-approval", "starting", "removing"):
                    continue
                if not check_worktrees:
                    items.append(Item("worktree", "remove", str(record["worktree"]),
                                      f"helper {record['id']} (branch {record.get('branch')})",
                                      {"state": str(state), "id": record["id"]}))
                    continue
                ok, changes = gitwt.sandboxed_status(str(record["worktree"]),
                                                   sandbox_profile=record.get("sandbox_profile"))
                if not ok:
                    continue                          # can't tell: leave it
                items.append(Item("worktree", "ask" if changes else "remove", str(record["worktree"]),
                                  f"helper {record['id']} (branch {record.get('branch')})"
                                  + (f": {len(changes)} uncommitted change(s)" if changes else ": clean"),
                                  {"state": str(state), "id": record["id"], "changes": changes[:20]}))
                continue
            if alive or record["id"] in referenced or _age_days(record, now) < RECORD_DAYS:
                continue
            if record.get("status") in ("awaiting-approval", "starting", "removing"):
                continue
            items.append(Item("record", "delete", str(state / "agents" / f"{record['id']}.json"),
                              f"{'helper' if record.get('parent') else 'agent'} {record['id']} "
                              f"({record.get('harness')}, {int(_age_days(record, now))} days old)"))
            if record.get("parent") and record.get("worktree_removed") and record.get("branch") and record.get("repo"):
                items.append(Item("branch", "report", str(record["branch"]), f"in {record['repo']}",
                                  {"repo": record["repo"]}))
        for path in (state / "inbox").glob("*.json") if (state / "inbox").is_dir() else []:
            if path.stem not in by_id:
                items.append(Item("mailbox", "delete", str(path), "its agent's record is gone"))
        for path in (state / "requests").glob("*.json") if (state / "requests").is_dir() else []:
            try:
                req = json.loads(path.read_text(encoding="utf-8"))
                dead = not process_alive_any(int(req.get("relay_pid", 0)))
            except (OSError, ValueError, TypeError):
                dead = True
            if dead and now - path.stat().st_mtime > REQUEST_MINUTES * 60:
                items.append(Item("request", "delete", str(path), "its relay is gone"))
        for path in (state / "sessions").glob("*.json") if (state / "sessions").is_dir() else []:
            if now - path.stat().st_mtime > SESSION_DAYS * DAY:
                items.append(Item("session", "delete", str(path), f"older than {SESSION_DAYS} days"))
    repos = sorted({str(r.get("repo")) for s in state_dirs() for r in _records(s)
                    if r.get("parent") and r.get("repo") and os.path.isdir(str(r.get("repo")))})
    for repo in repos:
        items.append(Item("prune", "prune", repo, "drop git's entries for worktree folders that are gone"))
    return items


def process_alive_any(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def summary(items: List[Item]) -> str:
    counts: Dict[str, int] = {}
    for item in items:
        if item.action in ("delete", "remove", "ask"):
            counts[item.kind] = counts.get(item.kind, 0) + 1
    names = {"record": "old agent record", "mailbox": "orphaned mailbox", "request": "stale decision request",
             "session": "old stored session", "worktree": "leftover helper worktree"}
    return ", ".join(f"{n} {names[k]}{'s' if n != 1 else ''}" for k, n in sorted(counts.items()))


def apply(items: List[Item], confirm: Callable[[Item], bool], log: Callable[[str], None] = print) -> int:
    """Apply the plan. `confirm(item)` is asked for "ask" items (uncommitted changes)."""
    done = 0
    for item in items:
        try:
            if item.action == "delete":
                Path(item.target).unlink(missing_ok=True)
                if item.kind == "request":
                    Path(item.target + ".answer").unlink(missing_ok=True)
                log(f"deleted {item.kind}: {item.detail}")
                done += 1
            elif item.action in ("remove", "ask"):
                if item.action == "ask" and not confirm(item):
                    log(f"kept {item.target}")
                    continue
                state, agent_id = Path(str(item.data["state"])), str(item.data["id"])
                record = registry.load(state, agent_id) or {}
                gitwt.remove_worktree(str(record.get("repo")), item.target)
                registry.update(state, agent_id, worktree_removed=True,
                                status=record.get("status") if record.get("status") in registry.ENDED else "stopped")
                log(f"removed worktree {item.target} ({item.detail}; the branch stays)")
                done += 1
            elif item.action == "prune":
                gitwt.git(item.target, "worktree", "prune")
            elif item.action == "report":
                log(f"branch {item.target} {item.detail} is still there; delete it with git if you no longer need it")
        except (OSError, gitwt.GitError) as exc:
            log(f"could not clean {item.target}: {exc}")
    return done
