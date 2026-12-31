#!/usr/bin/env python3
"""Stage 3.2 旁路取证观察器 —— 完全只读，不参与 / 不改变 TTS 生命周期与时序。

记录（每 1s 采样，进程消失时落一条死亡记录）：
  pid / start_time / exit_time（检测时刻）/ proc 状态 / RSS / gpu_used
  controller 状态（tts_state, launch_count）/ 最近一次 synth ctx / 最近 session 事件
  TTS 自身日志尾部（含 ggml abort 回溯）

用法：nohup .venv/bin/python tools/s32_tts_watch.py &   （无需 root，只读 /proc）
输出：/tmp/s32_tts_watch.jsonl（事件）+ /tmp/s32_tts_watch.log
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import time
from collections import deque

STATE_URL = "http://127.0.0.1:8000/control/gpu-worker/status"
VLOG = "/mnt/1T/voice-agent.log"
TTSLOG = "/opt/qwentts-cpp/logs/main-8021.log"
OUT_JSONL = os.environ.get("S32_OUT", "/tmp/s32_tts_watch.jsonl")
OUT_LOG = os.environ.get("S32_LOG", "/tmp/s32_tts_watch.log")
PID_MARK = b"/opt/qwentts-cpp/build/tts-server"
CLK = os.sysconf("SC_CLK_TCK") or 100
SAMPLE_S = 1.0
GPU_EVERY = 2.0

_recent = deque(maxlen=400)


def log(msg: str) -> None:
    line = f"{time.strftime('%F %T')} {msg}"
    with open(OUT_LOG, "a") as f:
        f.write(line + "\n")


def emit(rec: dict) -> None:
    with open(OUT_JSONL, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    log("EVENT " + json.dumps(rec, ensure_ascii=False))


def scan_pids() -> list[int]:
    hits = []
    for d in glob.glob("/proc/[0-9]*"):
        pid = int(d.rsplit("/", 1)[1])
        try:
            with open(d + "/cmdline", "rb") as f:
                cmd = f.read()
        except OSError:
            continue
        if PID_MARK in cmd:
            hits.append(pid)
    return sorted(hits)


def uptime() -> float:
    with open("/proc/uptime") as f:
        return float(f.read().split()[0])


def proc_info(pid: int) -> dict:
    info = {"pid": pid}
    try:
        with open(f"/proc/{pid}/stat") as f:
            raw = f.read()
        rp = raw.rindex(")") + 2
        fields = raw[rp:].split()
        info["proc_state"] = fields[0]
        start_ticks = int(fields[19])
        info["elapsed_s"] = round(uptime() - start_ticks / CLK, 1)
        info["start_epoch"] = round(time.time() - info["elapsed_s"], 1)
    except OSError as e:
        info["proc_state"] = f"gone({e.errno})"
    try:
        with open(f"/proc/{pid}/status") as f:
            for ln in f:
                if ln.startswith(("VmRSS:", "Threads:")):
                    k, v = ln.split(":", 1)
                    info[k] = v.strip()
    except OSError:
        pass
    return info


def gpu() -> dict:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.free",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5).stdout.strip()
        u, fr = [int(x) for x in out.split(",")[:2]]
        apps = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5).stdout.strip()
        info = {"used": u, "free": fr, "apps": apps}
    except Exception:
        return {}
    try:
        with open("/proc/net/tcp") as f:  # noqa: F841
            pass
    except OSError:
        pass
    return info


def controller() -> dict:
    try:
        out = subprocess.run(
            ["curl", "-s", "-m", "4", STATE_URL],
            capture_output=True, text=True, timeout=6).stdout
        d = json.loads(out).get("state", {})
        return {k: d.get(k) for k in
                ("tts_state", "asr_state", "launch_count", "last_probe")}
    except Exception:
        return {}


def tail(path: str, n: int = 60) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 60000))
            data = f.read().decode("utf8", "replace")
        return data.splitlines()[-n:]
    except OSError:
        return []


SYNTH = re.compile(r"\[TTS\] synth start: text=.*?ctx=([0-9a-f-]+)")
SESS = re.compile(r"(Client connected|Client disconnected|SESSION (?:started|ended)"
                  r"|STATE: *\w+(?: -> \w+)?|KWS: WAKE|GPU_SUPERVISOR: tts [A-Z]+ -> [A-Z]+)")


def context() -> dict:
    ctx = {}
    lines = tail(VLOG, 80)
    for ln in reversed(lines):
        m = SYNTH.search(ln)
        if m and "last_synth_ctx" not in ctx:
            ctx["last_synth_ctx"] = m.group(1)
            ctx["last_synth_line"] = ln.strip()[:180]
        if "last_session_line" not in ctx:
            ms = SESS.search(ln)
            if ms:
                ctx["last_session_line"] = ln.strip()[:180]
    t = tail(TTSLOG, 40)
    ab = [x for x in t if "abort" in x.lower() or "out of memory" in x.lower()
          or "GGML_ASSERT" in x]
    if ab:
        ctx["tts_log_alert"] = ab[-3:]
    ctx["tts_log_tail"] = t[-3:]
    return ctx


def main() -> None:
    log(f"watch start (read-only) out={OUT_JSONL}")
    known: dict[int, dict] = {}
    last_gpu = 0.0
    g = {}
    while True:
        try:
            now = time.time()
            pids = scan_pids()
            if now - last_gpu >= GPU_EVERY:
                g = gpu()
                last_gpu = now
            for p in pids:
                if p not in known:
                    info = proc_info(p)
                    info.update({"event": "tts_start", "t": now,
                                 "gpu": g, "controller": controller()})
                    info.update(context())
                    known[p] = info
                    emit(info)
                else:
                    known[p]["last_seen"] = now
                    known[p]["last_proc_state"] = proc_info(p).get("proc_state")
            for p in list(known):
                if p not in pids:
                    info = dict(known.pop(p))
                    info.update({"event": "tts_exit", "exit_time": time.strftime('%F %T'),
                                 "t": now, "gpu_at_exit": g,
                                 "controller_at_exit": controller()})
                    info.update(context())
                    info["lifetime_s"] = round(
                        time.time() - info.get("start_epoch", time.time()), 1)
                    emit(info)
            time.sleep(SAMPLE_S)
        except KeyboardInterrupt:
            log("watch stop")
            return
        except Exception as e:  # noqa: BLE001
            log(f"sample error: {e!r}")
            time.sleep(2)


if __name__ == "__main__":
    main()
