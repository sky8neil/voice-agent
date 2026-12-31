#!/usr/bin/env bash
# Stage 5 端到端验收编排
#   ① 记录 BEFORE 现场
#   ② observer A (kind=web)     —— 模拟「Web UI」首个客户端，窗口内含断线重连
#   ③ observer B (kind=live2d)  —— 模拟「Live2D」第二个客户端，验证共享同一 session
#   ④ 播放真人 WAV 走真实链路：唤醒 → ACTIVE → 转写 → 流式 → TTS → 插话
#   ⑤ 等窗口跑完（覆盖 WARM_IDLE → IDLE 与 TTS 卸载）
#   ⑥ 记录 AFTER 现场
set -u
WEB=/opt/voice-agent/clients/web
VA=/opt/voice-agent
OUT=/tmp/stage5
mkdir -p "$OUT"
PY=$VA/.venv/bin/python

WINDOW=${WINDOW:-820}            # observer A 观测窗口（秒）
DROPAT=${DROPAT:-780}            # 断线重连注入点（秒）
WAV=${WAV:-/tmp/rec/audio_1043b9ebcaa7.wav}
E2E_SECONDS=${E2E_SECONDS:-55}

stamp() { date '+%F %T'; }

echo "[$(stamp)] ===== Stage 5 验收开始（窗口 ${WINDOW}s / 断线 @${DROPAT}s）====="

# ---------- ① BEFORE
"$VA/scripts/voicectl" status > "$OUT/before_voicectl.txt" 2>&1
curl -s --max-time 10 http://127.0.0.1:8000/gateway/status > "$OUT/before_gateway_status.json"
echo "[$(stamp)] BEFORE 现场已保存"

# ---------- ② observer A = Web UI
node "$WEB/.tmp/sdk_check.mjs" --kind=web --seconds="$WINDOW" --drop-at="$DROPAT" \
  --out="$OUT/observer_web.json" > "$OUT/observer_web.log" 2>&1 &
PID_A=$!
echo "[$(stamp)] observer A(web) 启动 pid=$PID_A"
sleep 10

# ---------- ③ observer B = Live2D（跑满同一窗口、不注入自己断线：
#              同时作为「A 掉线时另一客户端不受影响 / 互见掉线」的见证者）
node "$WEB/.tmp/sdk_check.mjs" --kind=live2d --seconds="$WINDOW" --drop-at=99999 \
  --out="$OUT/observer_live2d.json" > "$OUT/observer_live2d.log" 2>&1 &
PID_B=$!
echo "[$(stamp)] observer B(live2d) 启动 pid=$PID_B"
sleep 8

# ---------- ④ 真实语音
echo "[$(stamp)] 开始真实语音 e2e（wav=$WAV, ${E2E_SECONDS}s）"
"$PY" "$VA/tools/prod_voice_e2e.py" --wav "$WAV" --seconds "$E2E_SECONDS" > "$OUT/e2e.log" 2>&1
echo "[$(stamp)] e2e 结束 exit=$?"

# ---------- ⑤ 等窗口（A、B 同时收尾，避免 AFTER 快照先于 B 退出）
wait "$PID_A"
echo "[$(stamp)] observer A 结束（窗口跑满）"
wait "$PID_B"
echo "[$(stamp)] observer B 结束"

# ---------- ⑥ AFTER
"$VA/scripts/voicectl" status > "$OUT/after_voicectl.txt" 2>&1
curl -s --max-time 10 http://127.0.0.1:8000/gateway/status > "$OUT/after_gateway_status.json"
echo "[$(stamp)] ===== Stage 5 验收结束 ====="
