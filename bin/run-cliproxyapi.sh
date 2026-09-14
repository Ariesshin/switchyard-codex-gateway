#!/usr/bin/env bash
# CLIProxyAPI 启动包装脚本
#
# 由 launchd 或 bin/start.sh 调用。密钥只从 .env（权限 600）读取，
# 本脚本与 launchd plist 里都不含任何密钥。
set -euo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$PROJ/.env"
CONF="$PROJ/cliproxyapi/config.yaml"
BIN="${CLIPROXYAPI_BIN:-$(command -v cliproxyapi || echo /opt/homebrew/bin/cliproxyapi)}"

[ -f "$ENV_FILE" ] || { echo "缺少 $ENV_FILE（从 .env.example 复制并填写）" >&2; exit 1; }
[ -f "$CONF" ]     || { echo "缺少 $CONF（从 cliproxyapi/config.yaml.example 复制并填写）" >&2; exit 1; }
[ -x "$BIN" ]      || { echo "找不到 $BIN（brew install cliproxyapi）" >&2; exit 1; }

mkdir -p "$PROJ/logs"

# 把 .env 全部导出为环境变量
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

# 回环一律直连：不在链路里引入代理
export NO_PROXY="127.0.0.1,localhost${NO_PROXY:+,$NO_PROXY}"
export no_proxy="$NO_PROXY"

exec "$BIN" -config "$CONF"
