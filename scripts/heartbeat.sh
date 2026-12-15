#!/usr/bin/env bash
# Scheduled heartbeat: --check is read-only; the default run commits.
set -euo pipefail
exec python3 "$(dirname "$0")/heartbeat.py" "$@"
