# Findings (research + spikes, 2026-11-27)

herdr 0.9.5, omac 0.14 (macOS: Seatbelt; Linux: bwrap, Ubuntu 24.04 container).
V = verified by running it, C = read in code/docs, I = inference.

## Sandbox vs herdr
- V (macOS, `omac sandbox run`): `HERDR_*` env stripped; connecting to the herdr socket fails with `EPERM`; `~/.config/herdr` is neither readable nor writable; `~/.local/state/herdr`, `~/.local/state/omac` and `~/.local/bin` are not writable. Anything inside the workdir **is** writable.
- C: the herdr socket is mode 0600 with no auth or capability scoping. Any same-uid client can drive every pane (src/server/socket_paths.rs, src/platform/unix_common.rs). A separate herdr session/machine is **not** an isolation boundary.
- C: env allowlist inside the sandbox: `OMAC_*`, HOME, PATH, PWD, TMPDIR, LANG, LC_*, TERM, COLORTERM (+ harness vars) (omac internal/sandboxprofile/env.go:87-99).
- C: `~/.claude` is read+write inside the sandbox for the claude harness (omac internal/config/harness.go:332).
- V: regular checkout: `.git/hooks` and `.git/config` are writable from the sandbox (macOS `omac start --inner sh`, Linux `omac sandbox run`). Filed as TNG/oh-my-agentic-coder#542. Worktrees are protected (grants.go:273-330).

## Detection
- V (macOS): `omac sandbox run -- claude` is detected as `claude` without `HERDR_AGENT`. claude leads its own foreground process group under sandbox-exec.
- V (macOS): herdr showed `idle` while omac's network dialog was waiting. herdr can't see omac decisions.
- C: `HERDR_AGENT` is read from the process environ block (KERN_PROCARGS2 / /proc/pid/environ) and must be present at exec. bwrap `--new-session` leaves the TTY group, so it is needed on Linux.
- V (Linux): `HERDR_AGENT=claude` on the omac process made herdr report agent `claude`.

## omac decisions
- C: three decision kinds: network host prompt (supervisor; 11 options; default "Deny once"; 60 s), skill-route approval (facade; 5 options; 60 s), protected-file dialog (5 min).
- C: backends run by bare name via PATH: macOS `osascript`; Linux `zenity` then `kdialog`. Approval chooser additionally requires DISPLAY/WAYLAND_DISPLAY on Linux. No TTY fallback. No "pending" audit event (decisions are logged after the answer). A timeout is logged as `prompt:deny`.
- V (Linux, over SSH, no relay): `no dialog backend available; network prompt falls back to on_unavailable=deny`, a silent deny (INFO log only).
- V: argv formats:
  - macOS: `osascript -e 'choose from list {…} with title "…" with prompt "…" default items {"Deny once"} OK button name "Select" cancel button name "Cancel"'`, plus `display notification` for alerts.
  - Linux network: `zenity --list --no-markup --title T --text X --column Choice --width W --height H <labels…>`.
  - Linux approvals: `zenity --list --radiolist --title T --text X --column "" --column Decision --width W --height H (TRUE|FALSE label)…`.
- V (macOS): a PATH `osascript` shim answering "Allow once" → HTTP 200, "Deny once" → refused. The shim sees `HERDR_PANE_ID`.

## Relay over SSH (local client → Linux host via `herdr --remote`)
- V: popup visible on the remote client ~1 s after the request; pane `blocked` while waiting; Allow → HTTP 200; Deny → refused; pane released afterwards.
- V: prompt fired with no client attached → pane stays `blocked`; the popup appears ~1 s after the client attaches; the answer still works.
- V: no answer within 60 s → omac denies and the relay is killed. **The popup stays open (stale)**, so the next prompt would get `ui_busy`.
- V: a server started with `nohup herdr server` makes `herdr --remote` ask to restart it. Let the remote client start the server.

## Resume / restore
- C: omac has no own session id; `omac continue [harness] -s <id>` takes the harness-native id (claude UUID, opencode `ses_…`). **The harness defaults to opencode.**
- V: a host-side `report-agent-session --source custom:omac --agent claude … -- omac continue -s <id>` is persisted (`agent_resume` in session.json). After a server restart herdr **typed it into the restored shell**.
- C: precedence: reported `resume_argv` > built-in `claude --resume` (only for official `herdr:<agent>` sources). The stored command is dropped when the agent exits. Global switch only: `[session] resume_agents_on_restore`.
- C: rules: argv[0] is a bare command name, no apostrophes/control chars, ≤64 elements, ≤8 KiB.

