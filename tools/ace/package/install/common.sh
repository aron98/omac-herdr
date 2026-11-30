# shellcheck shell=bash disable=SC2034
# Shared by install.sh and uninstall.sh. Sourced, not run.
#
# The TNG installer copies this skill into every harness's skills folder, registers each copy
# with omac and runs install.sh once per copy. The skill itself (SKILL.md, the sidecar) is the
# copy; install.sh adds the rest of omac-herdr from its pinned GitHub release. Nothing is
# written into the skill folder: omac snapshots it at `omac register`.

# Set by omac-herdr's tools/ace/sync.sh from the release (version and sha256 of the archive).
OH_VERSION="@VERSION@"
OH_SHA256="@SHA256@"
OH_URL="${OMAC_HERDR_RELEASE_URL:-https://github.com/aron98/omac-herdr/releases/download/v${OH_VERSION}/omac-herdr-${OH_VERSION}.tar.gz}"   # override: tests (the sha256 still has to match)

DATA="${XDG_DATA_HOME:-$HOME/.local/share}/omac-herdr"
ROOT="$DATA/$OH_VERSION"
KEEP_VERSIONS=3          # older roots stay a while: restored panes resume through their launcher

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"

say() { printf 'omac-herdr: %s\n' "$*"; }
die() { printf 'omac-herdr: %s\n' "$*" >&2; exit 1; }

sha256_of() {
    if command -v sha256sum > /dev/null; then sha256sum "$1" | cut -d' ' -f1
    else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

# harness_for_skills_dir <dir>: claude-code | opencode for a harness skills folder, else nothing.
harness_for_skills_dir() {
    local dir h want
    dir="$(cd "$1" 2> /dev/null && pwd -P)" || return 0
    for h in claude-code:.claude/skills opencode:.config/opencode/skills; do
        want="$(cd "$HOME/${h#*:}" 2> /dev/null && pwd -P)" || continue
        [ "$dir" != "$want" ] || { printf '%s' "${h%%:*}"; return 0; }
    done
}

marker() { printf '%s/harnesses/%s' "$DATA" "$1"; }

# herdr TUI: the plugin is linked from $ROOT unless the user installed it otherwise
# (e.g. from the herdr marketplace); prints the linked path or nothing.
herdr_linked_path() {
    command -v herdr > /dev/null || return 0
    herdr plugin list --json 2> /dev/null | python3 -c '
import json, sys
try:
    plugins = json.load(sys.stdin)["result"]["plugins"]
except (ValueError, KeyError, TypeError):
    sys.exit(0)
for p in plugins:
    if p.get("plugin_id") == "omac-herdr":
        kind, root = (p.get("source") or {}).get("kind"), p.get("plugin_root")
        print(root if kind == "local" else "%s:%s" % (kind, root))
' 2> /dev/null || true
}
