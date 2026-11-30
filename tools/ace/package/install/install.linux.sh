#!/usr/bin/env bash
# Install omac-herdr for the omac-herdr skill (linux). omac names this path at register time and
# never runs it; the TNG installer asks before running it in each copy of the skill.
set -euo pipefail
exec bash "$(dirname "${BASH_SOURCE[0]}")/install.sh" "$@"
