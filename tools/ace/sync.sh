#!/usr/bin/env bash
# Generate the ACE package skills/omac/omac-herdr in an ace-packages checkout from a release.
#
#   tools/ace/sync.sh <ace-packages-dir> <version>                 # the GitHub release v<version>
#   tools/ace/sync.sh <ace-packages-dir> <version> --archive FILE  # a local archive (testing)
#
# The skill files come from the tag v<version> (or the working tree with --archive), the
# install scripts, README and tests from tools/ace/package; install/common.sh gets the release's
# version and sha256, omac.yaml gets the install_scripts block.
set -euo pipefail
ACE="$(cd "${1:?ace-packages dir}" && pwd)"; VERSION="${2:?version, e.g. 0.4.0}"; ARCHIVE="${4:-}"
HERE="$(cd "$(dirname "$0")" && pwd)"; REPO="$(cd "$HERE/../.." && pwd)"
DEST="$ACE/skills/omac/omac-herdr"
sha256_of() { if command -v sha256sum > /dev/null; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi; }
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT

if [ -n "$ARCHIVE" ]; then
    cp "$ARCHIVE" "$tmp/release.tar.gz"
else
    gh release download "v$VERSION" --repo aron98/omac-herdr -p "omac-herdr-$VERSION.tar.gz" -p checksums.txt -D "$tmp"
    (cd "$tmp" && sha256sum -c checksums.txt 2> /dev/null || shasum -a 256 -c checksums.txt)
    mv "$tmp/omac-herdr-$VERSION.tar.gz" "$tmp/release.tar.gz"
fi
SHA="$(sha256_of "$tmp/release.tar.gz")"
tar xzf "$tmp/release.tar.gz" -C "$tmp"
SKILL="$tmp/omac-herdr-$VERSION/skill/omac-herdr"
[ -f "$SKILL/omac.yaml" ] || { echo "no skill/omac-herdr in the archive" >&2; exit 1; }

rm -rf "$DEST"; mkdir -p "$DEST"
cp -R "$SKILL"/. "$DEST"/
cp -R "$HERE/package"/. "$DEST"/
sed -i.bak -e "s/@VERSION@/$VERSION/" -e "s/@SHA256@/$SHA/" "$DEST/install/common.sh" && rm "$DEST/install/common.sh.bak"
python3 - "$DEST/omac.yaml" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
block = "  install_scripts:\n    macos: install/install.macos.sh\n    linux: install/install.linux.sh\n"
assert "install_scripts" not in text and "\n  limits:" in text
open(path, "w", encoding="utf-8").write(text.replace("\n  limits:", "\n" + block + "  limits:", 1))
PY
printf '__pycache__/\n*.pyc\n.DS_Store\n' > "$DEST/.gitignore"
echo "synced omac-herdr $VERSION (sha256 $SHA) into $DEST"
