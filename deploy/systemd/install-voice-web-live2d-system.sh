#!/bin/bash
# NAS 本机 root 执行：把 Live2D :8090 从 user systemd 升级为系统 systemd，并打开 linger 兜底。
# 用法：sudo bash /opt/voice-agent/deploy/systemd/install-voice-web-live2d-system.sh
set -euo pipefail
if [[ ${EUID} -ne 0 ]]; then
  echo "需要 root。neilxu 无 sudo，请在 NAS 本机用 root 跑。"
  exit 1
fi
UNIT_SRC=/opt/voice-agent/deploy/systemd/voice-web-live2d.service
if [[ ! -f $UNIT_SRC ]]; then
  echo "找不到 $UNIT_SRC"
  exit 1
fi
# 避免 8090 双开
sudo -u neilxu XDG_RUNTIME_DIR=/run/user/1000 systemctl --user disable --now voice-web-live2d 2>/dev/null || true
loginctl enable-linger neilxu
cp "$UNIT_SRC" /etc/systemd/system/voice-web-live2d.service
systemctl daemon-reload
systemctl enable --now voice-web-live2d
sleep 0.4
systemctl --no-pager --full status voice-web-live2d | head -20
curl -sS -o /dev/null -w "http://127.0.0.1:8090/ -> %{http_code}\n" --max-time 5 http://127.0.0.1:8090/
echo "Linger=$(loginctl show-user neilxu -p Linger --value)"
