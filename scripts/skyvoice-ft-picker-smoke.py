#!/usr/bin/env python3
"""阶段 3 抽帧验收：load lang → 推 1.5s PCM → picker_index 必须单调递增（wrap 允许），禁止 0→N→0 折返。

只打 loopback 8099，测完 unload。不切 Voice Core backend。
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
    "resolution": {"width": 1278, "height": 720, "face_crop": 152, "face_inner": 144, "face_border": 4},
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


def req(method: str, path: str, data: bytes | None = None, timeout: float = 20.0, query: str = ""):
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


def main() -> int:
    print("=== FT picker smoke ===")
    st, live = req("GET", "/livez")
    assert st == 200 and live.get("live") is True, live
    st, _ = req("POST", "/load", json.dumps(SPEC).encode(), timeout=60)
    assert st == 200
    pcm = sine_pcm16_24k(1.5)
    st, acc = req("POST", "/audio", pcm, query="?sr=24000")
    print("audio", st, acc)
    idx = []
    speaking_flags = []
    t0 = time.time()
    while time.time() - t0 < 2.0:
        time.sleep(0.08)
        _, s = req("GET", "/state")
        idx.append(int(s.get("picker_index", -1)))
        speaking_flags.append(bool(s.get("picker_speaking")))
        print("poll", s.get("frames_generated"), "idx", idx[-1], "spk", speaking_flags[-1], "st", s.get("state"))
    req("POST", "/ctrl/interrupt")
    req("POST", "/unload")
    rising = [i for i in idx if i >= 0]
    print("indices", rising)
    if len(rising) < 3:
        print("FAIL too few picker samples", rising)
        return 1
    # speaking 期间不得出现 大数→小数 且差值 > 2（wrap 除外：6841→0/1）
    bounced = False
    for a, b in zip(rising, rising[1:]):
        if b + 2 < a and not (a > 6000 and b < 10):
            bounced = True
            print("BOUNCE", a, "->", b)
    if bounced:
        print("FAIL ping-pong still present")
        return 1
    if not any(speaking_flags):
        print("FAIL picker_speaking never true")
        return 1
    print("PICKER_SMOKE_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
