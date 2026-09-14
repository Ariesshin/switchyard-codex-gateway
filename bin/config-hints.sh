#!/usr/bin/env bash
# 客户端接入配置速查。被 bin/start.sh 和 bin/status.sh 复用，也可单独运行。
#
#   ./bin/config-hints.sh          完整版（地址说明 + 四类客户端）
#   ./bin/config-hints.sh brief    只打印可直接复制的命令
#
# 内容必须与 README「5. 客户端接入」保持一致，改了这边记得同步那边。
#
# 环境变量：
#   SWITCHYARD_PORT         网关端口，默认 4000（与 bin/run-switchyard.sh 一致）
#   SWITCHYARD_CONFIG_HINTS off 时完全不输出（bin/restart.sh 内部调 start.sh 时用）
set -euo pipefail

if [ "${SWITCHYARD_CONFIG_HINTS:-on}" = "off" ]; then
  exit 0
fi

PORT="${SWITCHYARD_PORT:-4000}"
BASE_URL="http://127.0.0.1:$PORT/v1"
CODEX_HOME_DIR="$HOME/.codex-gateway"
MODE="${1:-full}"

if [ "$MODE" != "brief" ]; then
  cat <<EOF
=== 客户端配置 ===

  网关     $BASE_URL
  模型名   switchyard            自动分层，默认偏便宜（efficient）
           switchyard-capable    强制 capable：gpt-6-astra
           switchyard-efficient  强制 efficient：deepseek-v4.1-flash
  鉴权     入站不校验；客户端强制要 key 就填任意非空值，例如 local

EOF

  echo "  Cursor：Settings → Models → OpenAI API"
  echo "    Base URL  $BASE_URL"
  echo "    API Key   local"
  echo "    Model     switchyard"
  echo
fi

echo "  Claude Code"
echo "    ANTHROPIC_BASE_URL=$BASE_URL ANTHROPIC_AUTH_TOKEN=local ANTHROPIC_MODEL=switchyard claude"
echo

echo "  Codex CLI（它不认 OPENAI_BASE_URL，只能走 model_providers）"
if [ -f "$CODEX_HOME_DIR/config.toml" ]; then
  echo "    已就绪：$CODEX_HOME_DIR/config.toml"
else
  echo "    未配置，先跑这几行（只需一次；结束的 TOML 要顶格写）："
  echo
  cat <<EOF
mkdir -p $CODEX_HOME_DIR
cat > $CODEX_HOME_DIR/config.toml <<'TOML'
model = "switchyard"
model_provider = "localgw"

[model_providers.localgw]
name = "localgw"
base_url = "$BASE_URL"
env_key = "LOCAL_GW_KEY"
wire_api = "responses"
TOML
EOF
  echo
fi
echo "    CODEX_HOME=$CODEX_HOME_DIR LOCAL_GW_KEY=local codex"
echo "    别名（可选，写进 shell rc 由你自己决定）："
echo "    alias codex-gw='CODEX_HOME=$CODEX_HOME_DIR LOCAL_GW_KEY=local codex'"
echo

echo "  curl"
echo "    curl -sS $BASE_URL/chat/completions \\"
echo "      -H 'Content-Type: application/json' \\"
echo "      -d '{\"model\":\"switchyard\",\"messages\":[{\"role\":\"user\",\"content\":\"hello\"}]}'"
echo

echo "  验证：./bin/status.sh        路由决策：./bin/logs.sh routing"
if [ "$MODE" != "brief" ]; then
  echo "  注意：真实客户端的首轮请求通常落到 efficient —— 那时还没有 tool result 可供判断，"
  echo "        分层要等工具跑起来才生效，不是配置错了。"
fi
