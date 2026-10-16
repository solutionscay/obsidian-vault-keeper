#!/usr/bin/env bash
# Rename folders to the VAULT.md folder convention and rewrite path references.
# Usage: rename-folders.sh [--apply] [--json] /path/to/vault
set -euo pipefail
exec python3 "$(dirname "$0")/rename_folders.py" "$@"
