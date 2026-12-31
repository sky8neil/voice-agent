#!/bin/bash
# skyvoice-ft-stage1-health.sh — /livez ≠ /readyz，queue.frames 改名，GET /state 降噪
# neilxu: sudo -n /opt/voice-agent/scripts/skyvoice-ft-stage1-health.sh
set -euo pipefail
WORKER=/opt/voice-agent/avatar/feathertalk_worker.py
STAMP=$(date +%Y%m%d-%H%M%S)
BAK=/var/backups/skyvoice-ft-8099-stage1health-${STAMP}
mkdir -p "$BAK"
cp -a -- "$WORKER" "$BAK/feathertalk_worker.py"
echo "backup=$BAK"

python3 - "$WORKER" <<'PY'
from pathlib import Path
import sys
p = Path(sys.argv[1])
t = p.read_text()

# --- docstring routes ---
old_doc = """    GET  /health          服务/队列/已加载信息
    POST /load            body = registry.bind() 的 profile spec；失败回滚旧 spec
    POST /unload          释放 session / 清音频 / 回 idle
    POST /audio?sr=24000  裸 PCM16LE 单声道；立即 202，只入队
    POST /ctrl/interrupt  清音频 + 冻结 idle 基准帧；返回清掉的字节数
    POST /ctrl/idle       回 idle（保留最近帧）
    GET  /state           计数与耗时
    GET  /mjpeg           multipart/x-mixed-replace JPEG 流（idle 2fps 保活）
    GET  /frame.jpg       单帧快照（调试）
"""
new_doc = """    GET  /livez           进程存活（HTTP 200；与人物是否加载无关）
    GET  /readyz          人物已加载可接音频（未加载 HTTP 503）
    GET  /health          聚合快照。ok/live=进程活；ready=人物已加载。勿用 ok 当 ready
    POST /load            body = registry.bind() 的 profile spec；失败回滚旧 spec
    POST /unload          释放 session / 清音频 / 回 idle
    POST /audio?sr=24000  裸 PCM16LE 单声道；立即 202，只入队
    POST /ctrl/interrupt  清音频 + 冻结 idle 基准帧；返回清掉的字节数
    POST /ctrl/idle       回 idle（保留最近帧）
    GET  /state           计数与耗时（成功访问默认不写 info）
    GET  /mjpeg           multipart/x-mixed-replace JPEG 流（idle 2fps 保活）
    GET  /frame.jpg       单帧快照（调试）
"""
if old_doc not in t:
    raise SystemExit("FATAL: docstring routes missing")
t = t.replace(old_doc, new_doc, 1)

old_health = '''    def health(self) -> dict:
        with self.lock:
            return {
                "ok": True,
                "service": "feathertalk-worker",
                "version": VERSION,
                "ready": bool(self._ready),
                "device": self._device_label(),
                "loaded": {
                    "avatar_id": self._avatar_id,
                    "fps": self._fps,
                    "frames": self._frame_count,
                },
                "queue": {
                    "audio_bytes": int(self._audio.nbytes),
                    "frames": int(self._frames_generated),
                },
                "uptime_s": round(time.time() - self.started_at, 3),
            }
'''
new_health = '''    def livez(self) -> dict:
        return {"ok": True, "live": True, "service": "feathertalk-worker", "version": VERSION}

    def readyz(self) -> dict:
        with self.lock:
            ready = bool(self._ready)
            return {
                "ok": ready,
                "ready": ready,
                "avatar_id": self._avatar_id,
                "frames": int(self._frame_count),
            }

    def health(self) -> dict:
        """ok/live = 进程活。ready = 人物已加载。禁止把 ok 当成 ready。"""
        with self.lock:
            ready = bool(self._ready)
            frames_gen = int(self._frames_generated)
            return {
                "ok": True,
                "live": True,
                "service": "feathertalk-worker",
                "version": VERSION,
                "ready": ready,
                "device": self._device_label(),
                "loaded": {
                    "avatar_id": self._avatar_id,
                    "fps": self._fps,
                    "frames": self._frame_count,
                },
                "queue": {
                    "audio_bytes": int(self._audio.nbytes),
                    "frames_generated_total": frames_gen,
                    "frames": frames_gen,  # deprecated alias of frames_generated_total
                },
                "uptime_s": round(time.time() - self.started_at, 3),
            }
'''
if old_health not in t:
    raise SystemExit("FATAL: health() missing")
t = t.replace(old_health, new_health, 1)

old_log = '''    def log_message(self, fmt, *args):  # noqa: A003
        _log(f"{self.address_string()} {fmt % args}")
'''
new_log = '''    def log_message(self, fmt, *args):  # noqa: A003
        # Core 每秒轮询 /state /health，成功访问不写 info
        try:
            path = (self.path or "").split("?", 1)[0]
        except Exception:  # noqa: BLE001
            path = ""
        if path in ("/health", "/state", "/livez", "/readyz"):
            return
        _log(f"{self.address_string()} {fmt % args}")
'''
if old_log not in t:
    raise SystemExit("FATAL: log_message missing")
t = t.replace(old_log, new_log, 1)

old_get = '''            if path == "/health":
                self._send_json(200, w.health())
            elif path == "/state":
                self._send_json(200, w.state())
'''
new_get = '''            if path == "/livez":
                self._send_json(200, w.livez())
            elif path == "/readyz":
                body = w.readyz()
                self._send_json(200 if body.get("ready") else 503, body)
            elif path == "/health":
                self._send_json(200, w.health())
            elif path == "/state":
                self._send_json(200, w.state())
'''
if old_get not in t:
    raise SystemExit("FATAL: do_GET health/state missing")
t = t.replace(old_get, new_get, 1)

p.write_text(t)
print("patched worker")
PY

/opt/feathertalk/.venv/bin/python -m py_compile "$WORKER"
echo SYNTAX_OK
systemctl restart voice-avatar-feathertalk
sleep 1
systemctl is-active voice-avatar-feathertalk
ss -lntp | grep 8099 || { echo FATAL: not listening; exit 1; }

python3 - <<'PY'
import json, urllib.request, urllib.error

def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        try:
            obj = json.loads(body)
        except Exception:
            obj = {"raw": body[:200]}
        return e.code, obj

st, live = fetch("http://127.0.0.1:8099/livez")
print("livez", st, live)
assert st == 200 and live.get("live") is True and live.get("ok") is True

st, ready = fetch("http://127.0.0.1:8099/readyz")
print("readyz", st, ready)
assert st == 503 and ready.get("ready") is False

st, health = fetch("http://127.0.0.1:8099/health")
print("health", st, "ok", health.get("ok"), "ready", health.get("ready"),
      "live", health.get("live"), "q", health.get("queue"))
assert st == 200 and health.get("ok") is True and health.get("ready") is False
assert health.get("live") is True
assert "frames_generated_total" in health["queue"]

st, state = fetch("http://127.0.0.1:8099/state")
print("state", st, state.get("ready"), state.get("avatar_id"))
assert st == 200 and state.get("ready") is False
print("HEALTH_OK")
PY

echo BAK=$BAK
echo OK
