#!/bin/bash
# skyvoice-full-backup.sh — 天音项目改动前完整备份（只读复制，不改服务）
# 由 neilxu 通过: sudo -n /opt/voice-agent/scripts/skyvoice-full-backup.sh
set -euo pipefail

STAMP="$(date +%Y%m%d-%H%M%S)"
DEST_ROOT="/mnt/1T/skyvoice-backup-20260914"
DEST="${DEST_ROOT}/pre-opt-${STAMP}"
LOG="${DEST}/BACKUP.log"

mkdir -p "$DEST"/{systemd,meta}
exec > >(tee -a "$LOG") 2>&1

echo "=== skyvoice full backup start $(date --iso-8601=seconds) ==="
echo "user=$(id -u):$(id -un) dest=$DEST"

require_dir() {
  local p="$1"
  if [[ ! -d "$p" ]]; then
    echo "FATAL: missing $p" >&2
    exit 1
  fi
}

require_dir /opt/voice-agent
require_dir /opt/feathertalk
require_dir /opt/voice-agent-data

echo "=== pre-backup runtime snapshot ==="
{
  echo "# captured $(date --iso-8601=seconds)"
  echo
  echo "## id"
  id
  echo
  echo "## df"
  df -hT / /opt /home /mnt/1T
  echo
  echo "## listen"
  ss -lntp | grep -E ':8000|:8090|:8099|:8010|:8021|:8070' || true
  echo
  echo "## voice units"
  systemctl list-units --type=service --all --no-pager | grep -iE 'voice|avatar|feather|live2d' || true
  echo
  echo "## PIDs"
  systemctl show voice-avatar-feathertalk -p MainPID -p NRestarts -p ActiveState -p FragmentPath --no-pager || true
  systemctl show voice-web-live2d -p MainPID -p NRestarts -p ActiveState -p FragmentPath --no-pager || true
  systemctl show voice-kws -p MainPID -p NRestarts -p ActiveState -p FragmentPath --no-pager || true
  echo
  echo "## health 8099"
  curl -fsS --max-time 3 http://127.0.0.1:8099/health || echo "8099 health failed"
  echo
  echo "## state 8099"
  curl -fsS --max-time 3 http://127.0.0.1:8099/state || echo "8099 state failed"
  echo
  echo "## gateway status excerpt"
  curl -fsS --max-time 3 http://127.0.0.1:8000/gateway/status || echo "gateway status failed"
  echo
} > "${DEST}/meta/runtime-before.txt"

echo "=== copy systemd units ==="
for u in voice-avatar-feathertalk voice-web-live2d voice-kws; do
  src="/etc/systemd/system/${u}.service"
  if [[ -f "$src" ]]; then
    cp -a -- "$src" "${DEST}/systemd/"
    echo "copied $src"
  else
    echo "WARN: missing $src"
  fi
done
# 仓库内 unit 副本
if [[ -d /opt/voice-agent/deploy/systemd ]]; then
  mkdir -p "${DEST}/systemd/deploy-copy"
  cp -a /opt/voice-agent/deploy/systemd/. "${DEST}/systemd/deploy-copy/"
fi

echo "=== rsync trees ==="
rsync -aHAX --info=stats2 -- \
  /opt/voice-agent/ "${DEST}/voice-agent/"
rsync -aHAX --info=stats2 -- \
  /opt/feathertalk/ "${DEST}/feathertalk/"
rsync -aHAX --info=stats2 -- \
  /opt/voice-agent-data/ "${DEST}/voice-agent-data/"

echo "=== sizes ==="
{
  echo "source:"
  du -sb /opt/voice-agent /opt/feathertalk /opt/voice-agent-data
  echo "backup:"
  du -sb "${DEST}/voice-agent" "${DEST}/feathertalk" "${DEST}/voice-agent-data" "$DEST"
} | tee "${DEST}/meta/sizes.txt"

echo "=== file counts ==="
{
  for pair in \
    "/opt/voice-agent:${DEST}/voice-agent" \
    "/opt/feathertalk:${DEST}/feathertalk" \
    "/opt/voice-agent-data:${DEST}/voice-agent-data"; do
    src="${pair%%:*}"
    dst="${pair##*:}"
    sc=$(find "$src" -xdev -printf '.' | wc -c)
    dc=$(find "$dst" -xdev -printf '.' | wc -c)
    echo "$src count=$sc"
    echo "$dst count=$dc"
    if [[ "$sc" != "$dc" ]]; then
      echo "FATAL: file/dir count mismatch $src vs $dst" >&2
      exit 1
    fi
  done
} | tee "${DEST}/meta/counts.txt"

