#!/bin/bash
# 低优先级跑 lang 全量 u2netp matte。只写 staging，不碰 profiles/lang。
set -euo pipefail
LOGDIR=/opt/voice-agent-data/avatars/staging/logs
DST=/opt/voice-agent-data/avatars/staging/lang/matte-u2
PIDF=$LOGDIR/lang-matte-u2-full.pid
mkdir -p "$LOGDIR" "$DST"
if [[ -f $PIDF ]] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then
  echo already_running pid=$(cat "$PIDF")
  exit 0
fi
nohup nice -n 18 /opt/feathertalk/.venv/bin/python -u /opt/voice-agent/scripts/skyvoice-ft-matte-u2net.py \
  --src /opt/voice-agent-data/avatars/profiles/lang/full_body_img \
  --dst "$DST" \
  --model /home/neilxu/.u2net/u2netp.onnx \
  --threads 1 \
  > "$LOGDIR/lang-matte-u2-full.log" 2>&1 &
echo $! > "$PIDF"
echo started pid=$(cat "$PIDF") log=$LOGDIR/lang-matte-u2-full.log
