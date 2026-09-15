#!/usr/bin/env bash
# 停止服务栈
#
#   ./bin/stop.sh
set -euo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJ"

if [ -f "$HOME/Library/LaunchAgents/com.local.switchyard.plist" ]; then
  echo "模式：launchd 代理（从 Switchyard 往回停）"
  launchctl kill SIGTERM "gui/$(id -u)/com.local.switchyard" 2>/dev/null || true
  launchctl kill SIGTERM "gui/$(id -u)/com.local.capable-shim" 2>/dev/null || true
  launchctl kill SIGTERM "gui/$(id -u)/com.local.cliproxyapi" 2>/dev/null || true
else
  echo "模式：后台手跑"
  for name in switchyard capable-shim cliproxyapi; do
    if [ -f "logs/$name.pid" ]; then
      pid="$(cat "logs/$name.pid")"
      if kill -0 "$pid" 2>/dev/null; then
        kill -TERM "$pid" 2>/dev/null || true
        echo "  已停止 $name (pid $pid)"
      fi
      rm -f "logs/$name.pid"
    fi
  done
fi

sleep 1
echo
echo "剩余监听："
for p in 8317 4000; do
  LINE="$(lsof -nP -iTCP:"$p" -sTCP:LISTEN 2>/dev/null | tail -n +2 | head -n 1 || true)"
  echo "  $p: ${LINE:-已释放}"
done
