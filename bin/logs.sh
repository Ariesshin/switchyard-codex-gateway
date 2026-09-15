#!/usr/bin/env bash
# 跟踪日志
#
#   ./bin/logs.sh           三个服务日志一起跟
#   ./bin/logs.sh cpa      只看 CLIProxyAPI
#   ./bin/logs.sh shim     只看 capable reasoning 垫片
#   ./bin/logs.sh sy       只看 Switchyard
#   ./bin/logs.sh routing  看路由决策记录（jsonl）
set -euo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJ"

case "${1:-all}" in
  cpa|cliproxyapi)
    exec tail -n 50 -f logs/cliproxyapi.out.log logs/cliproxyapi.err.log
    ;;
  shim|capable-shim)
    exec tail -n 50 -f logs/capable-shim.out.log logs/capable-shim.err.log
    ;;
  sy|switchyard)
    exec tail -n 50 -f logs/switchyard.out.log logs/switchyard.err.log
    ;;
  routing)
    [ -f logs/routing.jsonl ] || { echo "还没有 logs/routing.jsonl（发起一次请求后才会生成）"; exit 0; }
    exec tail -n 50 -f logs/routing.jsonl
    ;;
  all|*)
    exec tail -n 50 -f \
      logs/cliproxyapi.out.log logs/cliproxyapi.err.log \
      logs/capable-shim.out.log logs/capable-shim.err.log \
      logs/switchyard.out.log logs/switchyard.err.log
    ;;
esac
