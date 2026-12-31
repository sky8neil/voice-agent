#!/usr/bin/env python3
"""Stage 5.1 真人插话验收 —— 真实 WebRTC 语音 + 真实 Gateway 事件。

与 tools/prod_voice_e2e.py 的区别：本工具**按事件驱动注入音频**，而不是盲目连续播放：
    1. 先送「唤醒/问句」片段（真人录音）
    2. 等 `tts.speaking {phase:start}`（= 助手真的开始播报了）
    3. 立刻注入「插话」片段（另一段真人录音）→ VAD 在播报中检测到用户说话
    4. 观察是否出现 `assistant.interrupted`，并在轮次表里给出全部时序

这样每一轮都是**可判定**的插话（而不是"碰巧重叠"）。证据全部来自真实进程：
    真人 WAV → WebRTC(:8000) → Pipecat Pipeline → VAD/ASR/LLM/TTS → EventBus → Gateway WS

用法:
    .venv/bin/python tools/stage51_bargein_e2e.py --rounds 5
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


def load_pcm(path: str, start: float = 0.0, dur: float = 10.0, gain: float = 1.0) -> bytes:
    """裁一段 16k 单声道 PCM（可选增益）。"""
    with wave.open(path, "rb") as w:
        if w.getframerate() != SR or w.getnchannels() != 1:
            raise SystemExit(f"需 16k 单声道: {path} {w.getframerate()}Hz {w.getnchannels()}ch")
        w.setpos(int(start * SR))
        raw = w.readframes(int(dur * SR))
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) * gain
    return np.clip(a, -32768, 32767).astype(np.int16).tobytes()


class ScriptedTrack(AudioStreamTrack):
    """可随时"换片"的音频轨：驱动器决定此刻播什么（默认静音）。"""

    kind = "audio"

    def __init__(self) -> None:
        super().__init__()
        self._buf = b""
        self._pos = 0
        self._pts = 0
        self._loop = False
        self.played: list[tuple[float, str, float]] = []
        self.frames_silent = 0

    def play(self, pcm: bytes, tag: str, loop: bool = False) -> None:
        self._buf, self._pos, self._loop = pcm, 0, loop
        self.played.append((time.monotonic(), tag, len(pcm) / 2 / SR))

    def stop(self) -> None:
        self._buf, self._pos, self._loop = b"", 0, False

    def _frame(self, chunk: bytes) -> AudioFrame:
        f = AudioFrame(format="s16", layout="mono", samples=FRAME)
        f.sample_rate = SR
        f.pts = self._pts
        self._pts += FRAME
        f.planes[0].update(chunk)
        return f

    async def recv(self) -> AudioFrame:
        await asyncio.sleep(FRAME / SR)  # 20ms 实时节拍
        if not self._buf or self._pos * FRAME * 2 >= len(self._buf):
            if self._buf and self._loop and self._pos > 0:
                self._pos = 0
            else:
                self.frames_silent += 1
                return self._frame(b"\x00" * (FRAME * 2))
        chunk = self._buf[self._pos * FRAME * 2:(self._pos + 1) * FRAME * 2]
        self._pos += 1
        if len(chunk) < FRAME * 2:
            chunk = chunk + b"\x00" * (FRAME * 2 - len(chunk))
        return self._frame(chunk)


class Ev:
    """事件收集 + 条件等待。"""

    def __init__(self) -> None:
        self.all: list[dict] = []
        self.t0 = time.monotonic()

    def add(self, e: dict) -> None:
        e["_t"] = round(time.monotonic() - self.t0, 3)
        self.all.append(e)

    def types(self, want: str | None = None) -> list[str]:
        return [e["type"] for e in self.all if want is None or e["type"] == want]

    async def wait_for(self, pred, timeout: float, since: int | None = None) -> dict | None:
        """轮询等待某事件出现（返回该事件）。

        since: 从该索引起扫描。**必须**在「注入插话」时取标记后传入 ——
        否则 speech_start 与 interruption 的到达顺序不固定（打断帧由
        UserTurnProcessor 发出，可能早于 observer 的 speech_start 事件抵达
        Gateway），顺序等待会漏掉已经到达的事件。
        """
        t_end = time.monotonic() + timeout
        seen = len(self.all) if since is None else since
        while time.monotonic() < t_end:
            for e in self.all[seen:]:
                if pred(e):
                    return e
            seen = len(self.all)
            await asyncio.sleep(0.05)
        return None


async def ws_collector(ev: Ev, stop: asyncio.Event) -> None:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(WS + "?kind=stage51_bargein&role=observer") as ws:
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
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--question-wav", default="/tmp/rec/audio_1043b9ebcaa7.wav")
    ap.add_argument("--question-from", type=float, default=0.0)
    ap.add_argument("--question-dur", type=float, default=12.0)
    ap.add_argument("--barge-wav", default="/tmp/rec/audio_683115a4d42c.wav")
    ap.add_argument("--barge-from", type=float, default=28.0)
    ap.add_argument("--barge-dur", type=float, default=8.0)
    ap.add_argument("--gain", type=float, default=2.0, help="整数倍增益（录音偏小）")
    ap.add_argument("--tts-timeout", type=float, default=30.0)
    ap.add_argument("--settle", type=float, default=10.0)
    ap.add_argument("--out", default="/tmp/stage51/e2e.json")
    a = ap.parse_args()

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
    print(f"[rtc] 已连接；开始 {a.rounds} 轮插话（问句 {a.question_dur}s → 等 TTS → 插话 {a.barge_dur}s）")
    await asyncio.sleep(3.0)  # 让 pipeline/VAD 就绪

    rounds: list[dict] = []
    for i in range(1, a.rounds + 1):
        print(f"\n--- 第 {i}/{a.rounds} 轮 ---")
        mark = len(ev.all)
        track.play(q_pcm, f"Q{i}")
        t_q = time.monotonic()
        tts = await ev.wait_for(
            lambda e: e["type"] == "tts.speaking" and (e.get("data") or {}).get("phase") == "start",
            timeout=a.tts_timeout,
        )
        r: dict = {"round": i, "tts_start": None, "barge_at": None, "interrupted_at": None,
                   "tts_stop_at": None, "speech_start_at": None, "speech_end_at": None,
                   "tts_bytes_round": 0}
        if tts is None:
            r["verdict"] = "NO_TTS（LLM/TTS 未在超时内开始播报）"
            rounds.append(r)
            print(f"    ! 未等到 tts.speaking（超时 {a.tts_timeout}s）")
            await asyncio.sleep(a.settle)
            continue
        r["tts_start"] = round(tts["_t"] - (t_q - ev.t0), 3)
        print(f"    tts.speaking start 已到（问句后 {r['tts_start']}s）→ 立刻注入插话")
        nb = len(tts_bytes)
        barge_mark = len(ev.all)          # ← 注入时刻标记（两个等待共用，避免顺序竞态）
        track.play(b_pcm, f"B{i}")
        t_b = time.monotonic()
        r["barge_at"] = 0.0
        # 等「用户说话开始」在 TTS 播报中真实出现 + 是否出现打断
        ss = await ev.wait_for(lambda e: e["type"] == "user.speech_start", timeout=8.0, since=barge_mark)
        r["speech_start_at"] = round(ss["_t"] - (t_b - ev.t0), 3) if ss else None
        itr = await ev.wait_for(lambda e: e["type"] == "assistant.interrupted", timeout=8.0, since=barge_mark)
        r["interrupted_at"] = round(itr["_t"] - (t_b - ev.t0), 3) if itr else None
        st = await ev.wait_for(
            lambda e: e["type"] == "tts.speaking" and (e.get("data") or {}).get("phase") == "stop",
            timeout=a.settle,
        )
        r["tts_stop_at"] = round(st["_t"] - (t_b - ev.t0), 3) if st else None
        se = await ev.wait_for(lambda e: e["type"] == "user.speech_end", timeout=a.settle)
        r["speech_end_at"] = round(se["_t"] - (t_b - ev.t0), 3) if se else None
        r["tts_bytes_round"] = len(tts_bytes) - nb
        tail_ev = ev.all[barge_mark:]
        r["events_round"] = [e["type"] for e in tail_ev]
        # 打断之后是否真的有「新话 → ASR → LLM → 新回复」
        idx = next((j for j, e in enumerate(tail_ev) if e["type"] == "assistant.interrupted"), None)
        after = [e["type"] for e in (tail_ev[idx + 1:] if idx is not None else [])]
        r["new_transcript_after"] = after.count("user.transcript.final")
        r["new_reply_after"] = after.count("assistant.text.done")
        r["verdict"] = "OK" if (r["speech_start_at"] is not None and r["interrupted_at"] is not None) else (
            "SPEECH_START_ONLY（VAD 真实检测到，但 Pipecat 未发出打断帧）"
            if r["speech_start_at"] is not None else "NO_SPEECH_START"
        )
        print(f"    speech_start={r['speech_start_at']} interrupted={r['interrupted_at']} "
              f"tts_stop={r['tts_stop_at']} 判定={r['verdict']}")
        rounds.append(r)
        # 等本轮收尾（新回复播完/状态回稳），避免下一轮与残留 TTS 重叠
        await ev.wait_for(lambda e: e["type"] == "assistant.text.done", timeout=a.settle)
        await asyncio.sleep(2.0)

    track.stop()
    await asyncio.sleep(1.0)
    stop.set()
    await pc.close()
    try:
        await asyncio.wait_for(wst, timeout=5)
    except Exception:  # noqa: BLE001
        wst.cancel()

    out = {
        "rounds": rounds,
        "events_total": len(ev.all),
        "event_counts": {t: ev.types(t).count(t) for t in sorted(set(ev.types()))},
        "tts_audio_bytes": len(tts_bytes),
        "ok_rounds": sum(1 for r in rounds if r.get("verdict") == "OK"),
        "speech_start_rounds": sum(1 for r in rounds if r.get("speech_start_at") is not None),
        "interrupted_rounds": sum(1 for r in rounds if r.get("interrupted_at") is not None),
    }
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=2))

    print("\n" + "=" * 78)
    print(f"轮次汇总（{len(rounds)} 轮）：OK={out['ok_rounds']}  "
          f"检测到真人说话={out['speech_start_rounds']}  观测到打断={out['interrupted_rounds']}")
    print("=" * 78)
    for r in rounds:
        print(f"  #{r['round']}  speech_start={r['speech_start_at']}  interrupted={r['interrupted_at']}  "
              f"tts_stop={r['tts_stop_at']}  TTS音频={r['tts_bytes_round']/2/SR:.1f}s  {r['verdict']}")
    print("\n事件计数：")
    for t, c in out["event_counts"].items():
        print(f"  {t:28s} {c}")
    print(f"\nTTS 音频总量 {len(tts_bytes)/2/SR:.1f}s → {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
