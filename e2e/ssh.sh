#!/bin/sh
# ssh into the e2e container; uses a private known_hosts so ~/.ssh is never touched.
exec ssh -q -p "${E2E_PORT:-2222}" -o StrictHostKeyChecking=accept-new \
  -o UserKnownHostsFile="$(cd "$(dirname "$0")" && pwd)/known_hosts" dev@127.0.0.1 "$@"
