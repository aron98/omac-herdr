#!/usr/bin/env bash
# Do what the TNG installer's starter-pack step (lib/packs.sh, Step 10c) does for one skill of a
# pack, for a package that isn't in the ACE catalogue yet: copy the skill into each harness's
# skills folder, `omac register <skill> --harness <h>` from a neutral folder, then run the copy's
# install script (omac.yaml sidecar.install_scripts.<os>).
#   pack.sh <skill-dir> <harness>...      harness: claude | opencode
set -euo pipefail
SRC="$(cd "$1" && pwd -P)"; shift
skill="$(basename "$SRC")"
os="$( [ "$(uname -s)" = Darwin ] && echo macos || echo linux )"
neutral="$(mktemp -d "$HOME/.pack-neutral.XXXXXX")"; trap 'rm -rf "$neutral"' EXIT
for h in "$@"; do
    case "$h" in
        claude) dir="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills" ;;
        opencode) dir="${XDG_CONFIG_HOME:-$HOME/.config}/opencode/skills" ;;
        *) echo "unknown harness $h" >&2; exit 2 ;;
    esac
    mkdir -p "$dir"; rm -rf "${dir:?}/$skill"; cp -R "$SRC" "$dir/$skill"
    echo "== $skill copied to $dir/$skill"
    (cd "$neutral" && omac register "$skill" --harness "$h" < /dev/null) 2>&1 | tail -3
    echo "== install script ($h copy)"
    bash "$dir/$skill/install/install.$os.sh"
done
