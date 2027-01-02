#!/bin/bash
# ============================================================================
# build.sh — qwentts.cpp (tts-server) 构建与收编复现步骤
# ============================================================================
# 上游: https://github.com/ServeurpersoCom/qwentts.cpp.git
# 基线 commit: 6cb8a29
# 目标: CUDA / Tesla P4 (sm_61)
# ============================================================================
set -euo pipefail

UPSTREAM_URL="https://github.com/ServeurpersoCom/qwentts.cpp.git"
UPSTREAM_COMMIT="6cb8a29"
SRC_DIR="${SRC_DIR:-/tmp/qwentts.cpp}"
BUILD_DIR="${SRC_DIR}/build"

RUNTIME_TTS="/opt/voice-agent/runtime/tts"
MODEL_SRC="${MODEL_SRC:-/opt/qwentts-cpp/models/qwen3-tts-0.6b-customvoice-q8}"
MODEL_DST="/opt/voice-agent-data/models/tts/qwen3-tts-0.6b-customvoice-q8"

# 1) 获取上游源码并检出基线 commit
git clone "$UPSTREAM_URL" "$SRC_DIR"
git -C "$SRC_DIR" checkout "$UPSTREAM_COMMIT"

# 2) 编译（CUDA 开启，目标架构 sm_61）
cmake -S "$SRC_DIR" -B "$BUILD_DIR" -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=61
cmake --build "$BUILD_DIR" -j"$(nproc)"

# 3) 拷入运行目录与数据模型目录
mkdir -p "$RUNTIME_TTS" /opt/voice-agent-data/models/tts
cp -a "$BUILD_DIR/tts-server" "$BUILD_DIR"/libggml*.so* "$RUNTIME_TTS/"
cp -a "$MODEL_SRC" /opt/voice-agent-data/models/tts/
chmod -R a+rX "$RUNTIME_TTS" /opt/voice-agent-data/models/tts

echo "构建并收编完成：$RUNTIME_TTS/tts-server"
echo "模型目录：$MODEL_DST"
