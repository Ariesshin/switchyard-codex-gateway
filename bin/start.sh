#!/usr/bin/env bash
# 启动服务栈
#
#   ./bin/start.sh
#
# 两种模式自动切换：
#   - 已安装 launchd 代理（bin/install-agents.sh）-> 用 launchctl 拉起
#   - 未安装 -> 以前台守护方式在后台运行，pid 写入 logs/
set -euo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJ"
mkdir -p logs

[ -f .env ] || { echo "缺少 .env（从 .env.example 复制并填写，然后 chmod 600）" >&2; exit 1; }
[ -f cliproxyapi/config.yaml ] || { echo "缺少 cliproxyapi/config.yaml（从 .example 复制并填写）" >&2; exit 1; }
[ -f routes.toml ] || { echo "缺少 routes.toml" >&2; exit 1; }

chmod 600 .env cliproxyapi/config.yaml 2>/dev/null || true

start_agent() {
  local label="$1"
  launchctl kickstart -k "gui/$(id -u)/$label"
}

start_bg() {
  local name="$1" script="$2"
  if [ -f "logs/$name.pid" ] && kill -0 "$(cat "logs/$name.pid")" 2>/dev/null; then
    echo "  $name 已在运行 (pid $(cat "logs/$name.pid"))"
    return 0
  fi
  nohup "$script" >>"logs/$name.out.log" 2>&1 &
  echo $! >"logs/$name.pid"
  echo "  $name 已启动 (pid $(cat "logs/$name.pid"))"
}

if [ -f "$HOME/Library/LaunchAgents/com.local.cliproxyapi.plist" ]; then
  echo "模式：launchd 代理"
  start_agent com.local.cliproxyapi
  start_agent com.local.capable-shim
  start_agent com.local.switchyard
else
  echo "模式：后台手跑（未安装 launchd 代理）"
  start_bg cliproxyapi  "$PROJ/bin/run-cliproxyapi.sh"
  start_bg capable-shim "$PROJ/bin/run-capable-shim.sh"
  start_bg switchyard   "$PROJ/bin/run-switchyard.sh"
fi

echo
echo "等待端口就绪…"
for i in $(seq 1 30); do
  if curl -sS --noproxy '*' -o /dev/null --max-time 2 http://127.0.0.1:4000/health 2>/dev/null; then
    echo "  Switchyard 就绪"
    break
  fi
  [ "$i" = 30 ] && echo "  Switchyard 30s 内未就绪，请查 logs/"
  sleep 1
done

echo
"$PROJ/bin/config-hints.sh"

echo
echo "运行 ./bin/status.sh 查看详情，./bin/logs.sh 跟随日志。"
