# omac-herdr — specification

Status: draft v0.2 (2026-11-27). Based on herdr 0.9.5 (TUI), Herdr Core `hc` 0.1.22 + the Herdr app,
and omac 0.14.
Evidence for every "verified" claim is in [`notes/findings.md`](notes/findings.md).

## 1. Purpose

omac runs coding agents (Claude Code, OpenCode) in an OS sandbox. herdr is a terminal
multiplexer that watches agents in panes (state, notifications, restore). Used together
naively, they cancel each other out:

- herdr can't see what omac is waiting for, and loses omac sessions on restore, or worse,
  resumes them **unsandboxed**.
- omac's approval dialogs are native GUI windows that never reach a user attached over SSH.
  They are silently denied.
- Wiring herdr's hooks into the sandbox would hand the agent herdr's socket, which controls
  every pane. That is a full sandbox escape.

omac-herdr connects the two **without weakening the sandbox**.

herdr exists as two products, and omac-herdr supports both through one shared core:

| Front end | What it is | omac-herdr ships |
|---|---|---|
| **herdr TUI** (`herdr`) | terminal multiplexer: workspaces, tabs, panes; plugin system | a herdr plugin (§3–§11). Phases 1–2 are done. |
| **Herdr app + Herdr Core** (`Herdr.app`, `hc`) | native app (layouts, mods) over a persistent terminal server (`herdr-core`) | a Herdr app **mod** plus core adapters (§12). Designed, not built. |

The launcher, the relay's dialog parsing, the herdr-bridge sidecar's validation and every security
invariant are shared. Only the parts that talk to the UI differ.

### Goals

| # | Goal |
|---|---|
| G1 | Start sandboxed Claude Code / OpenCode agents from herdr, with correct agent detection and state. |
| G2 | Every decision omac needs from the user appears **inside herdr**: the pane is flagged, the user is notified, and a popup asks. This also works when attached over SSH. |
| G3 | Restore/resume always relaunches the **same harness** through **omac**, never the bare harness. |
| G4 | Sandboxed agents can report their own state and session to herdr through a narrow channel. |
| G5 (later) | Sandboxed agents can spawn sandboxed worktree agents in the same repo and exchange messages with them. |
| G6 | G1–G5 work in **both** front ends: the herdr TUI plugin and the Herdr app/Core mod (§12). |
| G0 | **The sandbox stays as strong as plain `omac start`.** G0 beats every other goal. |

### Non-goals

