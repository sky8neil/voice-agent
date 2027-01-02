#!/bin/bash
# ============================================================================
# start-q8-logged.sh — 包装器：给 tts-server 日志加「追加 + 简单轮转」
#
# 日志绝不能成为启动的单点故障：若目标日志不可写，自动回退到 $HOME，
# 再不行回退 /dev/null，并且无论如何都要把 tts-server 启起来。
# ============================================================================
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PREFERRED="/opt/voice-agent-data/logs/tts/main-8021.log"
ROTATE_BYTES="${TTS_LOG_ROTATE_BYTES:-10485760}"
KEEP=5

pick_log() {
  for cand in "$PREFERRED" "$HOME/tts-8021.log" /tmp/tts-8021.log; do
    d="$(dirname "$cand")"
    [ -d "$d" ] || continue
    if { [ ! -e "$cand" ] && touch "$cand" 2>/dev/null; } || [ -w "$cand" ]; then
      echo "$cand"; return 0
    fi
  done
  echo "/dev/null"
}

LOG="$(pick_log)"
[ "$LOG" = "$PREFERRED" ] || echo "[start-q8-logged] 注意: 首选日志不可写, 回退到 $LOG" >&2

# ---- 简单轮转（仅超阈值时移动，绝不截断）----
if [ "$LOG" != "/dev/null" ] && [ -f "$LOG" ] \
   && [ "$(stat -c%s "$LOG" 2>/dev/null || echo 0)" -gt "$ROTATE_BYTES" ]; then
  for i in $(seq $((KEEP - 1)) -1 1); do
    [ -f "$LOG.$i" ] && mv -f "$LOG.$i" "$LOG.$((i + 1))" 2>/dev/null
  done
  mv -f "$LOG" "$LOG.1" 2>/dev/null
fi

{
  echo ""
  echo "================= tts-server start $(date '+%F %T') (pid=$$) ================="
} >> "$LOG" 2>/dev/null || true

# ---- 启动，输出追加到日志；**即使日志不可写也必须启动** ----
if ! { exec bash "$SCRIPT_DIR/start-q8.sh" >> "$LOG" 2>&1; }; then
  echo "[start-q8-logged] 日志重定向失败, 改为不落盘启动" >&2
  exec bash "$SCRIPT_DIR/start-q8.sh" > /dev/null 2>&1
fi
