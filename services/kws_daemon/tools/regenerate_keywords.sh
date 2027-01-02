#!/usr/bin/env bash
# ---------------------------------------------------------------
# 重新生成 config/keywords.txt  (text2token, tokens-type=phone+ppinyin)
#  用法:
#    1. 编辑 config/keywords_raw.txt   (格式: 小酒馆 @小酒馆)
#    2. bash tools/regenerate_keywords.sh
#    3. systemctl restart voice-kws    (运行时需要重新加载 keywords)
# ---------------------------------------------------------------
set -euo pipefail
ROOT=/opt/voice-agent/services/kws_daemon
MODEL=/opt/voice-agent-data/models/kws/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20
cd "$ROOT"

echo "== 输入 $ROOT/config/keywords_raw.txt =="
cat config/keywords_raw.txt

/opt/voice-agent/.venv/bin/sherpa-onnx-cli text2token \
  --tokens "$MODEL/tokens.txt" \
  --tokens-type phone+ppinyin \
  --lexicon "$MODEL/en.phone" \
  "$ROOT/config/keywords_raw.txt" "$ROOT/config/keywords.txt"

echo "== 输出 $ROOT/config/keywords.txt =="
cat config/keywords.txt
echo "== 完成; 别忘 systemctl restart voice-kws =="