## herdr UI pieces
- V: `pane.report_agent state=blocked` from a host process works without a detected agent; it rolls up to the workspace. `pane.release_agent` (socket) returns the pane to detection.
- V: `herdr pane release-agent --source …` CLI rejects its own option (0.9.5 bug).
- V: `notification.show` → `shown:false, reason:no_foreground_client` with no client; `shown:true` with a client.
- V: popup round trip: `plugin.pane.open {env: {...}}` passes env to the popup command; stdin input works; the popup has no `HERDR_PANE_ID`. State dir: `~/.local/state/herdr/plugins/<id>`.
- V: **focus steals popup input.** While a popup is open, `tab.create {focus:true}` (and likely any API focus change) moves keyboard input to the new pane even though the popup stays drawn. The user's "1⏎" went into an agent pane. `focus:false` keeps the input in the popup. Mitigation: never focus new panes while a decision is pending (`core.decision_pending`). Worth reporting to herdr: API focus changes bypass popup modality.
- V: `herdr plugin action invoke --plugin <id>` rejects its own option too (same CLI bug as release-agent). The socket method `plugin.action.invoke {plugin_id, action_id}` works.
- V: plugin action context includes `focused_pane_cwd`, `workspace_cwd`, `focused_pane_id`.
- V: the sandbox strips arbitrary env vars (e.g. `FAKE_URL`) before they reach the harness, as designed. Test fixtures must use files in the workdir.
- V (Linux, no display): `omac start` prints `notice: no dialog backend available; sidecar requests that need approval are denied`. That confirms SPEC Q2.
- C: installed plugins live under `~/.config/herdr/plugins/github-installations/` (not sandbox-readable).

## omac sidecars
- C: sidecars run unsandboxed on the host, one set per `omac start`. Env is built from scratch: base passthrough + `env_passthrough` + SIDECAR_PORT, SIDECAR_SKILL, OMAC_WORKDIR. No session id or harness is passed.
- C: the sandbox reaches the sidecar via `$OMAC_<MOUNT>_BASE` + `X-Omac-Facade-Token`. Global skills live in `~/.config/agents/skills/<name>` (read-only in the sandbox). Per-route `approvals` (`none` | `required`).
- C: workdir identity = resolved absolute path. Registration, cache and "always" approvals are per path, so a fresh worktree starts clean.
- V: `omac start` refuses on a changed global skill (`files changed since register`).

## Phase 2 (herdr-bridge)
- V: herdr rejects `resume_argv` with `resume_not_accepted` ("requires the reporter to hold the pane") until it has detected the agent in the pane. Claude's SessionStart hook fires before that, so the sidecar retries in the background.
- V (Linux e2e): skill installed and registered globally by the `install-skill` action → SessionStart hook (inline `--settings`) → sidecar → `report_agent_session` with the launcher resume command. After `herdr server stop` + reattach, herdr typed `python3 …/launch.py resume --harness claude-code --session <id> --workdir …` into the restored shell, which ran `omac continue claude-code -s <id>` and resumed the same session.
- V: sidecar logs live in `~/.local/state/omac/run/omac-*/logs/<skill>.log` on Linux (not `$TMPDIR` as the omac docs say).
- V: `herdr --remote` runs `ssh` by bare name from PATH, so the e2e client uses a wrapper with its own known_hosts.
- C: omac strips `OPENCODE_CONFIG`/`OPENCODE_CONFIG_DIR` in the sandbox (allowlisted only for its v2 service), and OpenCode has no config flag, so plugins must live in `~/.config/opencode/plugins/`.

- V: **pane ids change when a pane moves** (`w2:p2` → `w3:p1` on a move to a new workspace); `terminal_id` stays. `pane.get` does not accept a terminal id, so we resolve via `pane.list`.
- V/C: **a decision erased the resume command.** herdr drops a stored `resume_argv` when another source takes the pane (`reconcile_reported_resume`) and when the same source releases it (`forget_reported_resume_of`). Experiment: an agent that only reported kept its resume command; one that also went blocked → released lost it. Fix: same source + re-report after release.
- V: `worktree.created` gives the new worktree's path via the plugin context; herdr puts worktrees in `~/.herdr/worktrees/<repo>/<branch>`.
- V (macOS + Linux): the doctor's live probes (`omac sandbox run` in an empty temp dir) confirm the plugin, state dir and skill dir are unwritable from the sandbox, with no `HERDR_*` env and no socket access.

- V (macOS, OpenCode v2.3.2): after the v1/v2 hook fix, OpenCode's session was reported and herdr restored the pane through `launch.py resume --harness opencode` (manual test).
- V: the first OpenCode hook never fired: v2 calls `setup(ctx)` and streams events via `ctx.event.subscribe()`. The v2 runtime's event shape is `{type, data: {sessionID, …}}`, while the SDK types say `properties.info`. omac may expose a global skill as `OMAC_G_<MOUNT>_BASE`.

