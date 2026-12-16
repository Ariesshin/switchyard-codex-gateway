#!/usr/bin/env bash
set -euo pipefail
umask 077
unset CDPATH PYTHONPATH PYTHONHOME PYTHONSAFEPATH
export PYTHONNOUSERSITE=1
cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")"
if ! command -v python3 >/dev/null || ! python3 -B -I -S -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo 'Python 3.11+ is required. Put python3 on PATH and retry.' >&2
  exit 1
fi
if [[ ! -f probability_router/console.py || ! -f probability_router/__init__.py ]]; then
  echo 'Missing local console. Run ./start.sh from a complete checkout.' >&2
  exit 1
fi
exec python3 -B -m probability_router.console "$@"
