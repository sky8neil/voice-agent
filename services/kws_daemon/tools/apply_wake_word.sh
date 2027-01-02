#!/usr/bin/env bash
# ---------------------------------------------------------------
# 应用【哈喽哈喽】双词整句唤醒词方案 (说"哈喽 哈喽"或"hello hello"均可)
# 真人录音实测: 正样本 8/8, 单次发音 0, 日常语音 0 误触发
#
#   bash tools/apply_wake_word.sh            # 应用 + 重启 + 健康检查
#   bash tools/apply_wake_word.sh --dry-run  # 只看会做什么, 不动任何东西
#
# 前置: 配置已暂存在 config/pending/ (见 docs/WAKE_WORD-双词整句-20260911.md)
# 回滚: bash tools/revert_wake_word.sh
# ---------------------------------------------------------------
set -euo pipefail
ROOT=/opt/voice-agent/services/kws_daemon
cd "$ROOT"

DRY=0
[[ "${1:-}" == "--dry-run" ]] && DRY=1

TS=$(date +%Y%m%d-%H%M%S)
PEND=config/pending
NEED=(config.yaml keywords_raw.txt keywords.txt)

echo "=============================================="
echo " 应用双词整句唤醒词: 哈喽哈喽 / HELLO HELLO"
echo " 时间戳: $TS"
echo "=============================================="

# ---- 1. 前置检查 ----
for f in "${NEED[@]}"; do
  [[ -f "$PEND/$f" ]] || { echo "❌ 缺少暂存文件 $PEND/$f"; exit 1; }
done
echo "① 暂存文件齐全 ✓"
echo "   pending/keywords_raw.txt:"
sed 's/^/     /' "$PEND/keywords_raw.txt"
echo "   pending/keywords.txt:"
sed 's/^/     /' "$PEND/keywords.txt"

# ---- 2. 校验暂存 config.yaml 的关键值 ----
SCORE=$(grep -E '^\s+keywords_score:' "$PEND/config.yaml" | awk '{print $2}')
KW=$(grep -E '^\s+text:' "$PEND/config.yaml" | head -1 | sed 's/.*text: *//; s/ *#.*//')
echo "② 关键参数: keyword.text=$KW  keywords_score=$SCORE"
if [[ "$SCORE" != "2.0" ]]; then
  echo "⚠️  警告: keywords_score 不是 2.0 (双词整句实测工作区间 1.5~3.5, 最佳 2.0;"
  echo "    默认 1.0 或 >=4.0 都会漏检 — 见 docs/WAKE_WORD-双词整句-20260911.md)"
  read -rp "   仍要继续? [y/N] " a; [[ "$a" == "y" || "$a" == "Y" ]] || exit 1
fi

if [[ $DRY == 1 ]]; then
  echo "--- DRY-RUN: 将执行以下动作, 实际未改动 ---"
  echo "   cp config/{config.yaml,keywords_raw.txt,keywords.txt} -> config/*.bak-park-$TS"
  echo "   cp $PEND/{${NEED[*]// /,}} -> config/"
  echo "   systemctl restart voice-kws"
  exit 0
fi

# ---- 3. 备份当前(停放态)配置 ----
for f in "${NEED[@]}"; do
  cp -a "config/$f" "config/$f.bak-park-$TS"
done
echo "③ 已备份停放态配置 -> config/*.bak-park-$TS"

# ---- 4. 应用 ----
for f in "${NEED[@]}"; do
  cp "$PEND/$f" "config/$f"
done
echo "④ 已应用双词整句配置"

# ---- 5. 重启 ----
systemctl restart voice-kws
sleep 3
echo "⑤ 服务已重启"

# ---- 6. 健康检查 ----
echo "----------------------------------------------"
systemctl is-active voice-kws || true
curl -s --max-time 5 http://127.0.0.1:8070/health || echo "(health 无响应)"
echo
grep -E "keyword=|WAKE" /opt/voice-agent-data/logs/kws/voice-kws.log 2>/dev/null | tail -3 || true
echo "----------------------------------------------"
echo "✅ 完成。验证要点见 docs/WAKE_WORD-双词整句-20260911.md 第 6 节"
echo "   回滚: bash tools/revert_wake_word.sh"
