#!/usr/bin/env bash
# Switchyard 启动包装脚本
#
# 由 launchd 或 bin/start.sh 调用。密钥只从 .env（权限 600）读取，
# 本脚本与 launchd plist 里都不含任何密钥。
set -euo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$PROJ/.env"
ROUTES="$PROJ/routes.toml"
SWITCHYARD_BIN="${SWITCHYARD_BIN:-$HOME/.cargo/bin/switchyard-server}"
PORT="${SWITCHYARD_PORT:-4000}"

[ -f "$ENV_FILE" ] || { echo "缺少 $ENV_FILE（从 .env.example 复制并填写）" >&2; exit 1; }
[ -f "$ROUTES" ]   || { echo "缺少 $ROUTES" >&2; exit 1; }
[ -x "$SWITCHYARD_BIN" ] || { echo "找不到 switchyard-server: $SWITCHYARD_BIN" >&2; exit 1; }

mkdir -p "$PROJ/logs"

# 把 .env 全部导出为环境变量；routes.toml 里的 api_key_env 依赖它们
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

# 本机回环一律直连，不绕任何代理（本机不允许开代理）
export NO_PROXY="127.0.0.1,localhost${NO_PROXY:+,$NO_PROXY}"
export no_proxy="$NO_PROXY"

# 显式只绑回环地址。绝不能改成 0.0.0.0：Switchyard 自身没有入站鉴权。
exec "$SWITCHYARD_BIN" \
  --config "$ROUTES" \
  --host 127.0.0.1 \
  --port "$PORT" \
  --routing-log-file "$PROJ/logs/routing.jsonl"
