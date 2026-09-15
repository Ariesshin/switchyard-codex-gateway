#!/usr/bin/env bash
# 查看/管理两个服务的运行状态
#
#   ./bin/status.sh          打印状态摘要 + 客户端配置
#   ./bin/status.sh brief    只打印可直接复制的客户端命令
set -euo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABELS=("com.local.cliproxyapi" "com.local.capable-shim" "com.local.switchyard")
PORTS=(8317 8318 4000)

echo "=== launchd 代理 ==="
for L in "${LABELS[@]}"; do
  PLIST="$HOME/Library/LaunchAgents/$L.plist"
  if [ -f "$PLIST" ]; then
    STATE="$(launchctl print "gui/$(id -u)/$L" 2>/dev/null | awk '/^\tstate = /{print $3}' || true)"
    echo "  $L: plist 已安装, state=${STATE:-未知}"
  else
    echo "  $L: 未安装（当前为手跑模式）"
  fi
done

echo
echo "=== 端口监听 ==="
for p in "${PORTS[@]}"; do
  LINE="$(lsof -nP -iTCP:"$p" -sTCP:LISTEN 2>/dev/null | tail -n +2 | head -n 1 || true)"
  if [ -n "$LINE" ]; then
    echo "  $p: $(echo "$LINE" | awk '{print $1" pid="$2}')"
  else
    echo "  $p: 未监听"
  fi
done

echo
echo "=== 健康检查 ==="
printf "  CLIProxyAPI /v1/models : "
curl -sS --noproxy '*' -o /dev/null -w "http=%{http_code}\n" --max-time 8 \
  -H "Authorization: Bearer $(grep -m1 '^CLIPROXY_API_KEY=' "$PROJ/.env" 2>/dev/null | cut -d= -f2-)" \
  http://127.0.0.1:8317/v1/models 2>&1 || echo "不可达"
printf "  Switchyard  /health    : "
curl -sS --noproxy '*' -o /dev/null -w "http=%{http_code}\n" --max-time 8 \
  http://127.0.0.1:4000/health 2>&1 || echo "不可达"

echo
"$PROJ/bin/config-hints.sh" "${1:-full}"
