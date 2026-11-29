#!/bin/sh
# Build the e2e image and (re)start the container with sshd on 127.0.0.1:$E2E_PORT.
#
#   OMAC_SRC=/path/to/oh-my-agentic-coder e2e/run.sh   # builds omac for Linux from source
#   OMAC_BIN=/path/to/linux/omac e2e/run.sh            # or use a prebuilt Linux omac binary
#
# Env: E2E_PORT (default 2222), HERDR_VERSION (default v0.9.5).
# SSH access uses the public keys loaded in your ssh-agent (ssh-add -L).
set -eu
E2E="$(cd "$(dirname "$0")" && pwd)"; ROOT="$(dirname "$E2E")"
PORT="${E2E_PORT:-2222}"
HERDR_VERSION="${HERDR_VERSION:-v0.9.5}"
case "$(uname -m)" in
  arm64|aarch64) GOARCH=arm64; HERDR_ASSET=herdr-linux-aarch64 ;;
  x86_64|amd64)  GOARCH=amd64; HERDR_ASSET=herdr-linux-x86_64 ;;
  *) echo "unsupported architecture: $(uname -m)" >&2; exit 1 ;;
esac
mkdir -p "$E2E/bin"
if [ ! -x "$E2E/bin/omac" ]; then
  if [ -n "${OMAC_BIN:-}" ]; then cp "$OMAC_BIN" "$E2E/bin/omac"
  elif [ -n "${OMAC_SRC:-}" ]; then (cd "$OMAC_SRC" && CGO_ENABLED=0 GOOS=linux GOARCH=$GOARCH go build -o "$E2E/bin/omac" ./cmd/omac)
  else echo "set OMAC_SRC (omac checkout) or OMAC_BIN (Linux omac binary)" >&2; exit 1; fi
fi
[ -x "$E2E/bin/herdr" ] || { gh release download "$HERDR_VERSION" --repo herdrdev/herdr -p "$HERDR_ASSET" -O "$E2E/bin/herdr" && chmod +x "$E2E/bin/herdr"; }
ssh-add -L > "$E2E/authorized_keys" 2>/dev/null || : > "$E2E/authorized_keys"
# Dedicated test key: Herdr Core's own SSH connections (hc machine add) may not see your ssh-agent.
[ -f "$E2E/id_e2e" ] || ssh-keygen -q -t ed25519 -N "" -C omac-herdr-e2e -f "$E2E/id_e2e"
cat "$E2E/id_e2e.pub" >> "$E2E/authorized_keys"
docker build -q -f "$E2E/Dockerfile" -t omac-herdr-e2e "$ROOT" >/dev/null
docker rm -f omac-herdr-e2e >/dev/null 2>&1 || true
docker run -d --name omac-herdr-e2e --privileged -p "127.0.0.1:$PORT:22" omac-herdr-e2e >/dev/null
rm -f "$E2E/known_hosts"; sleep 2
echo "e2e container up on 127.0.0.1:$PORT (e2e/ssh.sh to log in, e2e/down.sh to remove)"
