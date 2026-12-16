#!/usr/bin/env bash
set -euo pipefail
unset CDPATH
cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
exec bash ./start.sh "$@"
