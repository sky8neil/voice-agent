#!/usr/bin/env bash
# 观察 ACTIVE -> WARM_IDLE -> IDLE 与 TTS 卸载
LOG=/tmp/idle_watch.log
: > "$LOG"
for i in $(seq 1 60); do
  TS=$(date '+%H:%M:%S')
  ST=$(curl -s -m 4 http://127.0.0.1:8000/control/gpu-worker/status)
  TTS=$(printf '%s' "$ST" | grep -o '"tts_state": *"[A-Z]*"' | head -1)
  GW=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader)
  VS=$(grep -a 'VOICE_STATE: state=' /mnt/1T/voice-agent.log | tail -1 | grep -oE 'state=[A-Z_]+' | head -1)
  echo "$TS $VS $TTS gpu=$GW" >> "$LOG"
  case "$TTS" in *STOPPED*) echo "IDLE_UNLOAD_CONFIRMED" >> "$LOG"; break;; esac
  sleep 30
done
