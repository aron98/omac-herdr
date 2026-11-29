# omac for herdr

Run omac-sandboxed coding agents (Claude Code, OpenCode) in [herdr](https://herdr.dev) and the Herdr app, answer omac's sandbox decisions inside herdr (also over SSH), resume sessions inside the sandbox, and let agents start sandboxed helper agents in their own git worktrees. Source: [aron98/omac-herdr](https://github.com/aron98/omac-herdr).

## Motivation

omac and herdr cancel each other out when used naively: herdr doesn't see what omac is waiting for, omac's dialogs never reach a user attached over SSH, herdr may resume an agent outside the sandbox, and wiring herdr into the sandbox would hand the agent full control of every pane. omac-herdr connects the two without weakening the sandbox.

## How to Use

After installing, start agents from herdr (`herdr plugin action invoke omac-herdr.start-claude`, or the Herdr app's command palette: "omac: start Claude Code (sandboxed)"). Decisions omac needs from you open as a pane next to the agent. Agents use this skill on their own:

- "Start two helper agents: one fixes the failing tests, one updates the docs. Merge their branches when they are done."
- "Stop the helper and remove its worktree."

Every helper agent needs your OK in a decision pane that shows its branch and task.

## Approvals

No route asks through omac's own approval dialog, on purpose: it shows only the method and path (not the branch or the task) and offers "always". Instead omac-herdr asks you itself, in the same decision pane as omac's prompts, showing everything that matters, with Allow / Deny only (default Deny, nothing remembered):

| Route | Asks you | Why |
| --- | --- | --- |
| `POST /agents` (start a helper agent) | yes, every time: parent, harness, branch, folder and the task | runs an agent in your name |
| `POST /agents/{id}/stop` with `discard_changes` | yes: the uncommitted changes that would be lost | deletes work |
| `POST /agents/{id}/stop` with `remove_worktree` on a clean worktree | no | nothing is lost: the branch keeps every commit, the worktree can be re-created |
| status, session report, list, read, wait, prompt an idle helper, mailbox | no | only the agent's own helpers, nothing leaves the machine |

Helpers run in the same omac sandbox, with their own omac prompts going to you; the agent that started them can't answer those.

## What gets installed

The TNG installer copies the skill into the skills folder of each harness you picked (Claude Code, OpenCode), registers it with omac (no secrets, nothing to answer), and asks before running its install script, once per copy. The script, `install/install.sh`:

1. Downloads the pinned omac-herdr release from GitHub, checks it against the pinned sha256, and unpacks it into `~/.local/share/omac-herdr/<version>`, outside every workdir, so sandboxed agents can't change it.
2. Runs its installer without the skill (this copy is the skill): the `omac-herdr` command in `~/.local/bin`, the OpenCode hook in `~/.config/opencode/plugins`, and, when the Herdr app is installed, its mod (palette entries, decision dialog) and `programs.json` entries. Earlier `herdr-bridge` copies are deregistered and removed.
3. With herdr installed, links the herdr plugin from that folder. A copy you installed from the herdr marketplace is left alone.

The script writes nothing into the skill folder. Check the result with `omac-herdr doctor` (it also probes, with omac's own sandbox, that agents can't write omac-herdr or reach herdr).

## The sidecar

`scripts/sidecar.py` (Python standard library) runs outside the sandbox while omac runs. It tells herdr which session runs in the agent's pane (so a restored pane resumes inside omac) and hands helper-agent requests to omac-herdr's orchestrator, which asks you before starting anything. Its mount is `herdr-bridge` (`$OMAC_HERDR_BRIDGE_BASE`).

## Uninstall

The TNG installer's uninstall runs `install/uninstall.sh` in each copy. The last copy removes the command, the OpenCode hook, the Herdr app part, the herdr plugin link and `~/.local/share/omac-herdr`. Agent state and helper worktrees stay; run `omac-herdr cleanup` first to remove them.

## Updating

This folder is generated from an omac-herdr release by its `tools/ace/sync.sh <ace-packages> <version>`, which copies the skill and pins the release's version and sha256 in `install/common.sh`. Don't edit it by hand.

## Tests

```bash
bash tests/e2e_install.sh      # install and uninstall for real, in a throwaway HOME (macOS or Linux)
```
