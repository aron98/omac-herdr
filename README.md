# omac-herdr

A [herdr](https://herdr.dev) plugin that runs coding agents sandboxed by
[omac](https://github.com/TNG/oh-my-agentic-coder) (oh-my-agentic-coder). The sandbox
stays intact: herdr sees and manages each agent, and you answer every sandbox decision
inside herdr, also when you're attached over SSH.

> **Status: 0.5.0.** Starting agents, answering sandbox decisions in herdr, sandboxed restore/resume,
> helper agents (orchestration), setup, cleanup and the doctor work in the herdr TUI and the Herdr app.
> See [SPEC.md](SPEC.md) for the design and [notes/findings.md](notes/findings.md) for the research behind it.

## Why

| Without omac-herdr | With omac-herdr |
|---|---|
| herdr shows a sandboxed agent as `idle` while omac waits for a network decision | The pane turns **blocked**, you get notified, and a popup asks |
| Over SSH, omac's GUI dialogs can't appear, so requests are **silently denied** | Decisions show up as herdr popups on your client |
| herdr restore may run `claude --resume …`, **outside the sandbox** | Restore always runs `omac continue <harness> -s <id>` through the launcher |
| Wiring herdr's hooks into the sandbox would expose herdr's socket (full control of every pane) | Agents talk to herdr only through a narrow omac sidecar that reports for their own pane |

## Supported

- herdr front ends: the **herdr TUI** (`herdr`, this plugin) and the **Herdr app + Herdr Core**
  (`Herdr.app`, `hc`: run `python3 plugin/install_core.py`, then ⌘⇧P → "omac"). In the Herdr app,
  sandboxed agents get a "behind bars" icon. See [SPEC §12](SPEC.md#12-herdr-app--herdr-core-front-end-design).
- Harnesses: **Claude Code** (`claude-code`) and **OpenCode** (`opencode`)
- Platforms: Linux and macOS (herdr ≥ 0.9.5, omac ≥ 0.14). Windows: inside WSL2, like omac itself:
  the herdr TUI running in WSL works as on Linux, and the Windows Herdr app runs agents in WSL as a
  Herdr Core machine (see below; tested on Windows 11 with WSL2 Ubuntu 24.04). Note: WSLg sets
  `DISPLAY=:0`, and omac's default environment allowlist passes `DISPLAY` into the sandbox, so
  sandboxed programs can reach the WSLg X server. That is omac's behaviour, not something this
  plugin adds; omac-herdr's decisions don't depend on it.
- Decisions appear in herdr on Linux and macOS (also over SSH). On macOS, an omac dialog we can't
  parse exactly falls back to the native dialog.

## Install

omac-herdr needs [omac](https://github.com/TNG/oh-my-agentic-coder) (the sandbox) and Python 3.9+.
The setup step below installs omac for you if it is missing (Homebrew on macOS; on Debian/Ubuntu/WSL
the release's `.deb`, checked against its checksums, with `sudo`), in a terminal where you see every step.

**herdr TUI** (from the [herdr plugin marketplace](https://herdr.dev/plugins/)):

```sh
herdr plugin install aron98/omac-herdr
herdr plugin action invoke omac-herdr.setup     # inside herdr: omac if needed, the skill, the command
```

**Herdr app + Herdr Core:** download a [release](https://github.com/aron98/omac-herdr/releases) (or clone
the repository) to a folder of its own, then run setup:

```sh
git clone https://github.com/aron98/omac-herdr.git ~/omac-herdr
python3 ~/omac-herdr/plugin/setup.py
```

On the app machine this installs the mod (command palette entries, decision dialog) and the
sandbox icons. On every machine agents run on, it installs the `omac-herdr` command and the
omac-herdr omac skill, and registers it with omac. `install_core.py --app` / `--agent` installs just
one part; `install_core.py --uninstall` removes what it installed.

**TNG's ACE catalogue:** install the "Parallel agents" starter pack (or the `omac-herdr` skill): the TNG
installer copies and registers the skill, and its install script fetches the pinned release and does
the rest (herdr plugin, Herdr app part, command).

**Agents on another machine** (an SSH server, or **WSL** on Windows) in the Herdr app:

```sh
# on the agent machine:
git clone https://github.com/aron98/omac-herdr.git ~/omac-herdr
python3 ~/omac-herdr/plugin/setup.py
# on the computer running the Herdr app:
hc machine add you@server                                        # an SSH server
hc machine add --via 'wsl.exe -d Ubuntu -e sh -c' --name wsl     # WSL, on Windows
```

Open a space on that machine and use the same palette entries. Decisions there open as a terminal
pane in the agent's tab. On Windows, run agents in WSL spaces: the installer only installs the app
part there, and omac itself runs in WSL.

For development, link a working copy instead: `herdr plugin link /path/to/omac-herdr`.

> Keep the checkout **outside any directory you run omac agents in**. The launcher refuses to run otherwise,
> because a sandboxed agent could rewrite the relay that answers its own prompts.

## Usage

Plugin actions run from the herdr CLI inside a herdr pane (the focused pane's folder is where an
agent starts), or from a key binding:

```sh
herdr plugin action invoke omac-herdr.start-claude      # or omac-herdr.start-opencode
herdr plugin action invoke omac-herdr.install-skill
herdr plugin action invoke omac-herdr.doctor
```

```toml
# ~/.config/herdr/config.toml, then: herdr server reload-config
[[keys.command]]
key = "prefix+c"
type = "plugin_action"
command = "omac-herdr.start-claude"
description = "omac: start Claude Code (sandboxed)"
```


- **Start an agent:** run `omac-herdr.start-claude` or `omac-herdr.start-opencode`. The agent opens in a new tab (or split, see below) in the focused pane's directory, as
  `omac start <harness>`. In any herdr pane you can also run
  `python3 /path/to/omac-herdr/plugin/launch.py start claude-code`.
- **Answer decisions:** when omac needs you (network access, skill approvals, protected files), the
  agent shows **blocked** and a decision pane opens **below that agent, in its own tab**, without taking
  focus: other agents stay usable. Click a choice to answer it, or press its key (1-9, a, b, …) and Enter. Enter alone is
  omac's default (Deny), Esc/q cancels. Same controls in the herdr TUI and the Herdr app. A countdown shows when omac denies on its own. An agent never has more than one
  decision pane; its requests come one after the other. Sandboxed agents show as "Claude Code (omac)".
- **Update the skill:** `omac-herdr.install-skill` (part of setup) installs the
  omac-herdr omac skill (plus an OpenCode plugin if OpenCode is present) and runs
  `omac register omac-herdr --global` (per harness) in a new tab, so you see what omac registers. Run it again after
  updating the plugin.
- **Doctor:** `omac-herdr.doctor` opens a report: versions, configuration, skill
  registration, and live sandbox probes that confirm, on your machine, that sandboxed agents can't
  write the plugin or reach herdr. It also says what `cleanup` would remove.
- **Cleanup:** `omac-herdr.cleanup` (or `omac-herdr cleanup`, or the palette entry) removes what agents
  and helpers left behind: old agent records, orphaned mailboxes and requests, and worktrees of helpers
  that no longer run (clean ones; with uncommitted changes only after you say yes). Branches stay.
- **New worktrees:** when herdr creates a worktree you get a notification. Agents are never started
  automatically, because a new worktree is a new omac project.
- **Helper agents:** a sandboxed agent can start sandboxed helper agents through the omac-herdr
  skill (its `SKILL.md` tells the agent how). Each helper gets a new branch in its own worktree
  (`~/.herdr/worktrees/<repo>/<branch>`) and appears as its own workspace (herdr) or a child
  terminal in the agent's space (Herdr app). **You allow every helper** in a decision pane that shows
  the branch, the folder and the task; Deny (the default) creates nothing. The agent can then read
  and wait for its own helpers, prompt them when they are idle, and helpers can send it messages.
  Nothing is ever typed into the agent that started them, helpers' sandbox decisions come to you,
  and worktrees are never deleted for you. Limits come from profiles (below).
- **Restore:** after a herdr restart, each agent pane resumes its session with
  `omac continue <harness> -s <id>`, the same harness inside the sandbox. A pane whose session was
  never reported comes back as a plain shell, never as an unsandboxed agent.

### Configuration

Optional, in `config.json` inside the plugin's config dir (`herdr plugin config-dir omac-herdr`):

```json
{
  "default_harness": "claude-code",
  "relay": "auto",
  "placement": "tab",
  "omac_args": ["--cache-scope=workdir"]
}
```

- `relay`: `auto`/`relay` (decisions in herdr / the Herdr app), `observe` (omac's native dialogs, with the
  agent flagged as blocked), or `native` (no herdr involvement).
- `placement`: `tab` or `split`.
- `omac_args`: only `--ephemeral-cache` and `--cache-scope=…` are accepted. Flags that weaken the
  sandbox are rejected.
- `profiles`, `default_profile`: per-agent settings. A profile sets `auto_approve` (default `true`: the
  harness skips its own permission prompts, Claude Code `--permission-mode bypassPermissions`, OpenCode
  `--auto`; omac's sandbox still confines the agent and omac's own prompts still ask), and limits for helper
  agents: `max_children` (helpers at a time, default 3), `max_depth` (default 1: helpers can't start their
  own) and `harnesses`. Claude Code asks once to accept bypass mode. Start an
  agent under a profile with `launch.py start claude-code --profile swarm` (or
  `omac-herdr start claude-code --profile swarm` in Herdr Core); its helpers inherit it.
- `--model ID` and `--effort LEVEL` (on `start`, each at most once): the model and the reasoning effort,
  e.g. `omac-herdr start claude-code --model opus --effort high` or
  `omac-herdr start opencode --model anthropic/claude-sonnet-4-5 --effort high`. The model may use letters,
  digits and `. _ - / : @` (OpenCode: `provider/model`, optionally `#variant`); the effort is `low`, `medium`,
  `high`, `xhigh` or `max` (OpenCode also `none` and `minimal`). Anything else is refused before the agent
  starts, and no value can start with `-`. Claude Code gets them as `--model`/`--effort`. OpenCode's interactive
  command has no model flag, so the herdr-bridge sidecar hands them to omac-herdr's OpenCode plugin, which
  sets the model on the primary agents (build, plan, …); the effort becomes the model's variant
  (`provider/model#high`), and a level the model has no variant for falls back to its default. If anything
  goes wrong, OpenCode keeps its default model. A resumed agent keeps the values it was started with (or
  drops one, with a warning, that no longer passes the check); helper agents don't take or inherit them.
  Details and limits: [SPEC §4.1](SPEC.md#41-launch-g1), step 5a.
- `--sandbox-profile NAME` (on `start`, at most once): start omac with the sandbox profile `NAME`, i.e. the
  grants file `sandbox-profiles/NAME.json` in omac's config folder (usually `~/.config/omac`), e.g.
  `omac-herdr start claude-code --sandbox-profile strict`. It needs an omac whose `omac start --help` lists
  `-profile`. This is not the `--profile` above (limits for helper agents). The name uses letters, digits and
  `. _ -`, without `.json`. If the name isn't valid or omac doesn't know the option, nothing starts: an agent
  never runs in another sandbox than the one you chose. A resumed agent keeps its profile, and is not resumed
  if that isn't possible or if its record is gone; its helper agents get the same profile and can't choose one.
  The plugin actions and palette entries start agents without it, and the doctor checks only omac's default
  profile. Details: [SPEC §4.1](SPEC.md#41-launch-g1), step 5b.

```json
{
  "profiles": {
    "default": {"max_children": 2},
    "solo": {"max_children": 0, "auto_approve": false},
    "swarm": {"max_children": 6, "max_depth": 2}
  }
}
```

## Layout

```
herdr-plugin.toml   plugin manifest
plugin/             launcher, popup, herdr socket client
relay/              zenity / osascript stand-ins used by omac's supervisor
skill/omac-herdr/   omac skill (mount herdr-bridge): sidecar + OpenCode hook (Claude's hook is passed inline)
tools/ace/          the ACE catalogue package (templates + sync.sh)
tests/              unit tests (python3 -m unittest)
e2e/                Linux container with sshd, herdr, omac for over-SSH tests
notes/              research findings behind the design
```

## Development

Requirements: Python 3.9+ (stdlib only), herdr, omac, Docker (for `e2e/`).

```sh
python3 -m unittest discover -s tests          # unit tests
OMAC_SRC=/path/to/oh-my-agentic-coder e2e/run.sh   # start the Linux e2e container
python3 e2e/scenarios.py                         # over-SSH end-to-end scenarios
e2e/down.sh                                      # remove container and image

# Optional: the container as a remote machine for the Herdr app (Herdr Core on your computer)
hc machine add --name omac-e2e --via "ssh -i $PWD/e2e/id_e2e -o IdentitiesOnly=yes -o IdentityAgent=none \
  -o UserKnownHostsFile=$PWD/e2e/known_hosts -o StrictHostKeyChecking=accept-new -p 2222 dev@127.0.0.1"
e2e/ssh.sh 'python3 /opt/omac-herdr/plugin/install_core.py --agent'   # agent part inside the container
hc machine rm omac-e2e                                                 # when done
```

## Security model

The short version (full list in [SPEC.md §2](SPEC.md#2-security-invariants)):

- The sandbox never gets herdr's socket or `HERDR_*` variables.
- Every agent command, including resume, goes through `omac`.
- Only host-side code answers prompts or talks to herdr, and only for the agent's own pane.
- Anything an agent can write is treated as untrusted. Any failure denies.
- Helper agents need your OK every time, and their worktrees are created without running anything
  the repository defines (hooks, `core.fsmonitor`, filters): files are checked out inside the sandbox.

Related upstream issue: [TNG/oh-my-agentic-coder#542](https://github.com/TNG/oh-my-agentic-coder/issues/542)
(`.git/hooks` writable from the sandbox in regular checkouts).

## License

Apache-2.0, see [LICENSE](LICENSE) and [NOTICE](NOTICE).
