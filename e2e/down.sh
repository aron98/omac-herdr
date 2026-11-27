#!/bin/sh
# Remove the e2e container and image.
docker rm -f omac-herdr-e2e >/dev/null 2>&1 || true
docker rmi omac-herdr-e2e >/dev/null 2>&1 || true
rm -f "$(cd "$(dirname "$0")" && pwd)/known_hosts"
echo "e2e container and image removed"
