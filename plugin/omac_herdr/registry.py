"""Agent records and mailboxes for orchestration (SPEC §4.6).

Everything lives in the front end's state dir (not readable or writable from the sandbox):

  agents/<id>.json      one record per agent started through the launcher
  inbox/<id>.json       messages from an agent's children, oldest first
  agents/.lock          serializes changes (child limits must hold under concurrent spawns)

Records are written only by host code (launcher, orchestrator). The sidecar's agent id comes
from its host environment, so a request can only ever act as its own agent.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import string
import time
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from . import core

# Children counted against max_children: everything except finished ones.
ENDED = ("denied", "failed", "exited", "stopped", "removing")
INBOX_MAX = 50
MESSAGE_MAX = 4096


def _dir(state: Path, name: str) -> Path:
    path = state / name
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


@contextlib.contextmanager
def locked(state: Path) -> Iterator[None]:
    with open(_dir(state, "agents") / ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def new_id() -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(10))


def _path(state: Path, agent_id: str) -> Path:
    if not core.valid_agent_id(agent_id):
        raise ValueError(f"invalid agent id {agent_id!r}")
    return _dir(state, "agents") / f"{agent_id}.json"


def _write(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def load(state: Path, agent_id: str) -> Optional[dict]:
    try:
        data = json.loads(_path(state, agent_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("id") == agent_id else None


def save(state: Path, record: dict) -> dict:
    record["updated"] = time.time()
    _write(_path(state, record["id"]), record)
    return record


def update(state: Path, agent_id: str, **fields) -> Optional[dict]:
    with locked(state):
        record = load(state, agent_id)
        if record is None:
            return None
        record.update(fields)
        return save(state, record)


def create_root(state: Path, harness: str, workdir: str, profile: str, frontend: Optional[str]) -> dict:
    """A user-started agent: no parent, depth 0."""
    with locked(state):
        return save(state, {"id": new_id(), "parent": None, "depth": 0, "profile": profile,
                            "harness": harness, "workdir": workdir, "frontend": frontend,
                            "status": "running", "created": time.time()})


def children(state: Path, parent_id: str) -> List[dict]:
    out = []
    folder = _dir(state, "agents")
    for path in sorted(folder.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("parent") == parent_id and core.valid_agent_id(record.get("id")):
            out.append(record)
    return sorted(out, key=lambda r: r.get("created", 0))


def live_children(state: Path, parent_id: str) -> List[dict]:
    return [c for c in children(state, parent_id) if c.get("status") not in ENDED]


def create_child(state: Path, parent: dict, limits: Dict[str, object], **fields) -> "tuple[Optional[dict], str]":
    """Record a pending child if the parent's profile allows it. Returns (record, "") or
    (None, reason). The check and the write happen under one lock. The child always gets the
    parent's omac sandbox profile, if it has one (G0: never a wider sandbox than the parent's)."""
    if "sandbox_profile" in parent:
        fields["sandbox_profile"] = parent["sandbox_profile"]
    with locked(state):
        if int(parent.get("depth", 0)) >= int(limits["max_depth"]):   # type: ignore[arg-type]
            return None, ("this agent may not start helper agents (profile "
                          f"{parent.get('profile')!r}: max_depth {limits['max_depth']})")
        if len(live_children(state, parent["id"])) >= int(limits["max_children"]):  # type: ignore[arg-type]
            return None, f"limit reached: at most {limits['max_children']} helper agents at a time"
        record = {"id": new_id(), "parent": parent["id"], "depth": int(parent.get("depth", 0)) + 1,
                  "profile": parent.get("profile"), "frontend": parent.get("frontend"),
                  "status": "awaiting-approval", "created": time.time(), **fields}
        return save(state, record), ""


# ---------------------------------------------------------------- mailbox
def _inbox(state: Path, agent_id: str) -> Path:
    if not core.valid_agent_id(agent_id):
        raise ValueError(f"invalid agent id {agent_id!r}")
    return _dir(state, "inbox") / f"{agent_id}.json"


def _read_inbox(path: Path) -> List[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def post(state: Path, to: str, sender: str, text: str) -> "tuple[bool, str]":
    with locked(state):
        path = _inbox(state, to)
        messages = _read_inbox(path)
        if len(messages) >= INBOX_MAX:
            return False, f"the mailbox is full ({INBOX_MAX} unread messages)"
        messages.append({"from": sender, "text": text, "time": time.time()})
        _write(path, messages)
        return True, ""


def take(state: Path, agent_id: str) -> List[dict]:
    with locked(state):
        path = _inbox(state, agent_id)
        messages = _read_inbox(path)
        if messages:
            _write(path, [])
        return messages
