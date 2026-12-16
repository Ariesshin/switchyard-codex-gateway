#!/usr/bin/env bash
# Foreground process for the supervisor. Never install packages or fetch models.
set -euo pipefail
if [ "$#" -gt 1 ]; then
  echo 'Usage: bash bin/run-decision-model.sh [PORT|--check]' >&2
  exit 2
fi
if [ "${1:-}" = '--check' ]; then
  set -- --check-installed
else
  port="${1-8321}"
  if ! [[ "$port" =~ ^[1-9][0-9]{3,4}$ ]] || (( port < 1024 || port > 65535 )); then
    echo 'Expected a loopback port in 1024..65535 (default 8321).' >&2
    exit 2
  fi
  set -- --port "$port"
fi
umask 077
unset CDPATH
cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
RUNTIME="$PWD/.runtime"
PY="$RUNTIME/startlux-venv/bin/python"
if [ "$(uname -s)" != Darwin ] || [ "$(uname -m)" != arm64 ]; then
  echo 'Managed StartLux requires Apple Silicon macOS 14+. Use Lite or Full with an external loopback System One service; see docs/decision.md.' >&2
  exit 1
fi
if [ ! -x "$PY" ] || [ -L "$RUNTIME" ] || [ -L "$RUNTIME/startlux-venv" ]; then
  echo 'Managed StartLux not installed. See docs/decision.md for CC BY-NC 4.0 consent and setup.' >&2
  exit 1
fi
exec env -i PATH=/usr/bin:/bin HOME="$RUNTIME" HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
  "$PY" -EsB -m decision_runtime "$@"
