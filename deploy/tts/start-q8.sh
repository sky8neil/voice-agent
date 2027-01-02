#!/bin/bash
# ============================================================================
# qwentts.cpp — Qwen3-TTS 0.6B CustomVoice Q8_0 主启动脚本（CUDA / Tesla P4 sm_61）
# ============================================================================
# 收编后路径：
#   二进制与动态库: /opt/voice-agent/runtime/tts
#   模型:           /opt/voice-agent-data/models/tts/qwen3-tts-0.6b-customvoice-q8
# ============================================================================
set -euo pipefail

BIN_DIR="/opt/voice-agent/runtime/tts"
MODEL_DIR="/opt/voice-agent-data/models/tts/qwen3-tts-0.6b-customvoice-q8"

# ---- 模型文件 ----
TALKER="$MODEL_DIR/qwen-talker-0.6b-customvoice-Q8_0.gguf"   # Talker LM + code predictor
CODEC="$MODEL_DIR/qwen-tokenizer-12hz-Q8_0.gguf"             # SEANet + ConvNeXt + DAC v2 + RVQ

# ---- 服务参数 ----
PORT="${PORT:-8021}"                 # 主 TTS 端口
HOST="${HOST:-127.0.0.1}"            # 仅本机
LANG_LABEL="${LANG_LABEL:-chinese}"  # 语言（chinese / english / auto）
ALIAS="${ALIAS:-qwen3-tts-0.6b-customvoice-q8}"

# ---- 运行环境 ----
export LD_LIBRARY_PATH="$BIN_DIR:${LD_LIBRARY_PATH:-}"     # 优先用 runtime/tts 下的 libggml*
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES:-0}"

# ---- 校验 ----
for f in "$TALKER" "$CODEC" "$BIN_DIR/tts-server"; do
  [ -e "$f" ] || { echo "缺少文件: $f" >&2; exit 1; }
done

echo "[start-q8] qwentts.cpp tts-server | 0.6B CustomVoice Q8_0 | CUDA sm_61 | ${HOST}:${PORT} | lang=${LANG_LABEL}"

exec "$BIN_DIR/tts-server" \
  --model "$TALKER" \
  --codec "$CODEC" \
  --alias "$ALIAS" \
  --host "$HOST" \
  --port "$PORT" \
  --lang "$LANG_LABEL"
