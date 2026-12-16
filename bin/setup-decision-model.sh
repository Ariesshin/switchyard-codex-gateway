#!/usr/bin/env bash
# Optional personal, non-commercial evaluation. Does not start a service.
set -euo pipefail
if [ "$#" -ne 1 ] || [ "${1:-}" != '--personal-evaluation' ]; then
  echo 'StartLux weights: CC BY-NC 4.0. Only if you accept attribution and personal non-commercial use:' >&2
  echo '  bash bin/setup-decision-model.sh --personal-evaluation' >&2
  echo 'Commercial use requires a separate license from StartLux Labs. See docs/decision.md.' >&2
  exit 2
fi
if [ "$(uname -s)" != Darwin ] || [ "$(uname -m)" != arm64 ]; then
  echo 'Managed StartLux requires Apple Silicon macOS 14+. Use Lite or Full with an external loopback System One service; see docs/decision.md.' >&2
  exit 1
fi
if ! command -v git >/dev/null || ! python3 -ISB -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo 'Install Git and Python 3.11+ (native arm64, with venv and pip) on PATH.' >&2
  exit 1
fi
umask 077
unset CDPATH
cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
RUNTIME="$PWD/.runtime"
VENV="$RUNTIME/startlux-venv"
PY="$VENV/bin/python"
# No user site, private package index, Git URL rewrites or cached Hub credentials.
isolated() {
  env -i PATH="$PATH" HOME="$RUNTIME" PIP_CONFIG_FILE=/dev/null GIT_CONFIG_NOSYSTEM=1 \
    GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0 GIT_LFS_SKIP_SMUDGE=1 "$@"
}
ENGINE="$(isolated python3 -EsB -c '
from decision_runtime.settings import load_settings, require_host
require_host()
model = load_settings()["model"]
print("startlux-decide @ git+" + model["engine_repository"] + "@" + model["engine_revision"])
')"
echo 'StartLux: personal non-commercial evaluation (CC BY-NC 4.0). Downloading dependencies and ~2.2 GB model.' >&2
if [ ! -x "$PY" ]; then isolated python3 -Im venv "$VENV"; fi
isolated "$PY" -EsB -c 'from decision_runtime.settings import require_host, require_venv; require_host(); require_venv()'
pip_local() { isolated "$PY" -Im pip --isolated --disable-pip-version-check --no-input "$@"; }
pip_local install -r requirements-decision.txt
pip_local install --no-deps --force-reinstall "$ENGINE"
pip_local check
isolated "$PY" -EsB -m decision_runtime.download "$1"
bash bin/run-decision-model.sh --check
echo 'Installed. Enable managed Full in the console or run bash bin/run-decision-model.sh [PORT] in the foreground.'
