#!/usr/bin/env bash
# Compatibility entry point. Never source a configuration or print a Git error.
set -eu
unset CDPATH
if ! cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." 2>/dev/null; then
  printf '%s\n' 'repository:.:unavailable' >&2
  exit 2
fi
exec python3 -I -B -S scripts/check-release.py "$@"
