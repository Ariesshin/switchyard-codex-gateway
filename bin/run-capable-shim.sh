#!/usr/bin/env bash
# capable reasoning 垫片启动包装
#
# 夹在 Switchyard 与 CLIProxyAPI 之间，把 capable 响应里空的 reasoning_content
# 填成占位值（原因见 scripts/capable-reasoning-shim.py 的说明）。
# 由 launchd 或 bin/start.sh 调用；routes.toml 里 cliproxy 的 base_url 指向它。
set -euo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "$PROJ/logs"

exec python3 "$PROJ/scripts/capable-reasoning-shim.py" \
  --port 8318 \
  --upstream http://127.0.0.1:8317
