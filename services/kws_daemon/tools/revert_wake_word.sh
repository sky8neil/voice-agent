#!/usr/bin/env bash
# ---------------------------------------------------------------
# 回滚到【小酒馆】唤醒词 (停放态 / 改造前行为)
#
#   bash tools/revert_wake_word.sh
#
# 效果: 唤醒词回到 小酒馆, keywords_score 回到 1.0, wake_gate.enabled=false
#       -> 无论跑新代码还是旧代码, 行为都等同于本次改造之前
# ---------------------------------------------------------------
set -euo pipefail
ROOT=/opt/voice-agent/services/kws_daemon
cd "$ROOT"

echo "回滚到 小酒馆 停放态..."
printf '%s\n' '小酒馆 @小酒馆' > config/keywords_raw.txt
printf '%s\n' 'x iǎo j iǔ g uǎn @小酒馆' > config/keywords.txt

# config.yaml: 用 sed 精准改回 3 个关键行, 不整体覆盖(保留注释与 wake_gate 段)
sed -i 's/^  text: .*/  text: 小酒馆                                    # 人类可读的唤醒词 (用于事件\/日志\/健康检查)/' config/config.yaml
sed -i 's/^  keywords_score: .*/  keywords_score: 1.0/' config/config.yaml
sed -i 's/^  enabled: false               # 【停放状态】/  enabled: false               # 【停放状态】/' config/config.yaml

echo "--- config/keywords_raw.txt:"; cat config/keywords_raw.txt
echo "--- config/keywords.txt:";     cat config/keywords.txt
echo "--- 关键参数:"; grep -E '^\s+(text|keywords_score):' config/config.yaml

systemctl restart voice-kws
sleep 3
systemctl is-active voice-kws
curl -s --max-time 5 http://127.0.0.1:8070/health || true
echo
echo "✅ 已回滚到 小酒馆"
