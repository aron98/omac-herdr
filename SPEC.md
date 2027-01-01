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
| G5 | Sandboxed agents can spawn sandboxed worktree agents in the same repo and exchange messages with them. |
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
| **omac-herdr skill** (`skill/omac-herdr/`, mount `herdr-bridge`; called herdr-bridge before 0.4) | sidecar on host; `SKILL.md` + hook files read by the sandbox | each harness's own skill dir (`~/.claude/skills/omac-herdr/`, `~/.config/opencode/skills/omac-herdr/`), registered globally per harness. omac runs the sidecar from the snapshot taken at registration (`~/.config/omac/skills-v2`, sandbox: read-only), so an agent editing its skill dir changes nothing on the host (omac reports drift) | Narrow agent → herdr channel (session, orchestration). The harness must see `SKILL.md`: Claude Code doesn't read omac's shared `~/.config/agents/skills`. |
| **hooks** (`skill/omac-herdr/hooks/`) | inside the sandbox | the skill dir (read-only) | A Claude settings file passed with `--settings`, and an OpenCode plugin. They call the sidecar through the facade. |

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
   - the profile's `auto_approve` flags (§7), then `--model`/`--effort` for Claude Code (below)
5a. **`--model ID` and `--effort LEVEL`** (`start` only, each at most once): the model and the reasoning
   effort, for both harnesses, e.g. `omac-herdr start claude-code --model opus --effort high` or
   `omac-herdr start opencode --model anthropic/claude-sonnet-4-5 --effort high`. (They replace the
   unreleased 0.5.0 draft's generic `--harness-arg`, and its per-harness allow-lists, which were removed.)
   - **Validation** (`core.validate_model`, `core.validate_effort`, `core.validate_launch_options`): each
     value is one string checked against a strict pattern before anything starts; anything else is refused
     with a message naming the option. Model: `[A-Za-z0-9][A-Za-z0-9._/:@-]{0,127}`, i.e. letters, digits
     and `. _ - / : @`, at most 128 characters, plus an optional `#variant` (`[A-Za-z0-9][A-Za-z0-9._-]{0,31}`).
     Claude Code refuses a `#variant` (use `--effort`); OpenCode needs `provider/model`. Effort, a fixed
     set per harness: Claude Code `low`, `medium`, `high`, `xhigh`, `max` (`claude --help`, 2.1.332);
     OpenCode `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` (see below). The first character
     of either value is a letter or digit, so a value can never be read as a flag, and it never reaches a
     shell (S2). The launcher parses with `allow_abbrev=False` (`--mod opus` is an error, not `--model`),
     and giving an option twice is an error, not "the last one wins". Model names with other characters
     (for example Claude Code's `[1m]` suffix) are refused for now.
   - **Claude Code**: `--model ID` and `--effort LEVEL` on its command line, after `--settings` and the
     profile's `auto_approve` flags and before a helper's prompt (validated again in `core.harness_args`).
     Both take exactly one value.
   - **OpenCode** (spike S7 in the Herdr Project Dashboard repository): its interactive command (v2.3.2)
     has no model flag (`opencode --model x` prints the usage and exits), so nothing is added to its
     command line. The launcher puts the validated values in `OMAC_HERDR_MODEL` / `OMAC_HERDR_EFFORT`
     (and removes any inherited ones); `omac.yaml` passes them to the host-side sidecar only
     (`env_passthrough`; the sandbox never sees them). The sidecar validates them again and reports them on
     `GET /launch` (`approval: none`, §4.3). The OpenCode plugin fetches that in `setup(ctx)` (1.5 s
     timeout) and, when a model is set, calls
     `ctx.agent.transform(t => … t.update(id, a => { a.model = {providerID, id, variant} }))` for every
     **visible primary agent** (`mode: "primary"` and not `hidden`: build, plan, and the person's own
     primary agents). Hidden agents (title, summary, compaction) and subagents keep their own model;
     `mode: "all"` agents are left alone too. A primary agent that sets its own `model` in the person's or
     the project's config is overridden, as intended. Every error (no sidecar, an older sidecar without
     `/launch`, a timeout, a bad value, an agent API that changed) is caught, and OpenCode keeps its own
     default model. Needs OpenCode's v2 plugin API (`setup(ctx)`); OpenCode v1 ignores the options.
   - **OpenCode effort** = the model's **variant**. OpenCode's model references are
     `provider/model#variant`, and a model's variants are its request presets, named after the reasoning
     effort (seen with v2.3.2: `none`, `low`, `medium`, `high`, `xhigh`, `max`, depending on the model).
     So `--effort high` sets `variant: "high"`; `--model p/m#high` does the same and can name any variant
     the model defines. Giving both is refused, and `--effort` without `--model` is refused (a variant
     belongs to a model). A level the chosen model has no variant for is ignored by OpenCode: it falls
     back to the model's default variant, with no error (checked).
   - **Checked with OpenCode v2.3.2** (isolated `XDG_*` folders, private server, six one-line prompts;
     the last end-to-end run used the real plugin and sidecar inside `omac sandbox run`):
     - OpenCode does **not** await an async `setup()` before it serves agents: during a slow setup,
       `/api/agent` returns them without the model, and the transform applies when `setup` resolves. The TUI
       picks the change up live, so a task **typed in after start** (as herdr and the Herdr Project Dashboard
       send it) uses the model, also when setup took 3 s. A prompt passed with `--prompt` at start, before
       setup finished, used the default model (only helper agents start with `--prompt`, and they take no
       model). That is why the fetch comes first in `setup` and the timeout is short. Limitation: a task
       typed within the first moments, before the plugin has its answer, can still use the default model.
     - `t.list()` returns all agents: build and plan, the subagents (general, explore) and the hidden
       primary agents (compaction, title, summary); hence the `hidden` filter. Switching agents with
       Shift+Tab keeps the model and its variant (the footer showed `Plan · <model> · high`).
     - Subagents keep their own model: an `explore` subagent configured with another model ran on it,
       with its default variant, while the root session used the chosen model and variant `high`.
     - The real `omac start` (with approval prompts) was not run; the plugin, the sidecar and omac's
       kernel sandbox were run together with `omac sandbox run`, as in the spike. With the sidecar
       unreachable, the TUI kept the config's default model.
   - **Resume**: the values are stored in the agent's record (host state, §4.6) and applied again, validated
     again, when the agent is resumed (§4.4). A stored value that no longer passes is dropped with a warning
     (an OpenCode effort goes with its model); the agent resumes without it and never fails in a loop.
     Helper agents (`--child`) refuse both options and don't inherit them: their argv comes only from their
     approved record. The herdr TUI actions and the Herdr app's palette and `programs.json` entries start
     agents without them.
5b. **`--sandbox-profile NAME`** (`start` only, at most once): omac's sandbox profile for this agent, i.e. the
   grants file `<omac config dir>/sandbox-profiles/NAME.json`, passed on as `omac start <harness> --profile NAME`.
   Two other options have similar names: our own `--profile` picks an orchestration profile (§4.6, §7), and omac's
   `--sandbox` picks a launcher entry (never passed by us). The name decides how strong the sandbox is, so unlike
   `--model` it is **never dropped**: if it can't be applied, nothing starts (G0).
   - **Validation** (`core.validate_sandbox_profile`): a plain file name, `[A-Za-z0-9][A-Za-z0-9._-]{0,127}`, not
     ending in `.json` or `.pages` (in any case; `NAME.pages.json` holds omac's learned decisions). So it is never
     a path or a flag, and it never reaches a shell (S2). omac itself refuses a file that doesn't exist, and the
     option together with a launcher entry that isn't omac's own sandbox.
   - **omac without the option:** the launcher runs `omac start --help` (`omac continue --help` on resume) and looks
     for omac's `-profile` option with a value, as Go's flag package prints it. If it isn't listed, or omac doesn't
     answer, the launcher refuses and names the omac option it needs. omac is only asked when a profile is set.
   - **Resume** (§4.4): the name is stored in the agent's record (host state, not reachable from the sandbox) and a
     resumed agent gets it again: `omac continue <harness> --profile NAME -s <id>`. The launcher **refuses to
     resume** when the stored name is invalid; when omac lacks the option; when `--agent-id` names a record that is
     missing or unreadable (the profile is then unknown; this also holds for agents that had none); and, without an
     `--agent-id`, when a recorded agent of the same harness in the same folder had a sandbox profile. A record
     without the field (from before this option, or started without it) resumes as before, with omac's default.
     `resume --last` outside Herdr Core finds the record in Herdr Core's state dir and copies it.
   - **Helper agents** get the profile of the agent that started them (§4.6) and can't choose one.
   - **`--dry-run`** shows it in `argv` and as `sandbox_profile`; `start --help` lists the option, so callers can
     detect it.
   - **Not taken by** the herdr TUI actions, the Herdr app's palette and `programs.json` entries (they start agents
     without it, also on remote machines; `omac-herdr start … --sandbox-profile NAME` works in a terminal there, with
     a profile on that machine), `setup`, and `doctor`: its sandbox probes check omac's **default** profile only.
     A profile is the user's own grants file: one that grants our state dir, the plugin or herdr's sockets breaks
     S1/S3 and the protection of the records. The countdown of network decisions (§12.4a) also reads the default
     profile's timeout; omac's own timer decides.
6. If `omac start` refuses (unregistered or changed skill, missing config), the pane shows omac's
   own message. The launcher adds a one-line hint pointing at `omac-herdr: doctor`.
   Nothing is auto-registered.

### 4.2 Decisions / approvals (G2)

omac shows decisions by running `osascript` (macOS) or `zenity`/`kdialog` (Linux) by bare
name. The launcher puts `relay/` first on omac's PATH.

| Platform | Mode | Behaviour |
|---|---|---|
| Linux | **relay** (default) | Parse the zenity argv: either `--list` with one column (network prompts, protected files) or `--radiolist` with pairs (skill-route approvals). Then: (1) write a request file to the plugin state dir; (2) report `pane.report_agent state=blocked` with message = dialog title; (3) `notification.show` (best effort: dropped with no client); (4) `plugin.pane.open` the popup, retrying while `ui_busy` or no client; (5) wait for the answer file; (6) print the label and exit 0, or exit 1 = Cancel; (7) always release the pane (`pane.release_agent`) and close our popup if it is still open. |
| macOS | **relay** (default since 2026-11-28) | Strictly parse omac's `choose from list` AppleScript (`relay.parse_osascript`) and relay it like Linux. Anything that doesn't match exactly falls back to **observe**: report blocked, run the real `/usr/bin/osascript` with identical argv, pass its answer through, release. Other `osascript` calls pass through untouched. |
| any | **observe** (opt-in) | Keep omac's native dialogs; herdr only flags the agent as blocked. |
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
  (`hasDisplay()`). Without a display the launcher sets a placeholder `WAYLAND_DISPLAY` for omac
  (Q2), so these approvals are relayed too, also over SSH.

### 4.3 State and session reporting (G4)

The herdr-bridge sidecar (one per `omac start`, so one per pane) gets via `env_passthrough`:
`HERDR_SOCKET_PATH`, `HERDR_PANE_ID`, `OMAC_HERDR_HARNESS` (and the others in `omac.yaml`, including
`OMAC_HERDR_MODEL`/`OMAC_HERDR_EFFORT`, §4.1 step 5a). Without `HERDR_SOCKET_PATH` (omac
started outside herdr) every route is a no-op `204`.

Routes (bare paths; mount `herdr-bridge`; all `approval: none` because they only affect the
agent's own pane):

| Route | Body | Validation | herdr call |
|---|---|---|---|
| `GET /status` | – | – | health |
| `GET /launch` | – | OpenCode only: `OMAC_HERDR_MODEL`/`OMAC_HERDR_EFFORT` validated again (§4.1 step 5a); an invalid value is reported as `null` | none; answers `{"model", "effort"}` for the OpenCode plugin |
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
  (no `parentID`) on `session.created`/`session.updated`/`chat.message`, and applies the model chosen
  with `--model`/`--effort` (§4.1 step 5a). That folder is
  agent-writable, so the hook is untrusted (S7): a changed hook can ignore or change the model, which the
  agent can do anyway in the TUI; the model is not a security property (see issue #9 for the folder itself). Tested by unit tests only: the e2e container has no
  OpenCode.
- herdr's own official integrations, if the user installed them, no-op inside the sandbox (env
  stripped, verified). We don't uninstall them, but `doctor` mentions them.

### 4.4 Restore (G3)

- herdr prefers a reported `resume_argv` over its built-in `claude --resume` (verified). On
  restore it types the command into the pane's shell. `launch.py resume` re-applies the same env
  as §4.1 and `exec`s `omac continue <harness> -s <id>` in `--workdir`, with the `--model`/`--effort`
  stored in the agent's record (§4.1 step 5a) when `--agent-id` names one (each dropped, with a warning, if it
  no longer validates) and its `--sandbox-profile` (§4.1 step 5b; **refuses** to resume if that can't be applied or
  the record is gone). `resume` itself takes none of these options.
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

### 4.6 Orchestration (G5, phase 3)

A sandboxed agent (the **parent**) can start sandboxed helper agents (**children**), each in its own git
worktree on its own branch of the same repo, give them work, read and wait for them, and receive messages
from them. Code moves only through git: worktrees share objects and refs.

**Who is who.** The launcher gives every agent an id (`[a-z0-9]{10}`) and a record in the state dir
(`agents/<id>.json`: parent, depth, profile, harness, branch, worktree, front-end handle). The id reaches the
agent's sidecar as `OMAC_HERDR_AGENT_ID` (env passthrough, set on the host, not visible to or changeable
by the sandbox). A request's identity is therefore always the sidecar's own agent; the request body never
names the caller. Resume keeps the id (`launch.py resume … --agent-id`), so a resumed child is still a child
and keeps its depth.

