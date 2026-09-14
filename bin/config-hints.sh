#!/usr/bin/env bash
# 客户端接入配置速查。被 bin/start.sh 和 bin/status.sh 复用，也可单独运行。
#
#   ./bin/config-hints.sh          完整版
#   ./bin/config-hints.sh brief    精简版（只留地址、模型名和可直接复制的命令）
#
# 内容与 README「5. 客户端接入」保持一致，改动时两边一起改。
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
MODE="${1:-full}"

if [ "$MODE" != "brief" ]; then
  echo "=== 客户端配置 ==="
  echo
fi

cat <<EOF
  网关     $BASE_URL
  模型名   switchyard            自动分层，默认偏便宜（efficient）
           switchyard-capable    强制 capable：gpt-6-astra
           switchyard-efficient  强制 efficient：deepseek-v4.1-flash
  鉴权     入站不校验；客户端强制要 key 就填任意非空值，例如 local
EOF

if [ "$MODE" != "brief" ]; then
  echo "  协议     OpenAI 兼容 /chat/completions · /responses；Anthropic 兼容 /messages"
fi

cat <<EOF

  curl
    curl -sS $BASE_URL/chat/completions \\
      -H 'Content-Type: application/json' \\
      -d '{"model":"switchyard","messages":[{"role":"user","content":"hello"}]}'

  验证：./bin/status.sh        路由决策：./bin/logs.sh routing
EOF

if [ "$MODE" != "brief" ]; then
  echo "  注意：首轮请求还没有 tool result，会落到 efficient；分层要等工具跑起来才生效。"
fi
