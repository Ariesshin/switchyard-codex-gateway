#!/usr/bin/env bash
# 安装 launchd 常驻代理（开机自启 + 崩溃自动重启）
#
#   ./bin/install-agents.sh
#
# 只新增 ~/Library/LaunchAgents/ 下的两个 plist，不修改任何已有代理。
# 卸载用 bin/uninstall-agents.sh。
set -euo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AGENTS="$HOME/Library/LaunchAgents"
UID_NUM="$(id -u)"

[ -f "$PROJ/.env" ] || { echo "缺少 $PROJ/.env；先配好再装代理" >&2; exit 1; }
[ -f "$PROJ/cliproxyapi/config.yaml" ] || { echo "缺少 cliproxyapi/config.yaml" >&2; exit 1; }

mkdir -p "$AGENTS" "$PROJ/logs"
chmod +x "$PROJ"/bin/*.sh

for name in cliproxyapi capable-shim switchyard; do
  label="com.local.$name"
  src="$PROJ/launchd/$label.plist"
  dst="$AGENTS/$label.plist"

  if [ -f "$dst" ]; then
    echo "  已存在 $dst，先卸载再重装"
    launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true
  fi

  sed "s|__PROJ__|$PROJ|g" "$src" >"$dst"
  chmod 644 "$dst"

  launchctl bootstrap "gui/$UID_NUM" "$dst"
  launchctl enable "gui/$UID_NUM/$label" 2>/dev/null || true
  launchctl kickstart -k "gui/$UID_NUM/$label" 2>/dev/null || true
  echo "  已安装并启动 $label"
done

echo
echo "完成。开机自启已生效；查看状态：./bin/status.sh"
