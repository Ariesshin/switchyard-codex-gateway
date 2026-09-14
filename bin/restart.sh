#!/usr/bin/env bash
# 重启服务栈
#
#   ./bin/restart.sh           两个服务都重启（先 Switchyard 再 CLIProxyAPI）
#   ./bin/restart.sh cpa       只重启 CLIProxyAPI
#   ./bin/restart.sh sy        只重启 Switchyard
#
# 什么时候需要单独重启 CLIProxyAPI：
#   报错形如 `utls: dial upstream: dial tcp <某个明显不对的 IP>:443: connect: operation timed out`
#   说明进程内缓存了一份被污染/过期的 DNS 结果。系统解析（dig）此时往往已经正常，
#   但 Go 运行时不会自动重试失败过的地址，必须重启进程才能刷新。
set -euo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJ"

UID_NUM="$(id -u)"
AGENTS="$HOME/Library/LaunchAgents"

restart_one() {
  local name="$1"
  if [ -f "$AGENTS/com.local.$name.plist" ]; then
    launchctl kickstart -k "gui/$UID_NUM/com.local.$name"
    echo "  已重启 com.local.$name（launchd）"
  else
    "$PROJ/bin/stop.sh" >/dev/null 2>&1 || true
    # start.sh 结束时会打印客户端配置；这里已经在重启流程里，关掉避免重复刷屏
    SWITCHYARD_CONFIG_HINTS=off "$PROJ/bin/start.sh"
    echo "  已重启 $name（手跑模式）"
  fi
}

case "${1:-all}" in
  cpa|cliproxyapi) restart_one cliproxyapi ;;
  sy|switchyard)   restart_one switchyard ;;
  all|*)
    # 先停 Switchyard：避免它在 CLIProxyAPI 尚未就绪时把请求打过去。
    restart_one cliproxyapi
    restart_one switchyard
    ;;
esac

echo
echo "等待就绪…"
for i in $(seq 1 30); do
  if curl -sS --noproxy '*' -o /dev/null --max-time 2 http://127.0.0.1:4000/health 2>/dev/null; then
    echo "  Switchyard 就绪"
    break
  fi
  [ "$i" = 30 ] && echo "  30s 内未就绪，请查 logs/"
  sleep 1
done

echo
echo "运行 ./bin/status.sh 查看详情。"
