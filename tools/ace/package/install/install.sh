#!/usr/bin/env bash
# Install omac-herdr for the omac-herdr skill (called by install.macos.sh / install.linux.sh).
#
#  1. the pinned omac-herdr release into $DATA/<version> (checked against the pinned sha256),
#     outside every workdir, so sandboxed agents can't change it;
#  2. its installer without the skill (this copy is the skill): the `omac-herdr` command in
#     ~/.local/bin, the OpenCode hook, and the Herdr app part (mod, programs.json) when the
#     Herdr app is installed; old herdr-bridge copies are removed;
#  3. the herdr TUI plugin, linked from $DATA/<version> when herdr is installed (a copy installed
#     from the herdr marketplace is left alone).
#
# Idempotent; uninstall.sh reverses it.
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

command -v python3 > /dev/null || die "python3 is required"
command -v omac > /dev/null || say "note: omac is not installed yet; agents start once it is"

if [ ! -f "$ROOT/plugin/launch.py" ]; then
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/omac-herdr.XXXXXX")"
    trap 'rm -rf "$tmp"' EXIT
    say "downloading omac-herdr $OH_VERSION"
    curl -fsSL -o "$tmp/release.tar.gz" "$OH_URL"
    got="$(sha256_of "$tmp/release.tar.gz")"
    [ "$got" = "$OH_SHA256" ] || die "checksum mismatch (expected $OH_SHA256, got $got); nothing installed"
    mkdir -p "$tmp/x" "$DATA"
    tar xzf "$tmp/release.tar.gz" -C "$tmp/x"
    [ -f "$tmp/x/omac-herdr-$OH_VERSION/plugin/launch.py" ] || die "unexpected archive layout"
    chmod -R go-w "$tmp/x/omac-herdr-$OH_VERSION"
    rm -rf "${ROOT:?}"
    mv "$tmp/x/omac-herdr-$OH_VERSION" "$ROOT"
    say "installed into $ROOT"
fi

python3 "$ROOT/plugin/install_core.py" --agent --no-skill
if command -v herdr-app > /dev/null; then
    python3 "$ROOT/plugin/install_core.py" --app
fi

if command -v herdr > /dev/null; then
    linked="$(herdr_linked_path)"
    case "$linked" in
        "") herdr plugin link "$ROOT" > /dev/null && say "herdr plugin linked from $ROOT" \
                || say "note: could not link the herdr plugin (run: herdr plugin link $ROOT)" ;;
        "$DATA"/*) if [ "$linked" != "$ROOT" ]; then
                herdr plugin uninstall omac-herdr > /dev/null 2>&1 || true   # works without a running server (unlink does not)
                herdr plugin link "$ROOT" > /dev/null && say "herdr plugin now linked from $ROOT"
            fi ;;
        *) say "the herdr plugin is installed from elsewhere ($linked); leaving it" ;;
    esac
fi

harness="$(harness_for_skills_dir "$(dirname "$SKILL_DIR")")"
mkdir -p "$DATA/harnesses"
: > "$(marker "${harness:-other}")"

# Keep the newest $KEEP_VERSIONS roots: panes restored by herdr resume through their own launcher.
# shellcheck disable=SC2012
ls -1t "$DATA" | grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' | tail -n +$((KEEP_VERSIONS + 1)) | while read -r old; do
    [ "$DATA/$old" != "$ROOT" ] && rm -rf "${DATA:?}/$old" && say "removed old version $old"
done
say "done (omac-herdr $OH_VERSION). Check with: omac-herdr doctor"
