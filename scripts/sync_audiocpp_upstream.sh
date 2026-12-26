#!/usr/bin/env bash
# audio.cpp 上游同步对照脚本（2026-11-14）
# 用法：./scripts/sync_audiocpp_upstream.sh [diff-path...]
#   无参数 = 拉取更新 + 摘要报告；带路径 = 额外输出该路径的本地 vs 上游 diff
# 上游 clone 在项目外一层：/mnt/test/scripts/VersTTS/audio.cpp-upstream（浅克隆 depth 50，
#   remote 走 gh-proxy.com 代理，GitHub 直连会被重置）。本地改动版本在仓库内 audio.cpp-src/
#   （无 .git，是 0.9.4 + pilot-tts-port 改动的快照，含 PilotTTS parse_special 修复）。
set -uo pipefail

UPSTREAM_DIR="/mnt/test/scripts/VersTTS/audio.cpp-upstream"
LOCAL_DIR="$(cd "$(dirname "$0")/.." && pwd)/audio.cpp-src"

cd "$UPSTREAM_DIR" || { echo "上游目录不存在: $UPSTREAM_DIR"; exit 1; }

echo "== 拉取上游更新 =="
git fetch --depth 50 origin main 2>&1 | grep -v "^remote:" || true
git pull --ff-only 2>&1 | tail -1
echo
echo "== 上游最新提交 =="
git log -5 --format="%h %ad %s" --date=short
echo

echo "== 与本地快照的整体差异（摘要）=="
# 排除构建产物/示例音频；--brief 只列差异文件
diff -rq --exclude=build --exclude=.git \
  --exclude="*.wav" --exclude="*.mp3" --exclude="*.flac" \
  "$UPSTREAM_DIR" "$LOCAL_DIR" 2>/dev/null | head -40
echo "（完整列表：diff -rq $UPSTREAM_DIR $LOCAL_DIR | wc -l）"
echo

# 本地改动清单（与上游对照后我们的补丁面）
echo "== 本地独有改动文件（仅本地存在或内容不同）=="
diff -rq --exclude=build --exclude=.git \
  --exclude="*.wav" --exclude="*.mp3" --exclude="*.flac" \
  "$UPSTREAM_DIR" "$LOCAL_DIR" 2>/dev/null \
  | grep "^Only in $LOCAL_DIR\|^Files .* differ" | sed "s|$LOCAL_DIR|[LOCAL]|; s|$UPSTREAM_DIR|[UPSTREAM]|" | head -30
echo

if [ $# -gt 0 ]; then
  for p in "$@"; do
    echo "== diff: $p =="
    diff -ru --exclude=build "$UPSTREAM_DIR/$p" "$LOCAL_DIR/$p" 2>/dev/null | head -100
  done
fi
