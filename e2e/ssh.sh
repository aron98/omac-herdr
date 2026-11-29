#!/bin/sh
# ssh into the e2e container; uses a private known_hosts so ~/.ssh is never touched.
# Offers the dedicated test key too (CI has no ssh-agent).
E2E="$(cd "$(dirname "$0")" && pwd)"
exec ssh -q -p "${E2E_PORT:-2222}" -o StrictHostKeyChecking=accept-new -o IdentityFile="$E2E/id_e2e" \
  -o UserKnownHostsFile="$E2E/known_hosts" "dev@${E2E_HOST:-127.0.0.1}" "$@"
