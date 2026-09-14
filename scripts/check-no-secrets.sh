#!/usr/bin/env bash
# 发布前的密钥与隐私自查
#
#   ./scripts/check-no-secrets.sh
#
# 覆盖 9 项：
#   1) 敏感文件被 .gitignore 排除
#   2) 敏感文件未被 git 跟踪
#   3) 待发布文件里没有密钥模式
#   4) .env 的真实值不出现在待发布文件里
#   5) 各运行产物目录里没有密钥模式
#   6) Git 历史（所有提交，含已删除文件）里没有密钥模式
#   7) 敏感文件从未在历史里入库（曾经提交过又删掉的文件，仍永久留在提交对象里）
#   8) 待发布清单本身不含敏感路径
#   9) 待发布文件与 Git 历史里没有可识别个人信息的路径/邮箱
#
# 「待发布清单」= git ls-files ∪ git ls-files --others --exclude-standard，
# 也就是 git add -A 之后会被推上去的全部文件。只查已跟踪文件会漏掉还没 add 的新文件，
# 那份漏检足以让一次「通过」变成假通过。
#
# 安全约定：本脚本只打印「文件名 + 行号 + 计数」，绝不打印命中内容，
# 避免真实密钥进入终端记录。
set -uo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJ"

SELF_REL="scripts/check-no-secrets.sh"
FAIL=0

SECRET_RE='(sk-[A-Za-z0-9_-]{16,}|sk-or-v1-|sk-ant-|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_|AKIA[0-9A-Z]{16}|xox[baprs]-|-----BEGIN [A-Z ]*PRIVATE KEY-----|"refresh_token"|client_secret|Bearer [A-Za-z0-9._-]{16,})'
PII_RE='(/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.(com|cn|net|org|io|edu|local))'

# 待发布清单（含未跟踪但未被忽略的新文件）
PUBLIST="$( { git ls-files; git ls-files --others --exclude-standard; } 2>/dev/null | sort -u )"
PUB_N="$(printf '%s\n' "$PUBLIST" | grep -c . || true)"

# 把待发布清单变成 NUL 分隔，交给 xargs 逐个文件扫（文件名含空格也不怕）
pub_xargs() {
  printf '%s\n' "$PUBLIST" | grep -v "^$" | grep -v -x "$SELF_REL" \
    | tr '\n' '\0' | xargs -0 "$@" 2>/dev/null || true
}

echo "=== 0) 待发布清单（git add -A 会推上去的文件）==="
echo "  共 $PUB_N 个文件；其中未跟踪但会被 add 的："
UNTRACKED="$(git ls-files --others --exclude-standard 2>/dev/null || true)"
if [ -n "$UNTRACKED" ]; then
  printf '%s\n' "$UNTRACKED" | sed 's/^/         /'
else
  echo "         （无）"
fi

echo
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
echo "=== 3) 待发布文件中的密钥模式扫描（只列文件与计数）==="
# 排除本脚本自身：它必须包含这些检测用的正则字面量，属于必然误报，不是真密钥。
# 注意 grep -c 会对每个文件都打印一行 "文件名:计数"，不命中的是 ":0"，
# 必须把这部分过滤掉，否则「全都不命中」会被误判成「全部命中」。
HITS="$(pub_xargs grep -I -c -E "$SECRET_RE" | grep -v -E ':0$' || true)"
if [ -z "$HITS" ]; then
  echo "  [OK]   未命中任何密钥模式"
else
  echo "  [FAIL] 命中文件及计数："
  echo "$HITS" | sed 's/^/         /'
  FAIL=1
fi

echo
echo "=== 4) .env 中的真实值是否出现在待发布文件里（只统计出现次数）==="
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
      F="$(pub_xargs grep -I -l -F -- "$v")"
      if [ -n "$F" ]; then
        echo "  [FAIL] 有 1 个 .env 的值出现在待发布文件：$(echo "$F" | tr '\n' ' ')"
        N=$((N+1))
      fi
    done <<<"$VALUES"
    if [ "$N" = 0 ]; then
      echo "  [OK]   .env 中的值均未出现在任何待发布文件"
    else
      FAIL=1
    fi
  fi
else
  echo "  [SKIP] 没有 .env"
fi

