#!/usr/bin/env bash
# ---------------------------------------------------------------
# fetch_with_monitor.sh — 带速度监控 + 自动换源的下载工具
#   规则: 预计 >10MB 的下载，若连续 120s 平均速度 < 200 KiB/s -> 中止并切换下一源
#   支持 curl 断点续传 (-C -)，续传后校验最终大小
# 用法: fetch_with_monitor.sh <输出文件> <期望大小(byte,可空)> <url1> [url2 ...]
# ---------------------------------------------------------------
set -uo pipefail

OUT="$1"; shift
EXPECT="${1:-}"; shift
[[ "$EXPECT" == "-" ]] && EXPECT=""

MIN_BPS=$((200 * 1024))          # 200 KiB/s
WINDOW=120                       # 连续 120s 低于阈值则切换
URLS=("$@")
mkdir -p "$(dirname "$OUT")"

log() { echo "[$(date '+%F %T')] $*"; }

for i in "${!URLS[@]}"; do
  URL="${URLS[$i]}"
  log "▶ 尝试源 $((i+1))/${#URLS[@]}: $URL"
  START_TS=$(date +%s)
  START_BYTES=0
  [[ -f "$OUT" ]] && START_BYTES=$(stat -c%s "$OUT")

  # 后台启动下载(支持续传)，记录进度到临时文件
  curl -sSL --retry 1 --retry-delay 3 -C - -o "$OUT" \
       --write-out '%{size_download} %{speed_download} %{http_code}' \
       "$URL" > /tmp/.fwm_wout.$$ 2>/tmp/.fwm_err.$$ &
  CPID=$!
  echo "$CPID" > /tmp/.fwm_pid.$$

  LOW_SINCE=""
  ABORTED=0
  while kill -0 "$CPID" 2>/dev/null; do
    sleep 10
    NOW=$(date +%s)
    CUR=$( [[ -f "$OUT" ]] && stat -c%s "$OUT" || echo 0 )
    ELAPSED=$((NOW - START_TS))
    DELTA=$((CUR - START_BYTES))
    if [[ $ELAPSED -gt 0 ]]; then
      AVG=$((DELTA / ELAPSED))
    else
      AVG=0
    fi
    if [[ $AVG -lt $MIN_BPS ]]; then
      if [[ -z "$LOW_SINCE" ]]; then LOW_SINCE=$NOW; fi
      LOW_DUR=$((NOW - LOW_SINCE))
    else
      LOW_SINCE=""; LOW_DUR=0
    fi
    log "   ... 已下载 $((CUR/1024)) KiB | 平均 $((AVG/1024)) KiB/s | 低速持续 ${LOW_DUR}s"

    # 低速连续超过窗口 -> 中止
    if [[ -n "$LOW_SINCE" && $LOW_DUR -ge $WINDOW ]]; then
      log "   ✖ 连续 ${LOW_DUR}s 平均速度 < 200 KiB/s — 中止当前源"
      kill "$CPID" 2>/dev/null; sleep 1; kill -9 "$CPID" 2>/dev/null
      ABORTED=1
      break
    fi
    # 已下载完成判断
    if [[ -n "$EXPECT" && "$CUR" -ge "$EXPECT" ]]; then break; fi
  done
  wait "$CPID" 2>/dev/null
  FINAL_BYTES=$( [[ -f "$OUT" ]] && stat -c%s "$OUT" || echo 0 )
  TOTAL_ELAPSED=$(( $(date +%s) - START_TS ))
  FINAL_AVG=$(( TOTAL_ELAPSED > 0 ? FINAL_BYTES / TOTAL_ELAPSED : 0 ))

  if [[ $ABORTED -eq 1 ]]; then
    log "   源失败(低速)，删除不完整文件后切换下一源"
    rm -f "$OUT"
    continue
  fi

  if [[ -n "$EXPECT" && "$FINAL_BYTES" -ne "$EXPECT" ]]; then
    log "   ✖ 大小不符: 得到 ${FINAL_BYTES}B, 期望 ${EXPECT}B — 切换下一源"
    rm -f "$OUT"
    continue
  fi

  log "   ✔ 下载完成: $(numfmt --to=iec "$FINAL_BYTES") | 总耗时 ${TOTAL_ELAPSED}s | 平均 $((FINAL_AVG/1024)) KiB/s | 源: $URL"
  echo "$URL" > "${OUT}.source"
  exit 0
done

log "✖ 所有源均失败"
exit 1
