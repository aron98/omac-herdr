#!/usr/bin/env bash
# Install and uninstall for real in a throwaway HOME (macOS or Linux): the pinned release is
# downloaded and checked; herdr and the Herdr app are used when installed.
# usage: tests/e2e_install.sh [<skill-dir>]
set -uo pipefail
SRC="$(cd "${1:-$(dirname "$0")/..}" && pwd -P)"
# Not under /tmp: the installer refuses temp dirs (a sandbox can write them).
T="$(mktemp -d "$HOME/.omac-herdr-e2e.XXXXXX")"
export HOME="$T/home"; mkdir -p "$HOME/.claude/skills"
unset XDG_DATA_HOME XDG_CONFIG_HOME XDG_STATE_HOME HERDR_APP_HOME
export PATH="$(printf %s "$PATH" | tr ':' '\n' | grep -v '/herdr' | paste -sd: -)"   # keep the user's herdr out
cp -R "$SRC" "$HOME/.claude/skills/omac-herdr"
S="$HOME/.claude/skills/omac-herdr"
FAIL=0
ok()  { printf 'PASS  %s\n' "$*"; }
bad() { printf 'FAIL  %s\n' "$*"; FAIL=1; }
os="$( [ "$(uname -s)" = Darwin ] && echo macos || echo linux )"
tree() { (cd "$S" && find . -type f | LC_ALL=C sort | while read -r f; do cksum "$f"; done); }
before="$(tree)"

bash "$S/install/install.$os.sh" && ok "install exit 0" || bad "install failed"
. "$S/install/common.sh"
[ -f "$ROOT/plugin/launch.py" ] && ok "release unpacked into $ROOT" || bad "no $ROOT/plugin/launch.py"
[ -x "$HOME/.local/bin/omac-herdr" ] && ok "omac-herdr command installed" || bad "no command"
grep -q "$ROOT" "$HOME/.local/bin/omac-herdr" && ok "command points at the release" || bad "command points elsewhere"
[ "$(tree)" = "$before" ] && ok "nothing written into the skill folder" || bad "skill folder changed"
bash "$S/install/install.$os.sh" > /dev/null && ok "second run (idempotent)" || bad "second run failed"
bash "$S/install/uninstall.sh" && ok "uninstall exit 0" || bad "uninstall failed"
[ ! -e "$HOME/.local/bin/omac-herdr" ] && ok "command removed" || bad "command still there"
[ ! -d "$DATA" ] && ok "$DATA removed" || bad "$DATA still there"
rm -rf "$T"
exit $FAIL
