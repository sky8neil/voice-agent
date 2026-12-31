#!/bin/bash
# 只把 liu 的 full_body_img 解到 staging，不写 registry、不碰现网 profiles。
set -euo pipefail
TAR=/home/neilxu/downloads/feathertalk/feathertalk_liu_200ep.tar.zst
DST=/opt/voice-agent-data/avatars/staging/liu
LOG=/opt/voice-agent-data/avatars/staging/logs/liu-unpack.log
mkdir -p "$DST" "$(dirname "$LOG")"
if [[ -d $DST/full_body_img ]] && [[ $(ls "$DST/full_body_img" | wc -l) -gt 100 ]]; then
  echo already_unpacked count=$(ls "$DST/full_body_img" | wc -l)
  exit 0
fi
# 只抽 full_body_img，跳过 pth/mp4
tar -I zstd -xf "$TAR" -C "$DST" --strip-components=1 --wildcards '*/full_body_img/*'
echo unpacked_jpg=$(ls "$DST/full_body_img" | wc -l) | tee -a "$LOG"