echo
echo "=== 5) 各运行产物目录也扫描一遍（logs 不应含密钥）==="
LOGDIRS="$(find . -type d -name logs -not -path "./.git/*" 2>/dev/null || true)"
if [ -z "$LOGDIRS" ]; then
  echo "  [SKIP] 还没有 logs 目录"
else
  LH="$(printf '%s\n' "$LOGDIRS" | while IFS= read -r d; do
          [ -z "$d" ] && continue
          grep -rIl -E "$SECRET_RE" "$d" 2>/dev/null || true
        done || true)"
  if [ -z "$LH" ]; then
    echo "  [OK]   已检查：$(printf '%s ' $LOGDIRS)"
    echo "         未命中密钥模式"
  else
    echo "  [WARN] 以下运行产物命中（已被 gitignore，不会随发布出去）："
    echo "         CLIProxyAPI 出错时会把完整请求体与本机口令转储到这些文件，排查完建议删掉。"
    echo "$LH" | sort -u | sed 's/^/         /'
  fi
fi

echo
echo "=== 6) Git 历史里的密钥模式（所有提交，含已删除的文件）==="
HIST_FILES=""
while IFS= read -r c; do
  F="$(git grep -I -l -E "$SECRET_RE" "$c" -- . ":(exclude)$SELF_REL" 2>/dev/null \
        | sed 's/^[0-9a-f]*://' || true)"
  [ -n "$F" ] && HIST_FILES="$HIST_FILES$F"$'\n'
done < <(git rev-list --all 2>/dev/null || true)
if [ -z "$(echo "$HIST_FILES" | tr -d '[:space:]')" ]; then
  echo "  [OK]   全部历史提交里都没有密钥模式"
else
  echo "  [FAIL] 以下文件曾在历史提交里命中密钥模式（只列文件名）："
  echo "$HIST_FILES" | sort -u | sed 's/^/         /'
  echo "         处理办法：git filter-repo 重写历史，或到上游重新签发凭据。"
  FAIL=1
fi

echo
echo "=== 7) 敏感文件是否曾在历史里入库（.env / config.yaml / 日志 / 凭据）==="
# 第 2 项只看当前索引。曾经提交过、后来又删掉的文件不在索引里，但它永久留在提交对象中，
# 推送即公开 —— 只查索引会因为这种历史遗留给出假通过。
HIST_PATH="$(git log --all --diff-filter=A --pretty=format: --name-only 2>/dev/null \
             | grep -E '(^|/)\.env$|(^|/)config\.yaml$|(^|/)auth\.json$|(^|/)logs/|\.pid$|\.log$' \
             | sort -u || true)"
if [ -z "$HIST_PATH" ]; then
  echo "  [OK]   敏感文件从未入库（全历史）"
else
  echo "  [FAIL] 以下敏感文件曾出现在历史里："
  echo "$HIST_PATH" | sed 's/^/         /'
  FAIL=1
fi

echo
echo "=== 8) 待发布清单核对（不应出现敏感路径）==="
PUB_BAD="$(printf '%s\n' "$PUBLIST" | grep -E '(^|/)\.env$|(^|/)config\.yaml$|(^|/)auth\.json$|\.pid$|\.log$|(^|/)logs/|(^|/)__pycache__/|\.pyc$' || true)"
if [ -z "$PUB_BAD" ]; then
  echo "  [OK]   待发布文件里没有敏感路径（共 $PUB_N 个文件）"
else
  echo "  [FAIL] 这些敏感路径会被发布出去："
  echo "$PUB_BAD" | sed 's/^/         /'
  FAIL=1
fi

echo
echo "=== 9) 待发布文件与 Git 历史里的个人信息（家目录路径 / 邮箱）==="
# 9a) 待发布文件
PII_NOW="$(pub_xargs grep -I -c -E "$PII_RE" | grep -v -E ':0$' || true)"
if [ -z "$PII_NOW" ]; then
  echo "  [OK]   待发布文件里没有个人家目录路径或邮箱"
else
  echo "  [FAIL] 待发布文件命中（只列文件:行数）："
  echo "$PII_NOW" | sed 's/^/         /'
  FAIL=1
fi
# 9b) 历史（.gitignore 对历史无效，被提交过的个人信息只能靠重写历史清掉）
PII_HIST=""
while IFS= read -r c; do
  H="$(git grep -I -c -E "$PII_RE" "$c" -- . ":(exclude)$SELF_REL" 2>/dev/null || true)"
  [ -n "$H" ] && PII_HIST="$PII_HIST$H"$'\n'
done < <(git rev-list --all 2>/dev/null || true)
if [ -z "$(echo "$PII_HIST" | tr -d '[:space:]')" ]; then
  echo "  [OK]   全部历史提交里都没有个人家目录路径或邮箱"
else
  echo "  [FAIL] 历史提交里有个人信息（只列 提交:文件:行数），推送即公开："
  echo "$PII_HIST" | sort -u | sed 's/^/         /'
  echo "         处理办法：重写历史（git filter-repo --replace-text）或重建单提交历史。"
  FAIL=1
fi

echo
if [ "$FAIL" = 0 ]; then
  echo "结论：通过 —— 待发布清单与 Git 历史里都没有密钥，也没有个人信息。"
else
  echo "结论：未通过 —— 见上面的 [FAIL] 项。"
fi
exit "$FAIL"
