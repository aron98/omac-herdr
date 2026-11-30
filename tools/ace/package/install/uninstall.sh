#!/usr/bin/env bash
# Reverse install.sh. Each copy (harness) removes its marker; the last one removes the command,
# the OpenCode hook, the Herdr app part, the herdr plugin link and $DATA. Agent state (records,
# helper worktrees) stays; run `omac-herdr cleanup` first if you want it gone.
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

harness="$(harness_for_skills_dir "$(dirname "$SKILL_DIR")")"
rm -f "$(marker "${harness:-other}")"
if [ -n "$(find "$DATA/harnesses" -type f 2> /dev/null | head -n 1)" ]; then
    say "other harnesses still use omac-herdr; keeping it"
    exit 0
fi
linked="$(herdr_linked_path)"
case "$linked" in "$DATA"/*) herdr plugin uninstall omac-herdr > /dev/null 2>&1 && say "herdr plugin unlinked" ;; esac
if [ -f "$ROOT/plugin/install_core.py" ]; then
    python3 "$ROOT/plugin/install_core.py" --uninstall
fi
rm -rf "${DATA:?}"
say "removed $DATA"
