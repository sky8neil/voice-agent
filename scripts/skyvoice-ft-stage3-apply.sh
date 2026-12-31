#!/bin/bash
# 把阶段 3 FramePicker 写入 NAS 现网 worker（先备份）。
# 只覆盖 geometry + worker 两个文件；不碰 models / registry / 8090 前端。
set -euo pipefail
SRC_DIR="${1:-/tmp/skyvoice-s3-incoming}"
WEB_ROOT=/opt/voice-agent/avatar
STAMP=$(date +%Y%m%d-%H%M%S)
BAK=/var/backups/skyvoice-ft-stage3-$STAMP
mkdir -p "$BAK"
cp -a "$WEB_ROOT/feathertalk_geometry.py" "$WEB_ROOT/feathertalk_worker.py" "$BAK/"
install -o root -g root -m 644 "$SRC_DIR/feathertalk_geometry.py" "$WEB_ROOT/feathertalk_geometry.py"
install -o root -g root -m 644 "$SRC_DIR/feathertalk_worker.py" "$WEB_ROOT/feathertalk_worker.py"
if [[ -f "$SRC_DIR/skyvoice-ft-matte-cpu.py" ]]; then
  install -o root -g root -m 755 "$SRC_DIR/skyvoice-ft-matte-cpu.py" /opt/voice-agent/scripts/skyvoice-ft-matte-cpu.py
fi
echo "backup=$BAK"
/opt/feathertalk/.venv/bin/python -m py_compile "$WEB_ROOT/feathertalk_geometry.py" "$WEB_ROOT/feathertalk_worker.py"
if [[ -f "$SRC_DIR/test_frame_picker.py" ]]; then
  PYTHONPATH="$WEB_ROOT" /opt/feathertalk/.venv/bin/python "$SRC_DIR/test_frame_picker.py"
fi
systemctl restart voice-avatar-feathertalk
sleep 1
systemctl is-active voice-avatar-feathertalk
curl -sS -m 3 http://127.0.0.1:8099/livez || true
echo "ok stage3 apply"
