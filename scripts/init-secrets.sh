#!/usr/bin/env bash
# 初始化 .env 与 cliproxyapi/config.yaml
#
#   ./scripts/init-secrets.sh
#
# 行为（幂等）：
#   1. 若 .env 不存在，从 .env.example 复制
#   2. CLIPROXY_API_KEY 为空时，本地生成一个随机值（sk-local-...）
#   3. OPENCODE_GO_API_KEY 为空时，用隐藏提示（不回显）向你索取
#   4. 用同一个 CLIPROXY_API_KEY 渲染出 cliproxyapi/config.yaml
#   5. 两个文件 chmod 600
#
# 安全约定：本脚本绝不回显任何密钥值，只报告「已设置/长度」。
set -euo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJ"

ENV_FILE=".env"
ENV_EXAMPLE=".env.example"
CONF="cliproxyapi/config.yaml"
CONF_EXAMPLE="cliproxyapi/config.yaml.example"

[ -f "$ENV_EXAMPLE" ] || { echo "缺少 $ENV_EXAMPLE" >&2; exit 1; }
[ -f "$CONF_EXAMPLE" ] || { echo "缺少 $CONF_EXAMPLE" >&2; exit 1; }

# --- 1. .env ---------------------------------------------------------------
if [ ! -f "$ENV_FILE" ]; then
  cp "$ENV_EXAMPLE" "$ENV_FILE"
  echo "[1] 已从 .env.example 创建 .env"
else
  echo "[1] .env 已存在，沿用"
fi

get_val() { grep -E "^$1=" "$ENV_FILE" 2>/dev/null | head -n1 | cut -d= -f2- || true; }
set_val() {
  # set_val KEY VALUE —— 用 python 安全替换，避免特殊字符问题
  python3 - "$ENV_FILE" "$1" "$2" <<'PY'
import sys
path, key, val = sys.argv[1], sys.argv[2], sys.argv[3]
lines = open(path, encoding="utf-8").read().splitlines()
out, found = [], False
for ln in lines:
    if ln.startswith(key + "="):
        out.append(f"{key}={val}"); found = True
    else:
        out.append(ln)
if not found:
    out.append(f"{key}={val}")
open(path, "w", encoding="utf-8").write("\n".join(out) + "\n")
PY
}

# --- 2. CLIPROXY_API_KEY（本地自造，不需要你提供）---------------------------
CKEY="$(get_val CLIPROXY_API_KEY)"
if [ -z "$CKEY" ]; then
  CKEY="sk-local-$(openssl rand -hex 24)"
  set_val CLIPROXY_API_KEY "$CKEY"
  echo "[2] 已本地生成 CLIPROXY_API_KEY（长度 ${#CKEY}），未回显"
else
  echo "[2] CLIPROXY_API_KEY 已存在（长度 ${#CKEY}），沿用"
fi

# --- 3. OPENCODE_GO_API_KEY（隐藏提示索取）---------------------------------
OKEY="$(get_val OPENCODE_GO_API_KEY)"
if [ -z "$OKEY" ]; then
  echo "[3] 需要 OpenCode Go 的 API key（在 https://opencode.ai/auth 订阅 Go 后复制）"
  echo "    输入时不回显，粘贴后按回车。不会写入终端记录。"
  printf "    OPENCODE_GO_API_KEY: "
  read -rs OKKEY || true
  echo
  if [ -z "$OKKEY" ]; then
    echo "    未输入，跳过。稍后可重跑本脚本，或手动填 .env" >&2
  else
    echo "[3] 已写入 .env（长度 ${#OKKEY}，未回显）"
    set_val OPENCODE_GO_API_KEY "$OKKEY"
    unset OKKEY
  fi
else
  echo "[3] OPENCODE_GO_API_KEY 已设置（长度 ${#OKEY}），沿用"
fi

# --- 4. 渲染 config.yaml ---------------------------------------------------
if [ -f "$CONF" ]; then
  # 已存在：只把 api-keys 刷新为当前 .env 的值，保留其余内容
  python3 - "$CONF" "$CKEY" <<'PY'
import re, sys
path, key = sys.argv[1], sys.argv[2]
src = open(path, encoding="utf-8").read()
src = re.sub(r'(?m)^(\s*-\s*)"[^"]*"\s*$', lambda m: f'{m.group(1)}"{key}"', src, count=1)
open(path, "w", encoding="utf-8").write(src)
PY
  echo "[4] 已刷新 $CONF 的 api-keys"
else
  sed "s|REPLACE_ME|$CKEY|" "$CONF_EXAMPLE" >"$CONF"
  echo "[4] 已从 config.yaml.example 渲染出 $CONF"
fi

# --- 5. 收紧权限 -----------------------------------------------------------
chmod 600 "$ENV_FILE" "$CONF"
echo "[5] 权限已收紧：.env 与 $CONF 均为 600"

echo
echo "完成。校验："
echo "  .env 变量名：$(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$ENV_FILE" | cut -d= -f1 | tr '\n' ' ')"
