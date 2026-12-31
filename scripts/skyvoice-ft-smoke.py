#!/usr/bin/env python3
"""FeatherTalk worker smoke (P0-2). Loopback only. Always unload at the end.

Does NOT switch Voice Core backend. Daily 8090 stays Live2D.
"""
from __future__ import annotations

import json
import math
import struct
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8099"
SPEC = {
    "avatar_id": "lang",
    "backend": "feathertalk",
    "fps": 25,
    "device": "cpu",
    "threads": 2,
    "resolution": {
        "width": 1278,
        "height": 720,
        "face_crop": 152,
        "face_inner": 144,
        "face_border": 4,
    },
    "model": {
        "path": "/opt/voice-agent-data/avatars/profiles/lang/model/model.onnx",
        "format": "onnx",
        "inputs": {"image": "input", "audio": "audio"},
        "output": "output",
    },
    "audio_encoder": {
        "type": "feather_hubert",
        "path": "/opt/voice-agent-data/avatars/common/feathertalk/feather_hubert.onnx",
        "sample_rate": 16000,
        "normalize": True,
        "frames_per_chunk": 25,
    },
    "full_body_img": {
        "path": "/opt/voice-agent-data/avatars/profiles/lang/full_body_img",
        "count": 6842,
        "ext": "jpg",
    },
    "landmarks": {
        "path": "/opt/voice-agent-data/avatars/profiles/lang/landmarks",
        "count": 6842,
        "ext": "lms",
        "format": "text",
    },
}


def req(method: str, path: str, data: bytes | None = None, timeout: float = 10.0, query: str = ""):
    url = BASE + path + query
    r = urllib.request.Request(url, data=data, method=method)
    if data is not None and not path.startswith("/audio"):
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            body = resp.read()
            return resp.status, json.loads(body.decode() or "{}") if body else {}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            obj = json.loads(raw.decode() or "{}")
        except Exception:
            obj = {"raw": raw[:200].decode("utf-8", "replace")}
        return e.code, obj


def sine_pcm16_24k(seconds: float = 1.5, freq: float = 220.0) -> bytes:
    sr = 24000
    n = int(sr * seconds)
    amp = 8000
    samples = [int(amp * math.sin(2 * math.pi * freq * i / sr)) for i in range(n)]
    return struct.pack("<" + "h" * n, *samples)


def fail(msg: str, **extra) -> None:
    print("SMOKE_FAIL", msg, extra)
    sys.exit(1)


def main() -> int:
    print("=== FT smoke start ===")
    st, live = req("GET", "/livez")
    print("livez", st, live)
    if st != 200 or not live.get("live"):
        fail("livez", st=st, live=live)

    st, ready = req("GET", "/readyz")
    print("readyz before load", st, ready)

    print("POST /load lang (may take tens of seconds)...")
    t0 = time.time()
    st, loaded = req("POST", "/load", json.dumps(SPEC).encode("utf-8"), timeout=90.0)
    print("load", st, loaded, "sec", round(time.time() - t0, 1))
    if st != 200 or not loaded.get("ok") or not loaded.get("ready"):
        fail("load", st=st, loaded=loaded)

    st, ready = req("GET", "/readyz")
    print("readyz after load", st, ready)
    if st != 200 or not ready.get("ready") or ready.get("avatar_id") != "lang":
        fail("readyz after load", st=st, ready=ready)

    st, health = req("GET", "/health")
    print("health after load ready", health.get("ready"), "avatar", health.get("loaded"))
    if not health.get("ready"):
        fail("health.ready false after load")

    st0, state0 = req("GET", "/state")
    frames0 = int(state0.get("frames_generated") or 0)
    print("frames before audio", frames0)

    pcm = sine_pcm16_24k(1.5)
    print("POST /audio bytes", len(pcm))
    st, acc = req("POST", "/audio", pcm, timeout=10.0, query="?sr=24000")
    print("audio", st, acc)
    if st != 202 or not acc.get("ok"):
        fail("audio", st=st, acc=acc)
    if int(acc.get("accepted_bytes") or 0) != len(pcm):
        fail("accepted_bytes mismatch", got=acc.get("accepted_bytes"), want=len(pcm))
    if int(acc.get("samples_16k") or 0) < 10000:
        fail("samples_16k too small", acc=acc)

    grew = False
    last = state0
    for i in range(20):
        time.sleep(0.5)
        st, last = req("GET", "/state")
        fg = int(last.get("frames_generated") or 0)
        print(f"  poll {i} frames={fg} state={last.get('state')} infer_ms={last.get('last_infer_ms')} q={last.get('queue_depth')}")
        if fg > frames0:
            grew = True
            break
    if not grew:
        fail("frames_generated did not increase", last=last)

    st, irq = req("POST", "/ctrl/interrupt", b"")
    print("interrupt", st, irq)
    if st != 200 or not irq.get("ok"):
        fail("interrupt", st=st, irq=irq)

    st, un = req("POST", "/unload", b"")
    print("unload", st, un)
    if st != 200 or un.get("ready") is not False:
        fail("unload", st=st, un=un)

    st, ready = req("GET", "/readyz")
    print("readyz after unload", st, ready)
    if st != 503 or ready.get("ready"):
        fail("still ready after unload", st=st, ready=ready)

    print("SMOKE_OK")
    return 0


if __name__ == "__main__":
    rc = 1
    try:
        rc = main()
    except Exception as e:
        print("SMOKE_FAIL exception", type(e).__name__, e)
        rc = 1
    finally:
        try:
            req("POST", "/unload", b"", timeout=5.0)
        except Exception:
            pass
    sys.exit(rc)