**Profiles** (config `profiles`, chosen per start with `--profile`, inherited by children) set `max_children`
(live children per parent, default 3), `max_depth` (default 1: children can't spawn) and `harnesses`. Depth
and profile come from the record, never from the request.

**Sandbox profile.** A helper never gets a wider sandbox than the agent that started it (G0): a child's record
always copies the parent's omac sandbox profile (`start --sandbox-profile`, §4.1 step 5b), whatever the request
says, and the confirmation shows it. Our own sandboxed commands in the child's worktree (the checkout, `git status`)
run in that profile too, because git filters are code the parent can write. If the parent's recorded name is
invalid, the spawn is refused (`409`); if omac can't apply it, the child is not started and becomes `failed`.
Requests can't name a profile.

**Routes** (herdr-bridge sidecar). The sidecar only forwards validated fields to `plugin/orchestrate.py`
(trusted, outside the sandbox, S3), which does all the work. omac's facade answers within 30 s, so nothing
blocks longer than 25 s.

| Route | omac approval | Effect |
|---|---|---|
| `POST /agents {branch, harness?, task}` | none (we ask, see below) | Validate, record a pending child, return `202 {id}` at once. In the background: **our** confirmation dialog, then the worktree, then the child's pane/terminal. |
| `GET /agents` | none | Own children: id, branch, worktree, state (`awaiting-approval`, `denied`, `starting`, `idle`, `working`, `blocked`, `done`, `exited`, `failed`). |
| `POST /agents/{id}/prompt {text}` | none | Own child only, and only when it is idle (herdr `agent.prompt` / `hc send --if idle` refuse a blocked agent). |
| `GET /agents/{id}/read?lines=N` | none | Own child's recent screen text (N ≤ 200). Untrusted data. |
| `POST /agents/{id}/wait {timeout ≤ 25}` | none | Until the child is idle/done/blocked/exited or the timeout. |
| `POST /agents/{id}/stop {remove_worktree?, discard_changes?}` | none | Close the child's pane/terminal. With `remove_worktree`: check the worktree **inside the sandbox** (`git status` runs the repo's clean filters), then `git worktree remove --force` on the host (hooks/fsmonitor off; `--force` skips git's own host-side status). Uncommitted changes: `409` with the list; with `discard_changes`, `202` and our dialog (**Discard** / **Keep**, default Keep). The branch always stays. |
| `POST /inbox {text}` | none | Child → its parent's mailbox (≤ 4 KiB per message, ≤ 50 queued). |
| `GET /inbox` | none | Parent reads and empties its mailbox. Messages are untrusted data. |

**Confirmation.** omac's approval dialog shows only method and path (not the branch or task) and offers
"always", so the route is `approval: none` and the orchestrator asks itself, through the same decision UI as
omac's prompts (S5): title `omac-herdr: start a helper agent`, the parent, harness, branch, worktree path and
the task text, choices **Allow** / **Deny** (default Deny), 120 s, then deny. Nothing is remembered.

**Worktree creation without running repo code.** herdr's `worktree.create` (and a plain `git worktree add`)
run the repo's hooks and config on the host. Under omac#542 a parent in a normal checkout can write
`.git/hooks` and `.git/config`, so that would let a sandboxed agent run code unsandboxed by asking for a child.
The orchestrator therefore runs only

```
git -c core.hooksPath=<empty dir> -c core.fsmonitor=false … worktree add --no-checkout -b <branch> <path> <parent HEAD>
```

(command-line config beats repo config; `--no-checkout` runs no checkout, so no smudge filters), and the files
are checked out by the child's launcher **inside the sandbox** (`omac sandbox run -- git reset -q --hard`), where
filters run sandboxed. The worktree lives at `~/.herdr/worktrees/<repo>/<branch slug>` (herdr's layout), outside
the parent's workdir; omac keeps a linked worktree's `hooks`/`config` read-only for the child. #542 still
affects the parent's checkout (the user's own git commands there); the confirmation says so when the parent
runs in a normal checkout.

**The child** starts through the launcher like any agent (S2): `launch.py start <harness> --child <id>`, which
checks that the record is approved and not yet launched, checks the files out, and passes the task as the
harness's initial prompt (`claude … <task>`, `opencode --prompt <task>`), so nothing is typed into a terminal.
TUI: `worktree.open` (no git hooks) and the command typed into the new workspace's shell, focus unchanged.
Core: `hc run --bg --parent <parent> --no-notify --outlive-parent --cwd <worktree>` in the parent's space.

**Never typed into the parent.** Children report through the mailbox only. Core children start with
`--no-notify`, so Herdr Core types no notes into the parent either (a note typed while the parent shows its own
permission prompt could answer it).

**Lifecycle.** Children outlive their parent. A child whose agent exits takes its pane with it (TUI: the launcher
is `exec`ed in the shell; Core: `hc run --rm`). The parent (or the user) stops children and removes their
worktrees with `/stop`; nothing is removed automatically, branches never.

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
id = "install-skill"   # copies skill → each harness's skill dir, runs `omac register` in a popup (user answers)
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
- `core_icons`: Herdr Core only: show the sandboxed agents' own icons (pty proxy, §12.4a).
- `profiles`, `default_profile`: per-agent settings and orchestration limits (§4.6). Each profile may set
  `max_children` (0–10, default 3), `max_depth` (0–3, default 1), `harnesses` (default both) and `auto_approve`
  (default **true**: the harness's own permission prompts are skipped, Claude Code `--permission-mode
  bypassPermissions`, OpenCode `--auto`; omac's sandbox is the boundary, and omac's own prompts for network,
  protected files and skill routes still ask); missing keys take the defaults. Start and resume apply the same profile. A `default` profile
  always exists and can be overridden. Choose one per start with `omac-herdr start <harness> --profile <name>`;
  helper agents inherit it.

```json
{
  "default_profile": "default",
  "profiles": {
    "default": {"max_children": 2},
    "solo": {"max_children": 0, "auto_approve": false},
    "swarm": {"max_children": 6, "max_depth": 2, "harnesses": ["claude-code"]}
  }
}
```

## 8. Repository layout

```
herdr-plugin.toml        plugin manifest (repo root = plugin root)
plugin/                  launch.py, ask.py, actions, herdr socket client (lib)
relay/                   zenity, osascript (executables, no extension)
skill/omac-herdr/        SKILL.md, omac.yaml (mount herdr-bridge), scripts/sidecar.py, hooks/
tools/ace/               the ACE catalogue package: templates + sync.sh (not in release archives)
tests/                   unittest: parsing, validation, argv building
e2e/                     Linux container (sshd + herdr + omac) + scripted remote client
notes/                   findings behind the design
mod/omac-herdr/          (planned, §12) Herdr app mod: main.js, mod.json, link-free
plugin/omac_herdr/frontends/  (planned, §12) TUI and Core adapters for relay/sidecar/launch
```

## 9. Testing

| Level | What | Where |
|---|---|---|
| Unit | zenity/osascript argv parsing, label round-trip, session-ID validation, resume argv rules, harness mapping, `--model`/`--effort` patterns and refusals (start, resume, `--child`), `--sandbox-profile` (names, omac's `--help`, resume, lost records, helpers), Claude Code argv, OpenCode env and `GET /launch`, the OpenCode plugin's model transform and fallbacks (`node --test`), S3 path check | `python3 -m unittest`, local |
| Security | S1: the sandbox can't connect to the herdr socket or read `~/.config/herdr`. S3: relay/plugin dirs aren't writable from the sandbox. S4: the sidecar rejects foreign pane/source/argv fields. S6: a relay error means deny. | `e2e/` + local macOS probes |
| E2E Linux over SSH | local `herdr --remote` client → Linux container. Cases: network prompt allow/deny, late attach, timeout (stale popup closed), queued prompts, skill-route approval, session report → restart server → `omac continue` typed, detection under bwrap | `e2e/` |
| E2E macOS local | observe mode flags blocked and the native dialog still answers; detection under sandbox-exec | manual checklist |

## 10. Open questions

| # | Question | Plan |
|---|---|---|
| Q1 | Relay mode on macOS (parsing AppleScript `choose from list`) for macOS-over-SSH? | Deferred. Nobody SSHes into Macs in our use case. |
| Q2 | ~~Placeholder display for skill-route approvals on Linux?~~ | Resolved: in relay mode without a display, the launcher sets `WAYLAND_DISPLAY=omac-herdr-relay` for omac. omac's `hasDisplay` accepts it; unlike `DISPLAY` it is not on omac's sandbox env allowlist, so it never reaches the agent (e2e-verified). |
| Q3 | ~~How to load the OpenCode hook~~ | Resolved: installed into `~/.config/opencode/plugins/` by `install-skill` (no supported alternative; see §4.3). |
| Q4 | Reporting `working`/`idle` takes lifecycle authority from screen detection. Report only the session, or state too? | Decided: session only. No `/state` route. |
| Q5 | ~~Is `HERDR_PANE_ID` stable across moves?~~ | Resolved: no. Resolve by `terminal_id` (§4.2). |
| Q6 | ~~Where do the "who spawned whom" table and the child limits live?~~ | Resolved: agent records in the state dir, limits in config profiles (§4.6). |
| Q7 | Do OSC 7501 reports pass through the omac sandbox? | Claude: yes (§12.7). OpenCode: check in phase 2b. |
| Q8 | How does the relay flag "blocked" in the app? | Resolved: override the root record, re-assert, restore (§12.4). |
| Q9 | How does a decision reach the app? | Resolved. Local: the mod (`pane.split`). Remote: a labelled Herdr Core terminal in the agent's tab (§12.4 step 4). |
| Q10 | Does the app re-run agents by itself? | Documented no; crash test pending (needs a throwaway core, e.g. the e2e container). |
| Q11 | Does OpenCode report OSC 7501? If not, should the herdr-bridge hook emit it for OpenCode (through the TTY, as the relay does)? | Phase 2b. |
| Q12 | ~~Dock an always-running mod for remote requests?~~ | Not needed: remote decisions are terminals in the agent's tab. |

## 11. Phases

1. **Launch + relay** (TUI): G1, G2 (Linux relay, macOS observe), doctor, e2e harness. Done.
2. **Bridge** (TUI): herdr-bridge skill, session/resume (G3, G4), install-skill action, worktree offer. Done; verified with Claude Code (e2e) and OpenCode v2.3.2 (macOS, manual).
2b. **Herdr app / Core front end** (§12). Spike done (§12.7). To build:
    - front-end adapter layer (`detect`, `flag_blocked`, `ask`, `report_session`): TUI keeps today's behaviour;
    - Core relay: root-record override with re-assert and restore, request files in `~/.local/state/omac-herdr`, `herdr-app do mod.open`;
    - `mod/omac-herdr-ask` (from the spike prototype) plus `mod/omac-herdr` (palette entries: start Claude/OpenCode; "Resume sandboxed session" for terminals that came back as shells);
    - launcher started by `hc run --keep` with the app's space/tab labels; optional `programs.json` entries;
    - sidecar in Core mode: store sessions by `HC_TERMINAL_ID`, no core calls;
    - install action/script for the mods and the skill; doctor checks for Core (sockets, `HC_*`, mods dir, request dir);
    - e2e: headless Herdr Core in the Linux container (relay, sidecar, re-assert/restore, crash → shell, Q10); manual app checklist on macOS;
    - Q11 (OpenCode status).
2c. **Remote machines for the Herdr app** (WSL, SSH servers): decision terminals in the agent's tab, the
    `omac-herdr` command in `~/.local/bin` (palette entries and programs.json run it through a login shell, so
    they work in spaces on any machine), installer split into `--app` / `--agent`, doctor, e2e with a headless
    Herdr Core. Windows: app part only; agents run in WSL (CI runs the unit tests in WSL 2). Tested with the
    real Windows app (Windows 11, WSL2 Ubuntu 24.04).
3. **Orchestration** (G5), both front ends (§4.6): agent records and profiles, the spawn confirmation, worktrees
    created without running repo code, children started by the launcher with their task as the initial prompt,
    own-children-only prompt/read/wait, a child → parent mailbox. Not blocked on omac#542 (§4.6).
4. **Polish** (0.4.0): `cleanup` (doctor report + command: stale records, mailboxes, requests,
    sessions; helper worktrees that no longer run, clean ones only unless the user says yes; branches only
    reported); `setup` (installs omac visibly if missing: Homebrew, or the release `.deb` sha256-checked
    before `sudo dpkg -i`; then the rest; a startup notice when something is missing); releases (tag
    `vX.Y.Z` = `herdr-plugin.toml` version → GitHub release with the `git archive` tarball and its sha256);
    the e2e suite in CI; the skill renamed to `omac-herdr` (ACE's category prefix; mount unchanged); the ACE
    package (`tools/ace/sync.sh` → `ace-packages/skills/omac/omac-herdr`, install scripts that fetch the
    pinned release); profiles with `auto_approve`.
    0.5.0: `start --model ID --effort LEVEL` (§4.1 step 5a) for Claude Code (flags) and OpenCode
    (sidecar + plugin, spike S7), for the Herdr Project Dashboard's per-run model.
    Next release: `start --sandbox-profile NAME` (§4.1 step 5b), kept on resume and for helpers.
5. **Later:** herdr TUI on native Windows, Herdr mod gallery listing, config UI.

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

The relay keeps its job (stand in for `osascript`/`zenity`, parse, fail closed). Only the UI side changes.
Verified in the spike (§12.7):

1. **Flag the agent as blocked by overriding its root OSC 7501 record.** The app rolls up only the root
   record: a child record (`id=omac`) is stored by the core but never shown. The relay runs in omac's
   supervisor, which shares the agent's TTY, and writes to the terminal device (`/dev/tty`), because omac
   captures its stdout:
   - **Before:** read the agent's current root status (`hc get $HC_TERMINAL_ID`; the relay is host-side, so `HC_*` are in its environment).
   - **Flag:** write `ESC ]7501;state=blocked:kind=permission:app=<agent's app>:msg=<b64 "omac: …"> ESC \`.
   - **Hold:** re-assert it every 2 s while the decision is pending. The agent may report in between, and a `clear` from the agent wipes everything.
   - **After:** write back the saved status, but only if the root record is still ours (compare `msg`). Otherwise leave the agent's newer report alone.
   - **Side effect (verified):** a blocked root status makes Herdr Core send the **parent** agent a note (`<hc>t17 … is blocked (permission)`). That is useful for orchestration; a parent inside omac still cannot answer it (S1).
2. **Ask, local machine (verified):** the relay writes the request file into `~/.local/state/omac-herdr/requests/`
   (mode 0700, not readable from the sandbox, verified). Then it runs `herdr-app do mod.open --name omac-herdr-ask`,
   unless that overlay is already open (`herdr-app status` → `overlays`; `mod.open` toggles). The ask mod
   (`mod.json`: `"overlay": {"kind": "dialog"}`) reads the oldest unanswered request **from that folder**, shows it
   (harness, workdir, text, numbered choices; Enter = default (Deny), Esc = cancel), writes `<id>.json.answer`
   atomically and closes. When it opens with nothing left to ask, it closes itself.
3. **Attention:** the blocked root status already drives the app's own attention: the agents list, tab/space
   roll-up, and the app's "needs you" notification and sound. The ask mod adds `playSound("blocked")`.
4. **Remote machines (WSL, SSH servers added with `hc machine add`):** there is no `herdr-app` on the agent's
   machine. The relay starts the terminal decision UI (`ask.py`, the same as in the herdr TUI) with
   `hc run --no-parent --label herdr.space=<…> --label herdr.tab=<…>`, copying the agent terminal's own tab
   labels. The Herdr app shows a terminal with those labels **as a pane in that tab** and doesn't move focus
   (verified live). `ask.py` reads the request file on that machine, so the app never reads anything remotely.
   The relay closes the terminal afterwards (the reaper does it if omac killed the relay). An agent without tab
   labels (a background sub-agent) has nowhere to show the decision: denied at once. No docked watcher mod is
   needed (Q9 and Q12 resolved).
5. Queueing, timeouts, the reaper and expiry work as in the TUI version. The ask mod answers the oldest pending
   request; the relay re-opens it while its own request is pending and the overlay is closed.

### 12.4a Per-agent decisions, countdown and sandbox markers (user feedback, both front ends)

- **One decision pane per agent, in its own tab, without taking focus.** Relays of the same agent
  queue on a per-agent lock (`agent-<terminal>.lock`), so an agent never has more than one decision
  pane; different agents each get theirs. herdr TUI: `plugin.pane.open {placement: split,
  target_pane_id: <agent pane>, direction: down, focus: false}`, with the session-modal popup only as
  a fallback. Herdr app: `pane.split` plus restoring focus (below).
- **Countdown.** Requests carry a `deadline` (created + omac's timeout for that dialog: the network
  `prompt_timeout_secs` from omac's default sandbox profile, 300 s for protected files, otherwise
  60 s). Both decision UIs count down; omac's own timer is what decides.
- **Same controls in both front ends:** hover highlights a choice (TUI: mouse movement reporting,
  mode 1003, forwarded by herdr); click a choice = answer it; its key (1-9, then a, b, …)
  selects it and Enter confirms; Enter alone = default (deny); Esc/q = cancel. The TUI pane draws
  on the alternate screen at fixed rows and enables SGR mouse reporting, so herdr forwards clicks;
  a left-button press (with or without its release in the same read) is the only multi-byte input
  accepted. Input arriving as a burst (paste, or text typed into
  the pane by a program) is ignored, so injected text can never answer a decision (it once did, in a
  test: see findings).
- **Explicit state dir.** The launcher passes `OMAC_HERDR_STATE_DIR` and the relay uses it: omac sets
  its own `XDG_STATE_HOME` for OpenCode v2, which made the decision UI look in the wrong folder.
- **Sandboxed agents are marked** in the herdr TUI with the display name "Claude Code (omac)" /
  "OpenCode (omac)" (`pane.report_metadata display_agent`; the TUI draws text, not icons).

Herdr app details:

- **Decisions don't block the whole app.** The relay splits the decision as a pane **into the
  waiting agent's own tab** (`herdr-app do pane.split {direction: down, pane: <agent pane>, mod:
  omac-herdr, props: {request}}`). `pane.split` takes focus, so the relay focuses the previous pane
  again right away. The agent's blocked status ("!") points the user there. The relay closes the
  pane when the decision ends (the reaper closes it if omac killed the relay). Agents without a
  pane (background sub-agents) fall back to the app-wide dialog.
- **Sandboxed agents look different.** In Herdr Core the launcher runs omac on a small
  pseudo-terminal proxy (`ptyproxy.py`) that rewrites only the `app=` field of the agent's
  OSC 7501 reports (`claude-code` → `omac-claude-code`, `opencode` → `omac-opencode`).
  `programs.json` entries (merged by the installer) give these names their own label
  ("Claude Code (omac)") and a "behind bars" icon, and a `run` command so they appear in the
  app's own new-agent menu. Config `core_icons: false` turns the proxy off. Not used for the
  herdr TUI, whose process-based detection needs the agent in the foreground.

### 12.5 Session and restore (G3, G4)

- The core keeps agents alive across app restarts and `hc server restart`, so routine restarts need no resume.
- After a crash or reboot the terminal keeps its address and gets **a plain shell**. The app never re-runs the
  original command (documented in the app's AGENTS.md and `hc keep --help`; not crash-tested, because that would
  mean killing the user's live core), so it cannot resume an agent unsandboxed.
- The sidecar keeps storing the last session per terminal (keyed by `HC_TERMINAL_ID`). For a terminal that came
  back as a shell, the mod offers **Resume sandboxed session**. That runs our launcher (`launch.py resume …`) in
  that terminal via `hc send`, and only after the user clicks it.
- In Core mode the sidecar needs no core access at all: it reports nothing, it only stores. That is a smaller
  attack surface than the TUI version.

### 12.6 Orchestration (G5)

Herdr Core already has parent/child terminals, `hc send` and `hc wait`. Inside omac the agent cannot reach `hc`
(S1, verified). The orchestrator (§4.6) maps the routes onto `hc run --bg --parent <agent> --no-notify
--outlive-parent` (always running `launch.py start --child`), `hc send --if idle`, `hc get` and `hc read`, for
the caller's own children only (from our records; the core's `parent` link is shown in the app but not
trusted for access). Verified with the Herdr app (macOS): a child terminal labelled only with the parent's
`herdr.space` appears as a subpane of the parent.

### 12.7 Spike results (2026-11-27, live Herdr Core 0.1.22 + app, macOS)

| Q | Result |
|---|---|
| Q7 | ✅ Claude Code under `omac start claude-code` reports OSC 7501 natively; the core showed `blocked/permission "trust this folder"`, then `idle`. No `HC_*` needed. (OpenCode: not yet checked.) |
| Q8 | ❌ Child records (`id=omac`) are stored under `records` but **not** rolled up by the app. ✅ Overriding the root record to `blocked` and restoring it works (app showed `blocked` → `idle`). An agent's `clear` wipes child records too. |
| Q9 | ✅ Local: relay → request file → `herdr-app do mod.open` → dialog mod reads the state dir → user clicked → `Allow once` in the answer file. ❌ An undocked watcher mod never runs. Remote: deferred (§12.4 step 4). |
| Q10 | 📄 Documented: lost terminals get a shell and are never re-run. Not crash-tested. |
| S1/S3 | ✅ Sandbox: no `HC_*`, neither socket connectable, `~/.config/herdr-app` (incl. `mods/`) not writable, `~/.local/state/omac-herdr/requests` not readable. |

The prototype ask mod is kept in `spike-mod/omac-herdr-ask/`.

### 12.8 Testing

- Unit: adapter selection, OSC 7501 encoding (base64 fields, `id=omac`), request/answer files.
- Mod: `herdr-app check mod/omac-herdr` in CI-like runs (loads and renders once; `checking()` guards side effects).
- E2E: a local Herdr Core in the Linux container (`hc server start`, no app) for the relay, sidecar and resume
  paths. The mod UI is checked manually on macOS (the app is a GUI).
