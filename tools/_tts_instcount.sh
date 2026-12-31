#!/bin/bash
# Stage 3.1 回归：每 2s 采样 tts-server 实例数（证明任何时刻 <=1）
OUT=/tmp/s31_instcount.log
: > "$OUT"
while true; do
  n=$(ps -eo args --no-headers | grep -c 'qwentts-cpp/build/tts-server')
  pids=$(pgrep -f 'qwentts-cpp/build/tts-server' | tr '\n' ',' )
  echo "$(date '+%H:%M:%S') count=$n pids=$pids" >> "$OUT"
  if [ "$n" -gt 1 ]; then echo "!!! MUL...[truncated]