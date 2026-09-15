#!/usr/bin/env bash
# 卸载 launchd 常驻代理（只删本项目新增的两个 plist）
#
#   ./bin/uninstall-agents.sh
set -euo pipefail

AGENTS="$HOME/Library/LaunchAgents"
UID_NUM="$(id -u)"

for name in switchyard capable-shim cliproxyapi; do
  label="com.local.$name"
  dst="$AGENTS/$label.plist"
  launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true
  if [ -f "$dst" ]; then
    rm -f "$dst"
    echo "  已卸载并删除 $dst"
  else
    echo "  $label 未安装"
  fi
done

echo
echo "服务已停止且不再自启。临时启动用 ./bin/start.sh。"