- Supporting harnesses other than `claude-code` and `opencode` (others may work, but are untested and unsupported).
- Changing omac. Work around it where possible, and file upstream issues where not (e.g. TNG/oh-my-agentic-coder#542).
- Windows.
- Native (non-terminal) herdr UI.

## 2. Security invariants

Every change must keep these. Each one has a test (§9).

| # | Invariant |
|---|---|
| S1 | The sandbox never receives a herdr control channel: the TUI socket and `HERDR_*` env, Herdr Core's socket (`~/.local/state/herdr-core/…/default.sock`) and `HC_*` env, or the app socket (`~/.config/herdr-app/herdr-app.sock`). omac already guarantees this (verified on macOS for all three: env stripped, sockets not connectable, `~/.config/herdr` unreadable). We never add `allow_vars`, `allow_unix_dir` or `override_deny` grants for them. |
| S2 | Every command we start for an agent, including on resume, is `omac start` / `omac continue` via our launcher. We build its argv on the host, and no field of it comes from the agent unvalidated. |
| S3 | Our executables (launcher, relay, popup, plugin, **Herdr app mod**) live outside every sandbox-writable path. The launcher refuses to run if the relay dir is inside the workdir or another granted path. Herdr app mods are trusted code with unrestricted `exec`, so `~/.config/herdr-app/mods/` must never be writable from the sandbox (the doctor probes it). |
| S4 | The bridge sidecar talks to herdr only for **its own pane**, under a **fixed source**. It accepts only typed, validated fields and never forwards raw methods, argv, pane IDs or keys. |
| S5 | Only the host decides. User decisions are collected only in host-controlled UI (a herdr popup, or a Herdr app dialog), labelled with workspace/pane/harness. The UI shows only decisions written by the relay into the host state dir, never anything derived from terminal output (an agent can print any OSC 7501 status it likes). No route lets an agent answer a prompt, send keys or run commands in a pane. |
| S6 | Fail closed. Any relay error, timeout or missing client means *Cancel*, which omac treats as deny. |
| S7 | Anything in an agent-writable location (`~/.claude/settings.json`, OpenCode plugin dirs, the workdir) is untrusted input. |

## 3. Architecture

```
 host (trusted)                                            │ sandbox (untrusted)
                                                           │
 herdr server ◀── plugin actions / popups ──┐              │
   ▲   ▲                                    │              │
   │   │                    omac-herdr plugin (herdr)      │
   │   │                        │ launch.py                │
   │   │                        ▼                          │
   │   │       omac start <harness>   env: HERDR_AGENT,    │
   │   │         (supervisor)              OMAC_HERDR_*,   │
   │   │            │  PATH=<relay>:…                       │
   │   │            ├─ dialog ─▶ relay (zenity/osascript)  │
   │   └────────────┤             └─ blocked + popup ──────┘ (to herdr)
   │                │
   │                ├─ sidecar: herdr-bridge ◀── facade ── hooks (Claude --settings,
   └─ own pane only ┘   (omac skill, global)     (token)     OpenCode plugin)
                                                           │   agent (claude/opencode)
```

### 3.1 Components

| Component | Runs | Lives in | Role |
|---|---|---|---|
| **herdr plugin** (`herdr-plugin.toml`, `plugin/`) | host, as herdr plugin | herdr-managed checkout (`~/.config/herdr/plugins/github-installations/…`) or a linked dev dir | Actions (start agent, install skill, doctor), popup entrypoint, event hooks. |
| **launcher** (`plugin/launch.py`) | host, in the agent's pane | plugin root | Builds the env and `exec`s `omac start|continue <harness>`. It is the single code path for launch **and** resume. |
| **relay** (`relay/zenity`, `relay/osascript`) | host, child of omac's supervisor | plugin root (`relay/`) | Stands in for omac's dialog programs and forwards each decision to a herdr popup. |
| **popup** (`plugin/ask.py`) | host, herdr popup | plugin root | Shows one decision and writes back the chosen label. |
| **herdr-bridge skill** (`skill/herdr-bridge/`) | sidecar on host; `SKILL.md` + hook files read by the sandbox | `~/.config/agents/skills/herdr-bridge/` (sandbox: read-only), registered globally | Narrow agent → herdr channel (state, session, later orchestration). |
| **hooks** (`skill/herdr-bridge/hooks/`) | inside the sandbox | the skill dir (read-only) | A Claude settings file passed with `--settings`, and an OpenCode plugin. They call the sidecar through the facade. |

Language: **Python 3.9+, stdlib only**, for every component. That means no build step and no
dependencies. It works on macOS and Linux and matches herdr's and omac's own examples.
Revisit if startup latency matters.

## 4. Flows

### 4.1 Launch (G1)

1. The user triggers the `omac-herdr: start agent` action (keybinding or command palette),
   or runs `launch.py start <harness>` in a pane.
2. The launcher validates `harness ∈ {claude-code, opencode}` and resolves the workdir.
3. It checks the S3 precondition (relay dir not inside the workdir or under a granted path) and checks that `omac` is on PATH.
4. Env for `omac` (set via `execvpe`, so herdr's process-env hint sees it):
   - `HERDR_AGENT` = `claude` | `opencode` (needed for bwrap on Linux, harmless on macOS)
   - `OMAC_HERDR_HARNESS` = harness (for the sidecar, S2)
   - `OMAC_HERDR_PANE`: not needed, because `HERDR_PANE_ID` is inherited from the pane
   - `PATH` = `<plugin>/relay:` + PATH
5. Harness args:
   - claude-code: `-- --settings <skill>/hooks/claude-settings.json`, if the skill is installed
   - opencode: the plugin is loaded via the config (see §10 Q3)
6. If `omac start` refuses (unregistered or changed skill, missing config), the pane shows omac's
   own message. The launcher adds a one-line hint pointing at `omac-herdr: doctor`.
   Nothing is auto-registered.

### 4.2 Decisions / approvals (G2)

omac shows decisions by running `osascript` (macOS) or `zenity`/`kdialog` (Linux) by bare
name. The launcher puts `relay/` first on omac's PATH.

| Platform | Mode | Behaviour |
|---|---|---|
| Linux | **relay** (default) | Parse the zenity argv: either `--list` with one column (network prompts, protected files) or `--radiolist` with pairs (skill-route approvals). Then: (1) write a request file to the plugin state dir; (2) report `pane.report_agent state=blocked` with message = dialog title; (3) `notification.show` (best effort: dropped with no client); (4) `plugin.pane.open` the popup, retrying while `ui_busy` or no client; (5) wait for the answer file; (6) print the label and exit 0, or exit 1 = Cancel; (7) always release the pane (`pane.release_agent`) and close our popup if it is still open. |
| macOS | **observe** (default) | Don't parse AppleScript. Only for `-e 'choose from list …'`: report blocked + notify, `exec`-wait the real `/usr/bin/osascript` with identical argv, pass its stdout and exit code through, then release. All other `osascript` calls pass through untouched. |
| any | **native** | Relay disabled: the launcher doesn't touch PATH. |

Rules:
- Over SSH on macOS the native dialog can't be shown either. Supporting that needs
  relay mode on macOS (AppleScript parsing), which is deferred (§10 Q1).
- Timeouts belong to omac (60 s for network/approvals, 5 min for protected files). When omac
  kills the relay, the relay's signal handler releases the pane and closes the popup. The popup
  refuses to write an answer for a request whose relay is gone (pid check).
- **Pane identity:** pane ids change when a pane moves to another tab or workspace (verified), so
  the launcher records the pane's `terminal_id` (`OMAC_HERDR_TERMINAL`). The relay and the sidecar
  resolve the current pane id from it before every herdr call and do nothing if the terminal is gone.
- **Keeping the resume command:** herdr drops a pane's stored resume command when another source takes
  the pane, and when the same source releases it. The relay therefore uses the sidecar's source, and
  after releasing the pane it re-sends the sidecar's last report (stored in the plugin state dir per
  terminal, re-validated: our source, a valid id, a resume command that is exactly our launcher).
- Prompts are serialized per herdr server: there is one popup at a time and others queue (a lock file in the state dir).
- The popup always shows: harness, workspace/pane label, workdir, title, text, numbered choices,
  and the default. Enter = omac's default (Deny); `q` = cancel.
- `zenity --notification|--info|…` calls (omac's "a decision is waiting" alerts) are swallowed,
  because the relay already notifies.
- **Linux skill-route approvals** only use zenity when `DISPLAY`/`WAYLAND_DISPLAY` is set
  (`hasDisplay()`). Phase 1 must verify whether setting a placeholder `DISPLAY` for omac is safe
  (§10 Q2). Until then those approvals return `503 approval-unavailable` over SSH.

### 4.3 State and session reporting (G4)

The herdr-bridge sidecar (one per `omac start`, so one per pane) gets via `env_passthrough`:
`HERDR_SOCKET_PATH`, `HERDR_PANE_ID`, `OMAC_HERDR_HARNESS`. Without `HERDR_SOCKET_PATH` (omac
started outside herdr) every route is a no-op `204`.

Routes (bare paths; mount `herdr-bridge`; all `approval: none` because they only affect the
agent's own pane):

| Route | Body | Validation | herdr call |
|---|---|---|---|
| `GET /status` | – | – | health |
| `POST /session` → `202` | `{"session_id": str, "harness"?: str}` (Claude's hook JSON is accepted as is) | harness = `OMAC_HERDR_HARNESS` if set, otherwise the body value ∈ allowed set; id: claude `^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`, opencode `^ses_[A-Za-z0-9]{1,64}$` | `pane.report_agent_session {pane_id: $HERDR_PANE_ID, source: "custom:omac-herdr", agent: <label>, agent_session_id, resume_argv}` |
| `POST /state` | `{"state": "working"\|"idle"}` | enum only (`blocked` is reserved for the relay) | `pane.report_agent` (see §10 Q4 on authority) |

`resume_argv` = `["python3", "<plugin>/plugin/launch.py", "resume", "--harness", H,
"--session", ID, "--workdir", W]`. It is built by the sidecar from host values only: the launcher
path comes from `OMAC_HERDR_LAUNCHER` (set by the launcher), and W comes from `OMAC_WORKDIR`.

herdr accepts a `resume_argv` only once it has detected the agent in the pane (otherwise it
answers `resume_not_accepted`). The SessionStart hook fires earlier than that, so the sidecar
answers `202` at once and retries in the background for up to 30 s. It never takes lifecycle
authority (`pane.report_agent`), because that would switch off herdr's screen detection. If any element
contains an apostrophe or a control character (herdr's rules), the sidecar does not report a
resume command and the pane restores as a plain shell (fail safe).

Hooks:
- **Claude**: the launcher passes the hook **inline**: `--settings '{"hooks":{"SessionStart":[…]}}'`
  (only when the skill is installed). Nothing is written to the agent-writable `~/.claude`, and the
  hook definition always comes from the host. The hook pipes Claude's hook JSON to
  `$OMAC_HERDR_BRIDGE_BASE/session` with `curl` and always exits 0.
- **OpenCode**: OpenCode has no flag for extra config, and omac strips `OPENCODE_CONFIG*` in the
  sandbox, so `hooks/opencode-herdr-bridge.js` is installed into `~/.config/opencode/plugins/` by the
  `install-skill` action (omac installs its own OpenCode plugin there too). It reports root sessions
  (no `parentID`) on `session.created`/`session.updated`/`chat.message`. That folder is
  agent-writable, so the hook is untrusted (S7). Tested by unit tests only: the e2e container has no
  OpenCode.
- herdr's own official integrations, if the user installed them, no-op inside the sandbox (env
  stripped, verified). We don't uninstall them, but `doctor` mentions them.

### 4.4 Restore (G3)

- herdr prefers a reported `resume_argv` over its built-in `claude --resume` (verified). On
  restore it types the command into the pane's shell. `launch.py resume` re-applies the same env
  as §4.1 and `exec`s `omac continue <harness> -s <id>` in `--workdir`.
- No report means no resume: the pane comes back as a shell. We never report a bare harness command.
- `doctor` warns if `[session] resume_agents_on_restore` is on **and** herdr's official
  `herdr:claude`/`herdr:opencode` integrations are installed, because an unsandboxed claude pane
  would resume unsandboxed. That is the user's choice, not ours, but they should know.

### 4.5 Worktrees and start preconditions

- omac keys registration, cache and "always" approvals by the **exact workdir path**, so a fresh worktree
  needs its workdir-local skills registered again. herdr-bridge is global, so it does not.
- `worktree.created` event → **offer** (a notification) to start an agent there. Never auto-start.
  herdr creates worktrees under `~/.herdr/worktrees/<repo>/<branch>`. The path comes from the
  invocation context (the event payload is empty).
- `doctor` action (popup): versions (Python, herdr, omac), config, plugin location, **live sandbox probes**
  (`omac sandbox run` in an empty temp workdir: the plugin, state dir and skill must be unwritable, no
  `HERDR_*` env, herdr socket not connectable; this verifies S1/S3 on the user's machine), skill install
  and registration and drift, OpenCode hook, restore settings, herdr's own integrations, and the Linux
  no-display note.

### 4.6 Orchestration (G5, phase 3; design only)

Extra sidecar routes, with the parent ↔ child mapping persisted in the plugin state dir
(the sidecar dies with its session):

| Route | Approval | Effect |
|---|---|---|
| `POST /agents {branch, harness, task}` | **required** (omac dialog → relay popup) | The host validates the branch regex and limits (max children, `OMAC_HERDR_DEPTH`), then `worktree.create` in the same repo, opens a pane, runs `launch.py start` with `OMAC_HERDR_PARENT`, waits for detection, and sends `agent.prompt` with the task. |
| `GET /agents` | none | Own children and their state. |
| `POST /agents/{id}/prompt` | none | `agent.prompt` to a child **only when it is idle** (herdr refuses when blocked). |
| `GET /agents/{id}/read` | none | `agent.read` (bounded). |
| `POST /agents/{id}/wait` | none | `agent.wait` (bounded timeout). |
| `POST /inbox` / `GET /inbox` | none | A child → parent mailbox. Messages are untrusted data. |

Code exchange goes through git only: worktrees share objects and refs, and omac keeps worktree
`hooks`/`config` read-only. **Blocked on omac#542** for the parent's main checkout. Until it is fixed, run
parents in a worktree too, or accept the risk explicitly.

## 5. Plugin manifest (sketch)

```toml
id = "omac-herdr"
name = "omac for herdr"
version = "0.1.0"
min_herdr_version = "0.9.5"
platforms = ["linux", "macos"]

[[actions]]   # start agent → popup picker (harness, placement) → launch.py start
id = "start-agent"
[[actions]]
id = "doctor"
[[actions]]
id = "install-skill"   # copies skill → ~/.config/agents/skills/herdr-bridge, runs `omac register` in a popup (user answers)
[[panes]]
id = "ask"             # relay popup
placement = "popup"
[[events]]
on = "worktree.created"   # offer to start an agent
```

## 6. herdr quirks we depend on or work around

- `herdr pane release-agent --source …` and `herdr plugin action invoke --plugin …` are broken in 0.9.5 (the CLI rejects its own options). Use the socket methods.
- **API focus changes steal input from an open popup.** Keystrokes then go to the newly focused pane. We never focus new panes while a decision is pending (`core.decision_pending`). To report upstream.
- Notifications are dropped (`no_foreground_client`) when no client is attached, so the blocked state is the durable signal.
- Popups are session-modal, return `ui_busy` while one is open, and wait for a client to attach.
- A stale popup survives its relay, so the relay must close it (§4.2).
- `resume_argv[0]` must be a bare command name (no path), with no apostrophes, ≤ 64 elements and ≤ 8 KiB.
- `HERDR_AGENT` is read from the process's environ block at exec time.
- A pane that reports `blocked` takes lifecycle authority until it is released.

## 7. Configuration

`$HERDR_PLUGIN_CONFIG_DIR/config.json` (JSON, not TOML: macOS's system Python is 3.9, which has no `tomllib`):

```json
{
  "default_harness": "claude-code",
  "relay": "auto",
  "placement": "tab",
  "omac_args": []
}
```

- `default_harness`: `claude-code` or `opencode`.
- `relay`: `auto` | `relay` | `observe` | `native` (auto: linux=relay, macos=observe).
- `placement`: where new agents open, `tab` | `split`.
- `omac_args`: allowlisted extra flags for `omac start|continue`: `--ephemeral-cache`, `--cache-scope=<global|config|workdir>`. Unknown keys and any other flag are rejected.

## 8. Repository layout

```
herdr-plugin.toml        plugin manifest (repo root = plugin root)
plugin/                  launch.py, ask.py, actions, herdr socket client (lib)
relay/                   zenity, osascript (executables, no extension)
skill/herdr-bridge/      SKILL.md, omac.yaml, scripts/sidecar.py, hooks/
tests/                   unittest: parsing, validation, argv building
e2e/                     Linux container (sshd + herdr + omac) + scripted remote client
notes/                   findings behind the design
mod/omac-herdr/          (planned, §12) Herdr app mod: main.js, mod.json, link-free
plugin/omac_herdr/frontends/  (planned, §12) TUI and Core adapters for relay/sidecar/launch
```

## 9. Testing

| Level | What | Where |
|---|---|---|
| Unit | zenity/osascript argv parsing, label round-trip, session-ID validation, resume argv rules, harness mapping, S3 path check | `python3 -m unittest`, local |
| Security | S1: the sandbox can't connect to the herdr socket or read `~/.config/herdr`. S3: relay/plugin dirs aren't writable from the sandbox. S4: the sidecar rejects foreign pane/source/argv fields. S6: a relay error means deny. | `e2e/` + local macOS probes |
| E2E Linux over SSH | local `herdr --remote` client → Linux container. Cases: network prompt allow/deny, late attach, timeout (stale popup closed), queued prompts, skill-route approval, session report → restart server → `omac continue` typed, detection under bwrap | `e2e/` |
| E2E macOS local | observe mode flags blocked and the native dialog still answers; detection under sandbox-exec | manual checklist |

## 10. Open questions

| # | Question | Plan |
|---|---|---|
| Q1 | Relay mode on macOS (parsing AppleScript `choose from list`) for macOS-over-SSH? | Deferred. Nobody SSHes into Macs in our use case. |
| Q2 | Is a placeholder `DISPLAY` for omac safe on Linux (needed for skill-route approvals)? Does it leak into the sandbox (allowlist) or confuse other tools? | Test in phase 1. Alternative: an upstream omac issue for a non-GUI chooser. |
| Q3 | ~~How to load the OpenCode hook~~ | Resolved: installed into `~/.config/opencode/plugins/` by `install-skill` (no supported alternative; see §4.3). |
| Q4 | Reporting `working`/`idle` takes lifecycle authority from screen detection. Report only the session, or state too? | Decided: session only. No `/state` route. |
| Q5 | ~~Is `HERDR_PANE_ID` stable across moves?~~ | Resolved: no. Resolve by `terminal_id` (§4.2). |
| Q6 | Where do the "who spawned whom" table and the child limits live, and how are they shown to the user? | Phase 3 design. In Herdr Core, the core's own `parent` links may serve. |
| Q7 | Do Claude Code's and OpenCode's OSC 7501 reports pass through the omac sandbox unchanged? | Spike (§12.7). Claude reports natively (verified outside omac). |
| Q8 | Does a relay child record (`id=omac`) roll up as `blocked` on tab/space without clobbering the agent's own root status? | Spike. |
| Q9 | Request transport to the mod on **remote** machines: watched files there, or `hc label` on the agent's terminal? | Spike: labels are live, machine-aware data in `terminals()`. |
| Q10 | Does the Herdr app ever re-run an agent's command by itself (e.g. on reboot or core loss)? The docs say a lost terminal "gets a shell…; its original command is never run again". | Verify in the spike. If true, restore can never resume unsandboxed. |

## 11. Phases

1. **Launch + relay** (TUI): G1, G2 (Linux relay, macOS observe), doctor, e2e harness. Done.
2. **Bridge** (TUI): herdr-bridge skill, session/resume (G3, G4), install-skill action, worktree offer. Done; verified with Claude Code (e2e) and OpenCode v2.3.2 (macOS, manual).
2b. **Herdr app / Core front end** (§12): spike, then shared-core refactor, mod, core adapters, doctor and e2e for Core. G6.
3. **Orchestration**: G5 in both front ends, after omac#542 or with parents in worktrees.
4. **Polish**: marketplace packaging (herdr plugin + Herdr mod gallery), docs, config UI.

## 12. Herdr app + Herdr Core front end (design)

### 12.1 What is different

| | herdr TUI | Herdr app + Herdr Core |
|---|---|---|
| Process model | one server owns workspaces/tabs/panes | `herdr-core` runs every terminal and keeps it alive while the app is closed or updating; the app is one client |
| Extension point | plugin: argv commands + `herdr-plugin.toml` | **mod**: JavaScript (gpui-kit) in `~/.config/herdr-app/mods/<name>/` with `main.js` + `mod.json`, trusted code |
| Control API | socket JSON API, `herdr` CLI | `hc` CLI / core socket (`hc schema`: OpenRPC); app commands via `run()` in mods, `herdr-app` CLI |
| Agent status | detection from the screen + reports via the socket | **only** what the program reports with **OSC 7501** (`ESC ]7501;state=…:id=…:kind=…:app=…:title=<b64>:msg=<b64> ESC \`), stored per terminal. No screen guessing. |
| Decision UI | plugin popup | mod `openOverlay({kind: "dialog"})`, `notify({…, action})`, `setBadge`, `playSound("blocked")` |
| Restore | the server re-types a reported `resume_argv` | terminals survive app restarts and `hc server restart`; a terminal lost to a crash/reboot "gets a shell in its last folder; its original command is never run again" |
| Sub-agents | none built in | `hc run` records `parent`; `hc send`/`hc wait`; the app shows sub-agents under their parent |
| Identity of "my terminal" | pane id (changes on move) → terminal id | `HC_TERMINAL_ID` (an address like `t7`, stable; `machine/t7` remotely) |

### 12.2 Shared core (no change in behaviour)

`launch.py`, `core.py` (harnesses, validation, resume argv, placement checks), the relay's dialog
parsing and fail-closed rules, the reaper, and the herdr-bridge sidecar's request validation are
front-end independent. Front-end specific code moves behind a small adapter interface:

```
FrontEnd
  detect(env) -> "tui" | "core" | None        # HERDR_SOCKET_PATH vs HC_TERMINAL_ID/HC_TERMINAL_SOCKET
  flag_blocked(title) / release()             # TUI: pane.report_agent; Core: OSC 7501 child record
  ask(request) -> label | None                # TUI: plugin popup; Core: request for the mod (§12.4)
  report_session(params)                      # TUI: report_agent_session + resume_argv; Core: store only (§12.5)
```

The launcher picks the adapter from the environment it starts in, and passes the result to the
relay and the sidecar through `OMAC_HERDR_FRONTEND` (an `OMAC_*` variable: visible to, but not
settable by, the sandbox).

### 12.3 Launch (G1)

- The mod adds command-palette entries (`mod.json` `"palette"`): **omac: start Claude Code**,
  **omac: start OpenCode**. Each opens a new tab in the focused space's folder running
  `python3 <plugin>/plugin/launch.py start <harness>`, started through the app (`run("tab.new", …)`
  or `hc run --keep --label herdr.space=<id> --label herdr.tab=<id> --cwd <folder> -- …`) so the
  terminal belongs to that tab.
- Optional: `programs.json` entries (`"omac-claude": {"name": "Claude (omac)", "run": […]}`) so the
  app's own "new agent" menu offers sandboxed agents. This needs the launcher as a real program on
  PATH (the app does not expand aliases).
- Detection is not needed: status is whatever the agent reports with OSC 7501 (Claude Code does so
  natively). Q7 checks that these reports survive the sandbox.

### 12.4 Decisions / approvals (G2)

The relay keeps its job (stand in for `osascript`/`zenity`, parse, fail closed). Only the UI changes:

1. **Flag:** the relay runs in omac's supervisor, which shares the agent's terminal. It writes an OSC 7501
   **child record** to that terminal, `ESC ]7501;state=blocked:id=omac:kind=permission:app=omac:msg=<b64 title> ESC \`,
   and clears it afterwards. A child record (`id=omac`) does not overwrite the agent's own root status (Q8).
2. **Ask:** the relay writes the request file into the plugin state dir (as now), then signals the mod.
   Options (Q9): (a) the mod watches the requests folder (`watchFolder`, local only), or (b) the relay
   labels its terminal (`hc label $HC_TERMINAL_ID omac.request=<id>`). Labels arrive in the mod's live
   `terminals()` data, also for remote machines, without polling.
3. **Show:** the mod (one copy, `place: "none"`) opens a dialog overlay with the decision. It reads the
   request **only from the host state dir** on that machine (`readTextFile(path, {on: machine})`), never from
   labels or terminal output (S5). It shows harness, space/tab and workdir, and offers Enter = default (Deny)
   and Esc = cancel. It also calls `notify` (with an action that focuses the agent), `playSound("blocked")`
   and `setBadge`.
4. **Answer:** the mod writes the answer file (local: `writeTextFile` is limited to `~/.config/herdr-app`, so it
   uses `exec("python3", [<plugin>/plugin/answer.py, …], {on: machine})`). The relay prints the label for omac.
5. Queueing, timeouts, the reaper and expiry work as in the TUI version: one dialog at a time, the dialog
   closes itself when the relay is gone.

### 12.5 Session and restore (G3, G4)

- The core keeps agents alive across app restarts and `hc server restart`, so routine restarts need no resume.
- After a crash or reboot the terminal keeps its address and gets **a plain shell**. The app never re-runs the
  original command (Q10 verifies this), so it cannot resume an agent unsandboxed.
- The sidecar keeps storing the last session per terminal (keyed by `HC_TERMINAL_ID`). For a terminal that came
  back as a shell, the mod offers **Resume sandboxed session**. That runs our launcher (`launch.py resume …`) in
  that terminal via `hc send`, and only after the user clicks it.
- In Core mode the sidecar needs no core access at all: it reports nothing, it only stores. That is a smaller
  attack surface than the TUI version.

### 12.6 Orchestration (G5)

Herdr Core already has parent/child terminals, `hc send` and `hc wait`. Inside omac the agent cannot reach `hc`
(S1, verified). The herdr-bridge routes of §4.6 map onto `hc run --parent <agent>` (always through
`launch.py start`), `hc send`, `hc wait` and `hc read`, restricted to the caller's own children.

### 12.7 Spike (before building)

1. Run `omac start claude-code` in a Herdr Core terminal and check that its OSC 7501 reports reach `hc get`.
   Repeat for OpenCode (Q7).
2. Write a 7501 child record from a host process attached to the same TTY. Check the tab/space roll-up and
   that the agent's own root record survives (Q8).
3. Minimal mod: a palette entry plus a dialog fed by a request file. Try both transports, locally and with a
   remote machine (Q9).
4. Kill the core or the terminal process the way a crash would. Confirm the terminal comes back as a shell, not
   re-run (Q10).
5. Doctor probes for Core: `HC_*` env, both sockets, and `~/.config/herdr-app/mods` writability from the sandbox.

### 12.8 Testing

- Unit: adapter selection, OSC 7501 encoding (base64 fields, `id=omac`), request/answer files.
- Mod: `herdr-app check mod/omac-herdr` in CI-like runs (loads and renders once; `checking()` guards side effects).
- E2E: a local Herdr Core in the Linux container (`hc server start`, no app) for the relay, sidecar and resume
  paths. The mod UI is checked manually on macOS (the app is a GUI).
