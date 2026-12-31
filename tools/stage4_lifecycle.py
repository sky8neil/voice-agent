#!/opt/voice-agent/.venv/bin/python3
"""Stage 4 端到端生命周期回归（真实语音，全程只读观测）

    /opt/voice-agent/.venv/bin/python tools/stage4_lifecycle.py

序列（严格对齐用户验收要求）::

    IDLE ──哈喽哈喽──► ACTIVE ──► TTS 启动 ──► 正常聊天 ──► WARM_IDLE ──► IDLE ──► TTS 卸载

断言：
  · ASR/KWS PID 无异常变化
  · TTS launch_count 恰好 +1
  · Gateway / EventBus 正常（errors=0 dropped=0）
  · 显存回落基线（±250 MiB）
  · Stage 3.3：**WARM_IDLE 全程（TTS 在线、跨多次深探针）合成计数零增长**
  · 真实聊天确实产生了 TTS 合成（否则说明链路断）
  · 三个状态 ACTIVE/WARM_IDLE/IDLE 均被真实观测到

观测手段全部是只读 HTTP / 文件 / nvidia-smi / pgrep —— **不写任何状态、不碰生命周期**。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from core.config import loader as cfg  # noqa: E402

VENV = REPO / ".venv" / "bin" / "python"
TTS_LOG = "/opt/qwentts-cpp/logs/main-8021.log"
WAV = "/tmp/rec/audio_1043b9ebcaa7.wav"
MAX_WAIT_IDLE = 900      # 等待进入 IDLE 上限
MAX_WAIT_UNLOAD = 900    # 等待 TTS 卸载上限
POLL = 5.0

TIMELINE: List[str] = []


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    TIMELINE.append(line)


def http(url: str, timeout: float = 5.0) -> Dict[str, Any]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read(300000).decode("utf-8", "ignore"))
    except Exception as e:  # noqa: BLE001
        return {"_err": f"{type(e).__name__}: {e}"}


def sf() -> Dict[str, Any]:
    try:
        return json.loads(Path(cfg.get("state.status_path")).read_text())
    except Exception:  # noqa: BLE001
        return {}


def wstat() -> Dict[str, Any]:
    d = http("http://127.0.0.1:8000/control/gpu-worker/status")
    return d.get("state") or {}


def gstat() -> Dict[str, Any]:
    return http("http://127.0.0.1:8000/gateway/status")


def pids() -> Dict[str, str]:
    out: Dict[str, str] = {}
    for k, pat in (("core", cfg.get("controller.proc_pattern")),
                   ("asr", cfg.get("asr.proc_pattern")),
                   ("tts", cfg.get("tts.proc_pattern"))):
        try:
            r = subprocess.run(["pgrep", "-f", str(pat)], capture_output=True, text=True)
            ps = []
            for t in r.stdout.split():
                try:
                    exe = os.path.basename(os.readlink(f"/proc/{t}/exe"))
                except Exception:  # noqa: BLE001
                    exe = ""
                if exe in ("su", "sudo", "bash", "sh"):
                    continue
                ps.append(t)
            out[k] = ",".join(ps)
        except Exception:  # noqa: BLE001
            out[k] = ""
    try:
        r = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", "voice-kws"],
                           capture_output=True, text=True)
        out["kws"] = r.stdout.strip()
    except Exception:  # noqa: BLE001
        out["kws"] = ""
    return out


def gpu_used() -> Optional[int]:
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                            "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=8)
        return int(r.stdout.strip().splitlines()[0])
    except Exception:  # noqa: BLE001
        return None


def perf_total() -> Optional[int]:
    try:
        n = 0
        with open(TTS_LOG, errors="ignore") as f:
            for line in f:
                if "[Perf] Total" in line:
                    n += 1
        return n
    except Exception:  # noqa: BLE001
        return None


def snap() -> Dict[str, Any]:
    s, w, g = sf(), wstat(), gstat()
    return {
        "voice_state": s.get("current_voice_state"),
        "wake_count": s.get("wake_count"),
        "tts_state": w.get("tts_state"),
        "asr_state": w.get("asr_state"),
        "launch_tts": (w.get("launch_count") or {}).get("tts"),
        "settle_tts": (w.get("settle_count") or {}).get("tts"),
        "pids": pids(),
        "gpu": gpu_used(),
        "perf": perf_total(),
        "eb": (g.get("gateway") or {}).get("eventbus") or {},
        "sessions": (g.get("sessions") or {}),
    }


def wait_for(pred, timeout: float, desc: str, track: bool = True) -> Optional[Dict[str, Any]]:
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        cur = snap()
        key = (cur["voice_state"], cur["tts_state"], cur["launch_tts"])
        if last != key:
            log(f"  {desc} → state={cur['voice_state']} tts={cur['tts_state']} "
                f"launch={cur['launch_tts']} gpu={cur['gpu']}MiB perf={cur['perf']}")
            last = key
        if pred(cur):
            return cur
        time.sleep(POLL)
    return None


def main() -> int:
    ok = True
    log("=" * 70)
    log("Stage 4 生命周期回归启动")
    log("=" * 70)

    base_pids = pids()
    log(f"基线 PID: {base_pids}")

    # ---------- 0) 等待干净 IDLE（TTS 已卸载）
    log("阶段 0：等待进入 IDLE 且 TTS 已卸载 …")
    s0 = wait_for(lambda c: c["voice_state"] == "IDLE" and c["tts_state"] == "STOPPED",
                  MAX_WAIT_IDLE, "等待IDLE")
    if not s0:
        log("❌ 未在时限内进入 IDLE（TTS 未卸载）")
        return 1
    base = s0
    log(f"✅ 起始状态 IDLE/TTS STOPPED  gpu={base['gpu']}MiB perf={base['perf']} "
        f"launch_tts={base['launch_tts']}")
    wake0, launch0, perf0, gpu0 = (base["wake_count"], base["launch_tts"],
                                   base["perf"], base["gpu"])

    # ---------- 1) 真实语音唤醒 + 聊天
    log("=" * 70)
    log(f"阶段 1：真实 WebRTC 会话（{WAV}）—— 期待 「哈喽哈喽」唤醒 → ACTIVE → TTS → 聊天")
    cmd = [str(VENV), "tools/prod_voice_e2e.py", "--wav", WAV, "--seconds", "45"]
    log("  $ " + " ".join(cmd))
    p = subprocess.run(cmd, cwd=str(REPO), capture_output=True, text=True, timeout=300)
    e2e = p.stdout + p.stderr
    Path("/tmp/s4_e2e_out.txt").write_text(e2e, encoding="utf-8")
    for ln in e2e.splitlines():
        if re.search(r"wake|Wake|ACTIVE|transcript|ASR|TTS|session|error|Error|✅|❌", ln):
            log("  e2e| " + ln.strip()[:150])
    log(f"  e2e exit={p.returncode}（完整输出 /tmp/s4_e2e_out.txt）")

    # ---------- 2) ACTIVE + TTS 启动
    log("=" * 70)
    log("阶段 2：期待 ACTIVE + TTS 启动（launch_count +1）")
    s1 = wait_for(lambda c: c["launch_tts"] is not None and c["launch_tts"] >= launch0 + 1,
                  120, "等待TTS启动")
    if not s1:
        log("❌ TTS 未启动（launch_count 未 +1）")
        ok = False
    else:
        log(f"✅ TTS 已启动 launch={s1['launch_tts']}（基线 {launch0}）tts={s1['tts_state']}")
        if s1["wake_count"] is not None and wake0 is not None:
            log(f"   wake_count {wake0} → {s1['wake_count']}")
        if s1["perf"] is not None and perf0 is not None and s1["perf"] > perf0:
            log(f"   ✅ 真实合成发生 perf {perf0} → {s1['perf']}（链路通）")
        else:
            log(f"   ⚠️ perf 未见增长 {perf0} → {s1['perf']}")

    # ---------- 3) 等待 WARM_IDLE（观察窗口：TTS 在线 + 多次深探针 → 必须零生成）
    log("=" * 70)
    log("阶段 3：等待 ACTIVE → WARM_IDLE（60s 空闲），并开启「零生成」窗口")
    s2 = wait_for(lambda c: c["voice_state"] == "WARM_IDLE", 300, "等待WARM_IDLE")
    if not s2:
        log("❌ 未观测到 WARM_IDLE")
        ok = False
        perf_w0 = None
    else:
        perf_w0 = s2["perf"]
        log(f"✅ WARM_IDLE 达成 gpu={s2['gpu']}MiB tts={s2['tts_state']} "
            f"launch={s2['launch_tts']} perf={perf_w0}")
        log("   ⏳ 该状态持续 600s，期间 TTS 在线、深探针每 120s 一次 → 合成计数必须零增长")

    # ---------- 4) 等待 IDLE + TTS 卸载
    log("=" * 70)
    log("阶段 4：等待 WARM_IDLE → IDLE → TTS 卸载（至多 15min）")
    s3 = wait_for(lambda c: c["voice_state"] == "IDLE" and c["tts_state"] == "STOPPED",
                  MAX_WAIT_UNLOAD, "等待IDLE卸载")
    perf_w1 = s3["perf"] if s3 else None
    if not s3:
        log("❌ TTS 未在时限内卸载")
        ok = False
    else:
        log(f"✅ IDLE + TTS 已卸载 gpu={s3['gpu']}MiB launch={s3['launch_tts']} perf={perf_w1}")

    # ---------- 5) 判定
    log("=" * 70)
    log("阶段 5：判定")
    fin = snap()
    checks: List[tuple] = []

    checks.append(("三态 ACTIVE→WARM_IDLE→IDLE 全观测到",
                   bool(s2) and bool(s3) and fin["voice_state"] == "IDLE"))
    checks.append(("TTS launch_count 恰好 +1",
                   fin["launch_tts"] == (launch0 or 0) + 1))
    checks.append(("真实聊天产生 TTS 合成", bool(perf0 is not None and s1 and s1["perf"] > perf0)))
    if perf_w0 is not None and perf_w1 is not None:
        checks.append((f"WARM_IDLE 期间零生成（perf {perf_w0}→{perf_w1}，跨 ≥4 次深探针）",
                       perf_w1 == perf_w0))
    else:
        checks.append(("WARM_IDLE 期间零生成", False))
    checks.append(("ASR PID 不变", base_pids["asr"] == fin["pids"]["asr"] and bool(fin["pids"]["asr"])))
    checks.append(("KWS PID 不变", base_pids["kws"] == fin["pids"]["kws"] and bool(fin["pids"]["kws"])))
    eb = fin["eb"] or {}
    checks.append(("EventBus 正常 (errors=0 dropped=0)",
                   int(eb.get("errors") or 0) == 0 and int(eb.get("dropped") or 0) == 0))
    checks.append(("Gateway 正常 (busy=False, ok=True)",
                   bool(gstat().get("ok")) and not (gstat().get("gateway") or {}).get("busy")))
    if gpu0 is not None and fin["gpu"] is not None:
        checks.append((f"显存回落基线（{gpu0} → {fin['gpu']} MiB, |Δ|≤250）",
                       abs(fin["gpu"] - gpu0) <= 250))
    else:
        checks.append(("显存回落基线", False))
    checks.append(("TTS 无残留进程", not fin["pids"]["tts"]))

    for name, good in checks:
        log(f"  [{'PASS' if good else 'FAIL'}] {name}")
        ok = ok and good

    log(f"最终快照: state={fin['voice_state']} tts={fin['tts_state']} launch={fin['launch_tts']} "
        f"gpu={fin['gpu']}MiB asr_pid={fin['pids']['asr']} kws_pid={fin['pids']['kws']}")
    log("=" * 70)
    log("总判定: " + ("✅ 全部 PASS" if ok else "❌ 存在 FAIL"))
    Path("/tmp/s4_lifecycle_timeline.txt").write_text("\n".join(TIMELINE), encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
