#!/usr/bin/env bash
# Default: readable live decision log. Ctrl-C exits.
set -euo pipefail
PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJ"
PY=python3
export PYTHONDONTWRITEBYTECODE=1
case "${1:-follow}" in
  stats) exec "$PY" -m probability_router.production_stats ;;
  advisor|adv) exec "$PY" -m probability_router.route_log --advisor ;;
  advisor-detail|advd)
    shift
    mode=20; flags=()
    for arg in "$@"; do
      case "$arg" in
        full|--full) flags+=(--full) ;;
        follow|-f) flags+=(--follow) ;;
        *) mode="$arg" ;;
      esac
    done
    exec "$PY" -u -m probability_router.route_log --advisor-detail --recent "$mode" ${flags[@]+"${flags[@]}"} ;;
  raw) exec "$PY" -u -m probability_router.route_log --raw --recent 20 --follow ;;
  recent) exec "$PY" -u -m probability_router.route_log --recent "${2:-10}" ;;
  detail) exec "$PY" -u -m probability_router.route_log --recent "${2:-10}" --detail ;;
  follow) exec "$PY" -u -m probability_router.route_log --follow ;;
  errors) exec "$PY" -u -m probability_router.route_log --errors --recent 50 --follow ;;
  report) exec "$PY" -m probability_router.dashboard --output "logs/route-dashboard.html" ;;
  *) echo '用法: bash bin/route-log.sh [follow|recent [条数]|detail [条数]|errors|report|raw|stats|advisor|advisor-detail [条数|follow] [full]]'; exit 2 ;;
esac