## Herdr app + Herdr Core (`hc` 0.1.22)
- C: a separate product from the herdr TUI. `herdr-core` runs every terminal (they survive app restarts and `hc server restart`); `Herdr.app` is a client. A lost terminal (crash, reboot) "gets a shell in its last folder, with the same address; its original command is never run again".
- C: extension point = **mods**: JavaScript (gpui-kit, native UI) in `~/.config/herdr-app/mods/<name>/` (`main.js`, `mod.json`). Trusted code: `exec` (also `{on: machine}`), `hc(args)`, `fetch`, `readTextFile`, `watchFolder` (local), dialogs/popups (`openOverlay`), `notify` with click actions, `setBadge`, palette entries, live `agents()`/`terminals()`/`spaces()`. Docs: `~/.config/herdr-app/AGENTS.md`, types in `herdr.d.ts`.
- C: agent status comes **only** from OSC 7501 reports (`ESC ]7501;state=…:id=…:kind=…:progress=…:app=…:title=<b64>:msg=<b64> ESC \`, herdr-core `src/status.rs`). The core does not guess from screen text. Records are keyed by `id`; the root record is the program's status.
- V: Claude Code reports OSC 7501 natively (`hc get` → `reported: true`, no hooks in `~/.claude`).
- V (macOS): from inside `omac sandbox run`, no `HC_*` env, and neither `~/.local/state/herdr-core/default/default.sock` nor `~/.config/herdr-app/herdr-app.sock` is connectable.
- C: sub-agents: `hc run` records `parent`; `hc send`, `hc wait --children`. Terminals are addressed as `t7` / `machine/t7`; `HC_TERMINAL_ID` is the terminal's own address.

### Spike (live Core 0.1.22 + app, macOS)
- V: Claude Code under `omac start claude-code` reports OSC 7501 through the sandbox (`blocked/permission "trust this folder"`, later `idle`).
- V: a child record (`id=omac`) lands in `hc get` → `records`, but the app shows only the root record. Overriding the root record to `blocked` shows in the app; writing the old status back restores it. An agent's status clear dropped the child record as well.
- V: a blocked root status makes the core send the parent terminal a note (`<hc>t17 … is blocked (permission)`).
- V: the relay can't print to stdout (omac captures it); writing to the terminal device works (tested from outside via `/dev/ttysNNN`).
- V: `herdr-app do mod.open --name <mod>` opens a dialog mod (`mod.json` `overlay.kind=dialog`); the mod read the request from `~/.local/state/omac-herdr/requests`, the user clicked, and the answer file contained `Allow once`. `mod.open` toggles and takes no props.
- V: a mod with `place: bottom` added to `mods/` was not docked into the user's existing `main` layout, so it never ran.
- V: from the sandbox, `~/.config/herdr-app` (incl. `mods/`) isn't writable and `~/.local/state/omac-herdr/requests` isn't readable.

### Phase 2b (live, macOS, Herdr Core 0.1.22 + app)
- V: Core relay end to end: omac's macOS `osascript` dialog → strict AppleScript parse → blocked root status written to the agent's TTY (`/dev/tty` from the relay works) → request file → `herdr-app do mod.open --name omac-herdr` → user clicked → `Allow once` → HTTP 200. Two concurrent requests: answered in sequence in one dialog (1 s and 5 s after the prompt). Status cleared, no request files left, dialog closed.
- V: timeout path: omac denies after 60 s, the status is cleared and the request removed; the dialog closes itself when its request disappears (fixed: it used to stay open and block the next request).
- V: the app's `fs/promises` for mods has `exists()` but **no `stat()`**. A swallowed TypeError made clicks write nothing; only Esc (handled by the app itself) closed the dialog.
- V: `herdr-app check` requires a `main.js` in every mod, so palette entries live in the dialog mod's `mod.json`.
- V: **unit tests running inside a Herdr Core terminal drove the real app** (front-end detection saw `HC_TERMINAL_ID`). Tests now strip `HC_*`/`HERDR_*`/`OMAC_*` first (`tests/_isolate.py`).

### Feedback round (2026-11-28)
- V/C: OpenCode decisions in Herdr Core were denied with "no decision waiting": omac sets `XDG_STATE_HOME` for OpenCode v2 (`opencode_v2_service.go`), the relay inherited it and wrote requests to another folder. The relay now uses the launcher's `OMAC_HERDR_STATE_DIR`. The herdr TUI had the same latent bug.
- V: herdr TUI `plugin.pane.open {placement: split, target_pane_id, direction: down, focus: false}` opens the decision next to the agent without taking focus; the response nests the id at `plugin_pane.pane.pane_id`. `pane.report_metadata display_agent` renames the agent in the TUI ("Claude Code (omac)").
- V: Herdr app `pane.split {mod, props}` takes focus; the relay restores it with `pane.focus`. `herdr-app ls` doesn't list mod panes, so the relay tracks its pane id itself.
- V: **injected text answered a decision.** A test typed an agent launch command into what it thought was a new agent pane; it was a decision pane, whose single-key input read `a` (= "Deny permanently (*.example.org)") and the trailing newline confirmed it. Fixes: keys only select and Enter confirms; input arriving as a burst (pasted or typed by a program) is ignored; the e2e suite checks that no permanent network rule was learned. The test now uses `tab.create`'s returned pane id.
- V: e2e runs must never overlap (two runs drove the same server and produced misleading failures).

### Remote machines (2026-11-28)
- V (live, Herdr app on macOS): a terminal started with `hc run --no-parent --label herdr.space=<id> --label herdr.tab=<id>` (the labels the app puts on its own terminals) appears as a pane in that tab, and focus doesn't move. `terminal.keep` alone doesn't add those labels.
- C: the Herdr app and Herdr Core exist for Windows (x86_64); WSL is added as a machine with `hc machine add --via 'wsl.exe -d Ubuntu -e sh -c' --name wsl`. From the app's side WSL is a remote machine, like an SSH server.
- V (e2e, headless Herdr Core 0.1.22 in the Linux container): an agent started in a labelled terminal through the portable palette command is flagged blocked; the relay (no herdr-app on that machine) opens `ask.py` as a terminal with the same labels; `hc keys` answers it; the terminal closes, the status clears, no requests remain. An agent without tab labels is denied at once.
- V (CI): GitHub's Windows runners provide WSL 2 (`6.18.58.1-microsoft-standard-WSL2`); Ubuntu 24.04's Node 18 loads a bare `.js` as CommonJS.
- V: with `PATH=/usr/bin:/bin` the `omac-herdr` wrapper still finds python3 and Homebrew's omac (it adds the usual install dirs). A login `/bin/sh` on macOS wouldn't read `~/.zprofile`, so the entries use plain `sh -c`.

## Claude / OpenCode hooks
- C: claude `--settings <file-or-json>` loads extra settings (so hooks don't need to be written to `~/.claude`). omac passes args after `--` to the harness.
- C: herdr's official claude hook no-ops without `HERDR_ENV`/`HERDR_SOCKET_PATH`/`HERDR_PANE_ID` (all stripped in the sandbox).

## Phase 3/4 findings (2026-11-29)

- **git runs repo hooks even for `git worktree add --no-checkout`**: `reference-transaction` fires on the new
  branch. A sandboxed parent in a normal checkout can plant it (omac#542), so host-side git always runs with
  `-c core.hooksPath=/dev/null -c core.fsmonitor=false` and no inherited `GIT_*` (tests/test_orchestrate.py
  fails without them). `git status` / `git worktree remove` (without `--force`) run `filter.*.clean`: those
  checks run inside the sandbox.
- **herdr's `worktree.create` runs plain host git** (`trust_repository` only adds `safe.directory`), so we
  create worktrees ourselves and only `worktree.open` them.
- **omac's facade answers a sidecar within 30 s** (`ResponseHeaderTimeout`): spawning returns at once and
  runs in the background; waits are capped at 25 s.
- **omac's approval dialog shows method + path only** (not the body) and offers "always": unsuitable for
  confirming a helper agent; omac-herdr asks through its own decision UI.
- **A sidecar gets only PATH, HOME, USER, LANG, LC_*, TMPDIR + `env_passthrough`.** It shares the agent's
  controlling terminal; on Linux `ttyname(/dev/tty)` is `/dev/tty`, the real pts comes from `/proc/self/stat`.
- **Claude Code doesn't read omac's shared `~/.config/agents/skills`**: skills go into each harness's own dir
  and are registered per harness (`--harness claude|opencode`). Safe even though `~/.claude` is writable in the
  sandbox: omac runs sidecars from the snapshot in `~/.config/omac/skills-v2`.
- **`claude <word>` runs a subcommand** (`update`, `doctor`, `mcp`): a helper's task needs at least two words.
- **The Herdr app shows a child terminal labelled only with the parent's `herdr.space` as a subpane** of the
  parent (verified on macOS).
- **`herdr plugin unlink` needs a running server; `herdr plugin uninstall <id>` removes a linked plugin
  without one.**
- **A fresh HOME shows herdr's first-run onboarding in the client**, which takes all key presses until
  dismissed: the e2e client uses its own config (`onboarding = false`). This only showed up in CI.
