#!/usr/bin/env python3
"""Live2D 嘴型 × 真实 TTS 事件 —— 四场景验收驱动（只驱动音频，不碰生产代码）。

链路与 tools/stage51_bargein_e2e.py 完全一致（真人 WAV → WebRTC(:8000) →
Pipecat → VAD/ASR/LLM/TTS → EventBus → Gateway WS），额外把每个关键事件带上
**绝对 epoch 毫秒**，以便与浏览器探针（live2d_probe.mjs 采样的 mouthValue
时间线）逐点对齐。

场景:
    T1 正常回答   : 问句 → tts.speaking{start} → 自然 tts.speaking{stop}
    T2 barge-in  : 问句 → tts start → 注入插话 → assistant.interrupted + tts stop
    T3 连续两轮   : T1 流程 ×2，检查 start/stop 不串台、不卡死
    T4 无 TTS    : 纯静音一段时间，确认没有任何 tts.speaking

用法:
    .venv/bin/python tools/live2d_tts_e2e.py --tests 1,2,3,4 --out /tmp/live2d_test/e2e.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
import wave
from pathlib import Path

logging.basicConfig(level=logging.WARNING, format="%(name)s %(levelname)s %(message)s")

import aiohttp
import numpy as np
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import AudioFrame, AudioStreamTrack

WS = "ws://127.0.0.1:8000/gateway/ws"
OFFER = "http://127.0.0.1:8000/api/offer"
SR = 16000
FRAME = 320  # 20ms


def now_ms() -> int:
    return int(time.time() * 1000)


def load_pcm(path: str, start: float = 0.0, dur: float = 10.0, gain: float = 1.0) -> bytes:
    with wave.open(path, "rb") as w:
        if w.getframerate() != SR or w.getnchannels() != 1:
            raise SystemExit(f"需 16k 单声道: {path} {w.getframerate()}Hz {w.getnchannels()}ch")
        w.setpos(int(start * SR))
        raw = w.readframes(int(dur * SR))
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) * gain
    return np.clip(a, -32768, 32767).astype(np.int16).tobytes()


class ScriptedTrack(AudioStreamTrack):
    """可随时换片的音频轨（默认静音）。"""

    kind = "audio"

    def __init__(self) -> None:
        super().__init__()
        self._buf = b""
        self._pos = 0
        self._pts = 0
        self.frames_silent = 0
        self.tag: str | None = None

    def play(self, pcm: bytes, tag: str) -> None:
        self._buf, self._pos, self.tag = pcm, 0, tag

    def stop(self) -> None:
        self._buf, self._pos, self.tag = b"", 0, None

    def _frame(self, chunk: bytes) -> AudioFrame:
        f = AudioFrame(format="s16", layout="mono", samples=FRAME)
        f.sample_rate = SR
        f.pts = self._pts
        self._pts += FRAME
        f.planes[0].update(chunk)
        return f

    async def recv(self) -> AudioFrame:
        await asyncio.sleep(FRAME / SR)
        if not self._buf or self._pos * FRAME * 2 >= len(self._buf):
            self.frames_silent += 1
            return self._frame(b"\x00" * (FRAME * 2))
        chunk = self._buf[self._pos * FRAME * 2:(self._pos + 1) * FRAME * 2]
        self._pos += 1
        if len(chunk) < FRAME * 2:
            chunk = chunk + b"\x00" * (FRAME * 2 - len(chunk))
        return self._frame(chunk)


class Ev:
    """事件收集 + 条件等待（带 epoch 毫秒）。"""

    def __init__(self) -> None:
        self.all: list[dict] = []
        self.t0 = time.monotonic()
        self.epoch0 = now_ms()

    def add(self, e: dict) -> None:
        e["_t"] = round(time.monotonic() - self.t0, 3)
        e["_epoch"] = now_ms()
        self.all.append(e)

    async def wait_for(self, pred, timeout: float, since: int | None = None) -> dict | None:
        t_end = time.monotonic() + timeout
        seen = len(self.all) if since is None else since
        while time.monotonic() < t_end:
            for e in self.all[seen:]:
                if pred(e):
                    return e
            seen = len(self.all)
            await asyncio.sleep(0.05)
        return None


def is_tts(phase: str):
    return lambda e: e["type"] == "tts.speaking" and (e.get("data") or {}).get("phase") == phase


async def ws_collector(ev: Ev, stop: asyncio.Event) -> None:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(WS + "?kind=live2d_e2e&role=observer") as ws:
                while not stop.is_set():
                    try:
                        msg = await asyncio.wait_for(ws.receive(), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        ev.add(json.loads(msg.data))
    except Exception as e:  # noqa: BLE001
        print(f"[ws] 结束: {type(e).__name__}: {e}", file=sys.stderr)


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tests", default="1,2,3,4")
    ap.add_argument("--question-wav", default="/tmp/rec/audio_683115a4d42c.wav")
    ap.add_argument("--question-from", type=float, default=0.0)
    ap.add_argument("--question-dur", type=float, default=20.0)
    ap.add_argument("--barge-wav", default="/tmp/rec/audio_683115a4d42c.wav")
    ap.add_argument("--barge-from", type=float, default=28.0)
    ap.add_argument("--barge-dur", type=float, default=8.0)
    ap.add_argument("--gain", type=float, default=2.0)
    ap.add_argument("--tts-timeout", type=float, default=35.0)
    ap.add_argument("--stop-timeout", type=float, default=60.0)
    ap.add_argument("--barge-delay-ms", type=int, default=1500,
                    help="TTS 开始后延迟多久注入插话（0=立刻，默认 1.5s 让它说到一半）")
    ap.add_argument("--idle-secs", type=float, default=12.0, help="T4 静音观察时长")
    ap.add_argument("--quiesce-secs", type=float, default=5.0,
                    help="T4 前等待「无 tts.speaking」的静默时长，避免上一轮 TTS 尾巴污染")
    ap.add_argument("--out", default="/tmp/live2d_test/e2e.json")
    a = ap.parse_args()
    tests = [t.strip() for t in a.tests.split(",") if t.strip()]

    q_pcm = load_pcm(a.question_wav, a.question_from, a.question_dur, a.gain)
    b_pcm = load_pcm(a.barge_wav, a.barge_from, a.barge_dur, a.gain)

    ev = Ev()
    stop = asyncio.Event()
    wst = asyncio.create_task(ws_collector(ev, stop))

    pc = RTCPeerConnection(configuration=RTCConfiguration([]))
    track = ScriptedTrack()
    pc.addTrack(track)
    tts_bytes = bytearray()

    @pc.on("track")
    def _on_track(t):
        async def _drain():
            try:
                while True:
                    fr = await t.recv()
                    tts_bytes.extend(bytes(fr.planes[0]))
            except Exception:  # noqa: BLE001
                pass
        asyncio.ensure_future(_drain())

    await pc.setLocalDescription(await pc.createOffer())
    async with aiohttp.ClientSession() as s:
        async with s.post(OFFER, json={"sdp": pc.localDescription.sdp,
                                       "type": pc.localDescription.type}) as r:
            if r.status != 200:
                print(f"[rtc] offer 失败 HTTP {r.status}: {await r.text()}", file=sys.stderr)
                stop.set(); wst.cancel(); return 1
            ans = await r.json()
    await pc.setRemoteDescription(RTCSessionDescription(sdp=ans["sdp"], type=ans["type"]))
    print(f"[rtc] 已连接（{OFFER}）epoch={now_ms()}", flush=True)
    await asyncio.sleep(3.0)

    out: dict = {"t_start": ev.epoch0, "phases": {}, "tests": tests}

    def mark(name: str, **kw) -> dict:
        rec = {"epoch": now_ms(), **kw}
        out["phases"][name] = rec
        kv = " ".join(f"{k}={v}" for k, v in kw.items())
        print(f"[PHASE] {name} epoch={rec['epoch']} {kv}", flush=True)
        return rec

    # ------------------------------------------------------------------ T1
    if "1" in tests:
        print("\n--- T1 正常回答 ---", flush=True)
        m = len(ev.all)
        track.play(q_pcm, "Q1")
        q_epoch = now_ms()
        st = await ev.wait_for(is_tts("start"), timeout=a.tts_timeout)
        if st is None:
            mark("T1", verdict="NO_TTS", question_epoch=q_epoch)
        else:
            nb = len(tts_bytes)
            sp = await ev.wait_for(is_tts("stop"), timeout=a.stop_timeout)
            mark("T1",
                 question_epoch=q_epoch,
                 tts_start_epoch=st["_epoch"],
                 tts_stop_epoch=sp["_epoch"] if sp else None,
                 latency_s=round((st["_epoch"] - q_epoch) / 1000, 2),
                 speak_s=round((sp["_epoch"] - st["_epoch"]) / 1000, 2) if sp else None,
                 tts_bytes=len(tts_bytes) - nb,
                 verdict="OK" if sp is not None else "NO_STOP")
        track.stop()
        await asyncio.sleep(3.0)

    # ------------------------------------------------------------------ T2
    if "2" in tests:
        print("\n--- T2 barge-in ---", flush=True)
        m = len(ev.all)
        track.play(q_pcm, "Q2")
        q_epoch = now_ms()
        st = await ev.wait_for(is_tts("start"), timeout=a.tts_timeout)
        if st is None:
            mark("T2", verdict="NO_TTS", question_epoch=q_epoch)
        else:
            if a.barge_delay_ms > 0:
                await asyncio.sleep(a.barge_delay_ms / 1000)
            barge_mark = len(ev.all)
            b_epoch = now_ms()
            track.play(b_pcm, "B2")
            ss = await ev.wait_for(lambda e: e["type"] == "user.speech_start", timeout=8.0, since=barge_mark)
            itr = await ev.wait_for(lambda e: e["type"] == "assistant.interrupted", timeout=8.0, since=barge_mark)
            # 只认「注入之后的第一条」stop（否则会等到下一轮新回复的 stop）
            sp = await ev.wait_for(is_tts("stop"), timeout=a.stop_timeout, since=barge_mark)
            mark("T2",
                 question_epoch=q_epoch,
                 tts_start_epoch=st["_epoch"],
                 barge_epoch=b_epoch,
                 speech_start_epoch=ss["_epoch"] if ss else None,
                 interrupted_epoch=itr["_epoch"] if itr else None,
                 tts_stop_epoch=sp["_epoch"] if sp else None,
                 speak_s=round((b_epoch - st["_epoch"]) / 1000, 2),
                 interrupt_latency_ms=(itr["_epoch"] - b_epoch) if itr else None,
                 verdict="OK" if itr is not None else "NO_INTERRUPT")
        track.stop()
        await asyncio.sleep(4.0)

    # ------------------------------------------------------------------ T3
    if "3" in tests:
        print("\n--- T3 连续两轮 ---", flush=True)
        rounds = []
        for i in (1, 2):
            track.play(q_pcm, f"Q3-{i}")
            q_epoch = now_ms()
            st = await ev.wait_for(is_tts("start"), timeout=a.tts_timeout)
            if st is None:
                rounds.append({"round": i, "verdict": "NO_TTS", "question_epoch": q_epoch})
                await asyncio.sleep(3.0)
                continue
            sp = await ev.wait_for(is_tts("stop"), timeout=a.stop_timeout)
            rounds.append({
                "round": i, "question_epoch": q_epoch,
                "tts_start_epoch": st["_epoch"],
                "tts_stop_epoch": sp["_epoch"] if sp else None,
                "speak_s": round((sp["_epoch"] - st["_epoch"]) / 1000, 2) if sp else None,
                "verdict": "OK" if sp is not None else "NO_STOP",
            })
            track.stop()
            await asyncio.sleep(2.0)
        out["phases"]["T3"] = {"epoch": now_ms(), "rounds": rounds}
        print(f"[PHASE] T3 rounds={json.dumps(rounds, ensure_ascii=False)}", flush=True)

    # ------------------------------------------------------------------ T4
    if "4" in tests:
        print(f"\n--- T4 无 TTS（静音 {a.idle_secs}s）---", flush=True)
        track.stop()
        # 先等链路彻底静默 quiesce_secs 秒（无任何事件），避免上一轮 TTS 尾巴污染窗口
        last_len = -1
        quiet_since = None
        t_limit = time.monotonic() + a.quiesce_secs + 25
        while time.monotonic() < t_limit:
            await asyncio.sleep(0.5)
            if len(ev.all) != last_len:
                last_len = len(ev.all)
                quiet_since = time.monotonic()
                continue
            if quiet_since is not None and time.monotonic() - quiet_since >= a.quiesce_secs:
                break
        m = len(ev.all)
        t_start = now_ms()
        await asyncio.sleep(a.idle_secs)
        tts_seen = [e["_epoch"] for e in ev.all[m:] if e["type"] == "tts.speaking"]
        mark("T4", idle_start_epoch=t_start, idle_end_epoch=now_ms(),
             tts_events=len(tts_seen), tts_epochs=tts_seen,
             verdict="OK" if not tts_seen else "UNEXPECTED_TTS")

    stop.set()
    await pc.close()
    try:
        await asyncio.wait_for(wst, timeout=5)
    except Exception:  # noqa: BLE001
        wst.cancel()

    out["event_counts"] = {t: sum(1 for e in ev.all if e["type"] == t)
                           for t in sorted({e["type"] for e in ev.all})}
    out["events"] = [{k: e[k] for k in ("type", "_epoch") if k in e} |
                     ({"phase": (e.get("data") or {}).get("phase")} if e["type"] == "tts.speaking" else {})
                     for e in ev.all]
    out["tts_audio_s"] = round(len(tts_bytes) / 2 / SR, 2)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=2))

    print("\n" + "=" * 70)
    for k, v in out["phases"].items():
        print(f"  {k}: {json.dumps(v, ensure_ascii=False)}")
    print(f"  TTS 音频总量 {out['tts_audio_s']}s → {a.out}")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
