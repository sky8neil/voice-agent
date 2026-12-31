#!/usr/bin/env python3
"""Stage 3.3 验收：连续 N 次 TTS start -> health ready -> stop（不含任何真实合成）。

判定标准：
  · 每次 start 返回 ok=True 且 state=READY
  · 每次 stop 后 tts_state=STOPPED（进程消失、:8021 关闭）
  · launch_count 每次恰好 +1
  · 全程不出现 unexpected STOPPED / CUDA OOM / ggml_abort 新增
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:8000/control/gpu-worker"
TTS_LOG = "/opt/qwentts-cpp/logs/main-8021.log"
VA_LOG = "/mnt/1T/voice-agent.log"
N = int(sys.argv[1]) if len(sys.argv) > 1 else 30


def post(ep: str, timeout: float = 120.0) -> dict:
    req = urllib.request.Request(f"{BASE}/{ep}", method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def status() -> dict:
    with urllib.request.urlopen(f"{BASE}/status", timeout=10) as r:
        return json.loads(r.read().decode())["state"]


def count(pat: str, path: str) -> int:
    return int(subprocess.run(["grep", "-ac", pat, path],
                              capture_output=True, text=True).stdout.strip() or 0)


def main() -> int:
    st0 = status()
    lc0 = st0.get("launch_count", {}).get("tts", 0)
    oom0, ab0 = count("out of memory", TTS_LOG), count("ggml_abort", TTS_LOG)
    us0 = count("tts unexpectedly STOPPED", VA_LOG)
    print(f"基线: launch_count.tts={lc0} OOM={oom0} abort={ab0} unexpectedSTOPPED={us0}")
    print(f"asr_state={st0.get('asr_state')} tts_state={st0.get('tts_state')}\n")

    ok_c = bad_c = 0
    rows = []
    for i in range(1, N + 1):
        t0 = time.time()
        try:
            r = post("start/tts")
            st = (r.get("result") or {}).get("state") or r.get("state")
            lc_a = status().get("launch_count", {}).get("tts", 0)
            ready = bool(r.get("ok")) and st == "READY"
            # 确认探针路径：从 last_probe 读三级键
            lp = status().get(f"tts_last_probe") or {}
            deep = lp.get("deep") or {}
            gen = deep.get("generated_audio")
            r2 = post("stop/tts")
            st2 = status().get("tts_state")
            stopped = bool(r2.get("ok")) and st2 == "STOPPED"
            lc_b = status().get("launch_count", {}).get("tts", 0)
            delta = lc_b - lc_a + 1          # start 前→后 = +1
            good = ready and stopped and (lc_b - lc_a == 0)
            ok_c += good
            bad_c += (not good)
            rows.append((i, st, st2, delta, deep.get("mode"), deep.get("stage"),
                         gen, round(time.time() - t0, 1)))
            flag = "✅" if good else "❌"
            print(f"{flag} #{i:02d} start={st} stop={st2} launch+1 "
                  f"probe={deep.get('mode')}/{deep.get('stage')} "
                  f"gen={gen} {round(time.time()-t0,1)}s")
        except Exception as e:  # noqa: BLE001
            bad_c += 1
            print(f"❌ #{i:02d} EXC {type(e).__name__}: {e}")
        time.sleep(1.0)

    st1 = status()
    lc1 = st1.get("launch_count", {}).get("tts", 0)
    oom1, ab1 = count("out of memory", TTS_LOG), count("ggml_abort", TTS_LOG)
    us1 = count("tts unexpectedly STOPPED", VA_LOG)
    print(f"\n结果: {ok_c}/{N} 成功")
    print(f"launch_count.tts: {lc0} -> {lc1}  (期望 {lc0 + N})")
    print(f"CUDA OOM: {oom0} -> {oom1}   ggml_abort: {ab0} -> {ab1}   "
          f"unexpected STOPPED: {us0} -> {us1}")
    print(f"asr_state={st1.get('asr_state')} tts_state={st1.get('tts_state')}")
    allok = (ok_c == N and lc1 == lc0 + N and oom1 == oom0
             and ab1 == ab0 and us1 == us0)
    print("VERDICT:", "ALL PASS ✅" if allok else "FAIL ❌")
    with open("/tmp/s33_cycle.json", "w") as f:
        json.dump({"rows": rows, "ok": ok_c, "n": N, "lc": [lc0, lc1],
                   "oom": [oom0, oom1], "abort": [ab0, ab1],
                   "unexpected": [us0, us1]}, f, ensure_ascii=False, indent=1)
    return 0 if allok else 1


if __name__ == "__main__":
    raise SystemExit(main())
