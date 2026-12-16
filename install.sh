#!/usr/bin/env bash
set -euo pipefail
umask 077

usage() {
  cat <<'EOF'
Usage: ./install.sh [--lite | --web-only | --full --personal-evaluation]
  --lite       Build the native backend and routing policy (default).
  --web-only   Check Python only. No compilation or downloads.
  --full       Also install the local decision model (Apple silicon, macOS 14+).
               Requires --personal-evaluation; review docs/decision.md first.
EOF
}

mode=
consent=no
for arg in "$@"; do
  case "$arg" in
    -h|--help) usage; exit 0 ;;
    --lite|--web-only|--full)
      [[ -z $mode ]] || { usage >&2; exit 2; }
      mode=$arg ;;
    --personal-evaluation)
      [[ $consent == no ]] || { usage >&2; exit 2; }
      consent=yes ;;
    *) usage >&2; exit 2 ;;
  esac
done

if [[ $mode == --full && $consent != yes ]]; then
  echo 'Full downloads a model for personal, non-commercial evaluation only.' >&2
  echo 'Review docs/decision.md, then run ./install.sh --full --personal-evaluation or choose --lite.' >&2
  exit 2
elif [[ $mode != --full && $consent == yes ]]; then
  echo '--personal-evaluation is only valid with --full.' >&2
  exit 2
fi

unset CDPATH PYTHONPATH PYTHONHOME
cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")"
if ! command -v python3 >/dev/null || ! python3 -B -I -S -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo 'Python 3.11+ is required. Put python3 on PATH and retry.' >&2
  exit 1
fi
if [[ $mode == --web-only ]]; then
  echo 'Python is ready. Open the configuration UI with ./start.sh --no-autostart'
  exit 0
fi

bash bin/build-fidelity-backend.sh
bash bin/build-stage-policy.sh
if [[ $mode == --full ]]; then
  bash bin/setup-decision-model.sh --personal-evaluation
fi
echo 'Installation complete. Run ./start.sh to open the local console.'
