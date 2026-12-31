#!/bin/bash
# one-shot: fill empty _cors() so worker can start
set -euo pipefail
WORKER=/opt/voice-agent/avatar/feathertalk_worker.py
python3 - "$WORKER" <<'PY'
from pathlib import Path
import sys
p = Path(sys.argv[1])
t = p.read_text()
old = '''    def _cors(self) -> None:
        # 阶段1：服务只绑 127.0.0.1，浏览器到不了这里；不再发 CORS *。

    def _send_json(self, code: int, obj: dict) -> None:
'''
new = '''    def _cors(self) -> None:
        # 阶段1：服务只绑 127.0.0.1，浏览器到不了这里；不再发 CORS *。
        return

    def _send_json(self, code: int, obj: dict) -> None:
'''
if old not in t:
    raise SystemExit('FATAL: _cors anchor missing or already fixed')
p.write_text(t.replace(old, new, 1))
print('patched _cors pass')
PY
/opt/feathertalk/.venv/bin/python -m py_compile "$WORKER"
echo SYNTAX_OK
systemctl restart voice-avatar-feathertalk
sleep 1
systemctl is-active voice-avatar-feathertalk
ss -lntp | grep 8099 || true
curl -sS --max-time 3 http://127.0.0.1:8099/health; echo
echo OK
