---
name: herdr-bridge
description: Internal omac-herdr plumbing that tells the herdr terminal multiplexer which coding-agent session runs in this pane, so herdr can resume it inside the omac sandbox after a restart. Hooks call it automatically at session start; agents normally never need to call it themselves.
compatibility: omac >= 0.14 (sidecar approvals), Python 3.9+ on the host, herdr >= 0.9.5. No network access needed.
---

# herdr-bridge

This skill connects an omac-sandboxed agent (Claude Code or OpenCode) to
[herdr](https://herdr.dev). It is installed and wired up by the omac-herdr herdr plugin.

## What it does

When a session starts, a hook reports the session id to this skill's sidecar.
The sidecar runs on the host and tells herdr two things about **this agent's own
pane**: which session runs there, and the command that resumes it inside the
sandbox (`omac continue <harness> -s <id>`). After a herdr restart the pane comes
back running that command.

You do not need to call it. The hooks do.

## Endpoints

| Method | Path | Body | Result |
|---|---|---|---|
| `GET` | `/status` | none | `{"ok": true, "herdr": <bool>}`: whether this agent runs inside herdr |
| `POST` | `/session` | `{"session_id": "<id>"}` (Claude hook JSON is accepted as is) | `202` (reported to herdr in the background), `204` if not inside herdr, `400` for an invalid id |

```bash
curl -s -H "X-Omac-Facade-Token: $OMAC_FACADE_TOKEN" "$OMAC_HERDR_BRIDGE_BASE/status"
```

## Limits

- It only ever reports for the pane the agent runs in. It cannot read or control other
  panes, send keys, or run commands.
- Session ids are validated (Claude: UUID; OpenCode: `ses_…`). Invalid ids are rejected.
