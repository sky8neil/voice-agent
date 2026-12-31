#!/bin/bash
# skyvoice-ft-bind-loopback.sh — FeatherTalk worker 只听 127.0.0.1，CORS 不再 *
# neilxu: sudo -n /opt/voice-agent/scripts/skyvoice-ft-bind-loopback.sh
set -euo pipefail

UNIT_ETC=/etc/systemd/system/voice-avatar-feathertalk.service
UNIT_DEPLOY=/opt/voice-agent/deploy/systemd/voice-avatar-feathertalk.service
WORKER=/opt/voice-agent/avatar/feathertalk_worker.py
STAMP=$(date +%Y%m%d-%H%M%S)
BAK=/var/backups/skyvoice-ft-8099-${STAMP}

mkdir -p "$BAK"
cp -a -- "$UNIT_ETC" "$BAK/voice-avatar-feathertalk.service.etc"
cp -a -- "$UNIT_DEPLOY" "$BAK/voice-avatar-feathertalk.service.deploy"
cp -a -- "$WORKER" "$BAK/feathertalk_worker.py"
echo "backup=$BAK"
ls -l "$BAK"

# --- unit: bind loopback only ---
for f in "$UNIT_ETC" "$UNIT_DEPLOY"; do
  python3 - "$f" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
t = p.read_text()
old = "--host 0.0.0.0 --port 8099"
new = "--host 127.0.0.1 --port 8099"
if old not in t:
    raise SystemExit(f"FATAL: expected {old!r} in {p}")
p.write_text(t.replace(old, new, 1))
print(f"patched unit {p}")
PY
done

# --- worker: default host + CORS ---
python3 - "$WORKER" <<'PY'
from pathlib import Path
import sys
p = Path(sys.argv[1])
t = p.read_text()
repls = [
    ('        --host 0.0.0.0 --port 8099 \\',
     '        --host 127.0.0.1 --port 8099 \\'),
    ('HTTP（ThreadingHTTPServer，全部 JSON + Access-Control-Allow-Origin: *）：',
     'HTTP（ThreadingHTTPServer，仅 loopback；无 CORS *。浏览器不得直连 8099）：'),
    ('                 threads: int = 2, host: str = "0.0.0.0", port: int = 8099):',
     '                 threads: int = 2, host: str = "127.0.0.1", port: int = 8099):'),
    ('        self.send_header("Access-Control-Allow-Origin", "*")\n'
     '        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")\n'
     '        self.send_header("Access-Control-Allow-Headers", "Content-Type")\n',
     '        # 阶段1：服务只绑 127.0.0.1，浏览器到不了这里；不再发 CORS *。\n'
     '        return\n'),
    ('    parser.add_argument("--host", default="0.0.0.0")',
     '    parser.add_argument("--host", default="127.0.0.1")'),
]
for a, b in repls:
    if a not in t:
        raise SystemExit(f"FATAL: patch anchor missing:\n{a[:120]!r}")
    t = t.replace(a, b, 1)
p.write_text(t)
print(f"patched worker {p}")
PY

# sanity: no remaining 0.0.0.0 / CORS *
if grep -n '0.0.0.0' "$WORKER" "$UNIT_ETC" "$UNIT_DEPLOY"; then
  echo "FATAL: 0.0.0.0 still present" >&2
  exit 1
fi
if grep -n 'Access-Control-Allow-Origin' "$WORKER"; then
  echo "FATAL: CORS header still present" >&2
  exit 1
fi

systemctl daemon-reload
systemctl restart voice-avatar-feathertalk
sleep 1
systemctl is-active voice-avatar-feathertalk

echo "=== listen ==="
ss -lntp | grep 8099 || true

echo "=== loopback health ==="
curl -sS --max-time 3 http://127.0.0.1:8099/health
echo

echo "=== lan should fail ==="
# 本机非 loopback：连 192.168.1.3:8099 必须失败（已不再监听）
if curl -sS --max-time 2 http://192.168.1.3:8099/health; then
  echo
  echo "FATAL: LAN still serves 8099" >&2
  exit 1
else
  echo "LAN 192.168.1.3:8099 unreachable (expected)"
fi

echo "=== 8090 live2d still up ==="
curl -sI --max-time 3 http://127.0.0.1:8090/ | head -3

echo "=== CORS header gone on loopback health ==="
curl -sSI --max-time 3 http://127.0.0.1:8099/health | grep -i access-control || echo "no Access-Control header (expected)"

echo BAK=$BAK
echo OK
