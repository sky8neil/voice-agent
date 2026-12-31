#!/usr/bin/env python3
"""Stage 3.3：真实短句合成验收（走生产 /v1/audio/speech 正常路径，非探针）。"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request

TTS = "http://127.0.0.1:8021"
CTL = "http://127.0.0.1:8000/control/gpu-worker"
LOG = "/opt/qwentts-cpp/logs/main-8021.log"
LINES = [
    "你好，这是一次语音合成测试。",
    "今天天气不错，适合出门散步。",
    "请帮我定一个明天早上七点的闹钟。",
    "客厅的灯已经打开了。",
    "好的，我明白了。",
]


def post_json(url: str, payload: dict, timeout: float = 120.0):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        return r.status, data, round(time.time() - t0, 2)


def cnt(pat: str) -> int:
    return int(subprocess.run(["grep", "-ac", pat, LOG],
                              capture_output=True, text=True).stdout.strip() or 0)


def main() -> int:
    # 启动 TTS（新探针，零生成）
    req = urllib.request.Request(f"{CTL}/start/tts", method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        st = json.loads(r.read().decode())
    print("start ->", st.get("ok"), st.get("state") or (st.get("result") or {}).get("state"))
    perf0 = cnt(r"\[Perf\] Total")
    print(f"合成前 perf_total={perf0}\n")

    ok = 0
    for i, s in enumerate(LINES, 1):
        try:
            code, data, dt = post_json(f"{TTS}/v1/audio/speech",
                                       {"input": s, "voice": "serena",
                                        "response_format": "wav"})
            n = len(data)
            good = code == 200 and n > 10000 and data[:4] == b"RIFF"
            ok += good
            if good:
                with open(f"/tmp/s33_synth_{i}.wav", "wb") as f:
                    f.write(data)
            print(f"{'✅' if good else '❌'} #{i} http={code} bytes={n} RIFF={data[:4]==b'RIFF'} {dt}s  「{s}」")
        except Exception as e:  # noqa: BLE001
            print(f"❌ #{i} EXC {type(e).__name__}: {e}")
        time.sleep(0.5)

    time.sleep(2)
    perf1 = cnt(r"\[Perf\] Total")
    print(f"\n合成后 perf_total={perf1}  (期望 +{len(LINES)})")
    print(f"结果: {ok}/{len(LINES)} 成功")
    print("VERDICT:", "ALL PASS ✅" if (ok == len(LINES) and perf1 - perf0 == len(LINES))
          else "FAIL ❌")
    return 0 if ok == len(LINES) else 1


if __name__ == "__main__":
    raise SystemExit(main())
