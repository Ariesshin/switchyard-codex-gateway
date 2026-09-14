#!/usr/bin/env bash
# 证明密钥不在任何入库文件里
#
#   ./scripts/check-no-secrets.sh
#
# 安全约定：本脚本只打印「文件名」和「计数」，绝不打印命中行，
# 避免真实密钥进入终端记录。
set -uo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJ"

FAIL=0

echo "=== 1) 敏感文件是否被 .gitignore 排除 ==="
for f in .env cliproxyapi/config.yaml logs/routing.jsonl; do
  if git check-ignore -q "$f" 2>/dev/null; then
    echo "  [OK]   $f 已被忽略"
  else
    echo "  [FAIL] $f 未被忽略"
    FAIL=1
  fi
done

echo
echo "=== 2) 敏感文件是否被 git 跟踪（应输出为空）==="
TRACKED="$(git ls-files | grep -E '(^|/)\.env$|(^|/)config\.yaml$|routing\.jsonl$' || true)"
if [ -z "$TRACKED" ]; then
  echo "  [OK]   没有敏感文件入库"
else
  echo "  [FAIL] 以下敏感文件已入库："
  echo "$TRACKED" | sed 's/^/         /'
  FAIL=1
fi

echo
echo "=== 3) 入库文件中的密钥模式扫描（只列文件与计数）==="
# 排除本脚本自身：它必须包含这些检测用的正则字面量，属于必然误报，不是真密钥。
HITS="$(git grep -I -c -E '(sk-[A-Za-z0-9_-]{16,}|sk-or-v1-|sk-ant-|AIza[0-9A-Za-z_-]{20,}|Bearer [A-Za-z0-9._-]{16,})' -- . ':!scripts/check-no-secrets.sh' 2>/dev/null || true)"
if [ -z "$HITS" ]; then
  echo "  [OK]   未命中任何密钥模式"
else
  echo "  [FAIL] 命中文件及计数："
  echo "$HITS" | sed 's/^/         /'
  FAIL=1
fi

echo
echo "=== 4) .env 中的真实值是否出现在入库文件里（只统计出现次数）==="
if [ -f .env ]; then
  # 提取 .env 里所有长度 >= 16 的值，作为待查字面量；只走管道，不落盘
  VALUES="$(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' .env 2>/dev/null \
            | sed 's/^[^=]*=//' | tr -d '"'"'" | awk 'length($0) >= 16')"
  if [ -z "$VALUES" ]; then
    echo "  [SKIP] .env 里还没有已填写的长值"
  else
    N=0
    while IFS= read -r v; do
      [ -z "$v" ] && continue
      # -l 只输出文件名，不输出匹配内容
      F="$(git grep -I -l -F -- "$v" -- . 2>/dev/null || true)"
      if [ -n "$F" ]; then
        echo "  [FAIL] 有 1 个 .env 的值出现在入库文件：$(echo "$F" | tr '\n' ' ')"
        N=$((N+1))
      fi
    done <<<"$VALUES"
    if [ "$N" = 0 ]; then
      echo "  [OK]   .env 中的值均未出现在任何入库文件"
    else
      FAIL=1
    fi
  fi
else
  echo "  [SKIP] 没有 .env"
fi

echo
echo "=== 5) 运行产物目录也扫描一遍（logs 不应含密钥）==="
if [ -d logs ]; then
  LH="$(grep -rIl -E '(sk-[A-Za-z0-9_-]{16,}|sk-or-v1-|Bearer [A-Za-z0-9._-]{16,})' logs 2>/dev/null || true)"
  if [ -z "$LH" ]; then
    echo "  [OK]   logs/ 未命中密钥模式"
  else
    echo "  [WARN] logs/ 中命中（这些文件已被 gitignore，但建议清理）："
    echo "$LH" | sed 's/^/         /'
  fi
else
  echo "  [SKIP] 还没有 logs/"
fi

echo
if [ "$FAIL" = 0 ]; then
  echo "结论：通过 —— 密钥未进入任何入库文件。"
else
  echo "结论：未通过 —— 见上面的 [FAIL] 项。"
fi
exit "$FAIL"