echo "=== key file hashes (content not printed) ==="
{
  while IFS= read -r f; do
    [[ -f "$f" ]] || continue
    sha256sum -- "$f"
  done <<'EOF'
/opt/voice-agent/.env
/opt/voice-agent/voice_agent_stage2.py
/opt/voice-agent/avatar/feathertalk_worker.py
/opt/voice-agent/avatar/feathertalk.py
/opt/voice-agent/avatar/manager.py
/opt/voice-agent/clients/web/src/live2d/lip_sync.ts
/opt/voice-agent/clients/web/src/avatar/FeatherTalkVideoView.ts
/opt/voice-agent/deploy/systemd/voice-avatar-feathertalk.service
/etc/systemd/system/voice-avatar-feathertalk.service
/etc/systemd/system/voice-web-live2d.service
/etc/systemd/system/voice-kws.service
/opt/voice-agent-data/avatars/registry.yaml
/opt/voice-agent-data/avatars/profiles/avatar02/manifest.yaml
/opt/voice-agent-data/avatars/profiles/lang/manifest.yaml
EOF
} | tee "${DEST}/meta/key-sha256.txt"

echo "=== rsync checksum verify (read-only compare) ==="
rsync -aHAX --dry-run --checksum --itemize-changes -- \
  /opt/voice-agent/ "${DEST}/voice-agent/" | tee "${DEST}/meta/rsync-verify-voice-agent.txt"
rsync -aHAX --dry-run --checksum --itemize-changes -- \
  /opt/feathertalk/ "${DEST}/feathertalk/" | tee "${DEST}/meta/rsync-verify-feathertalk.txt"
rsync -aHAX --dry-run --checksum --itemize-changes -- \
  /opt/voice-agent-data/ "${DEST}/voice-agent-data/" | tee "${DEST}/meta/rsync-verify-voice-agent-data.txt"

verify_empty() {
  local f="$1"
  # rsync itemize with no differences should be empty (stats go to stderr via --info? we used --info=stats2 only on copy)
  if [[ -s "$f" ]]; then
    echo "FATAL: checksum drift recorded in $f" >&2
    cat "$f" >&2
    exit 1
  fi
  echo "OK empty $f"
}
verify_empty "${DEST}/meta/rsync-verify-voice-agent.txt"
verify_empty "${DEST}/meta/rsync-verify-feathertalk.txt"
verify_empty "${DEST}/meta/rsync-verify-voice-agent-data.txt"

cat > "${DEST}/RESTORE.md" <<EOF
# 天音备份回滚说明

备份时间: ${STAMP}
备份目录: ${DEST}

## 回滚前

1. 先停相关服务，避免覆盖正在写入的文件。
2. 只回滚本次改动涉及的树，不要无脑覆盖全部，除非确认需要。

## 回滚命令示例（root）

\`\`\`bash
systemctl stop voice-avatar-feathertalk voice-web-live2d
# 按需: 停 Core（voicectl），不要误伤 ASR/KWS/TTS 除非必要

rsync -aHAX -- ${DEST}/voice-agent/ /opt/voice-agent/
rsync -aHAX -- ${DEST}/feathertalk/ /opt/feathertalk/
rsync -aHAX -- ${DEST}/voice-agent-data/ /opt/voice-agent-data/
cp -a -- ${DEST}/systemd/voice-avatar-feathertalk.service /etc/systemd/system/
systemctl daemon-reload
systemctl start voice-avatar-feathertalk voice-web-live2d
\`\`\`

回滚后核对:

- \`curl -fsS http://127.0.0.1:8099/health\`
- \`curl -fsS http://127.0.0.1:8000/gateway/status\`
- \`systemctl is-active voice-avatar-feathertalk voice-web-live2d voice-kws\`
EOF

# 指针：始终指向最新一次完整备份
ln -sfn "pre-opt-${STAMP}" "${DEST_ROOT}/LATEST"

echo "=== backup complete $(date --iso-8601=seconds) ==="
echo "DEST=${DEST}"
echo "LATEST=${DEST_ROOT}/LATEST"
echo "OK"
