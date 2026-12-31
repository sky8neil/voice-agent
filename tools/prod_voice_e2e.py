#!/usr/bin/env python3
"""生产端真实 WebRTC 语音会话 —— 用真人录音驱动 controller(:8000)。

证据链:
    真人 WAV → WebRTC(:8000/api/offer) → Pipecat Pipeline → KWS 唤醒
    → ASR 转写 → LLM → TTS → 同时旁路 EventBus → Gateway WS → 本脚本打印

用法:
    .venv/bin/python tools/prod_voice_e2e.py --wav /tmp/rec/audio_1043b9ebcaa7.wav
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
import wave

logging.basicConfig(level=logging.WARNING, format="%(name)s %(levelname)s %(message)s")

import aiohttp
import numpy as np
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import AudioStreamTrack, AudioFrame

WS = "ws://127.0.0.1:8000/gateway/ws"
OFFER = "http://127.0.0.1:8000/api/offer"


class WavTrack(AudioStreamTrack):
    """把 16k 单声道 WAV 按 20ms 实时喂给 WebRTC。"""

    kind = "audio"

    def __init__(self, path: str, speed: float = 1.0, loops: int = 1):
        super().__init__()
        with wave.open(path, "rb") as w:
            if w.getframerate() != 16000 or w.getnchannels() != 1:
                raise SystemExit(f"需 16k 单声道: {w.getframerate()}Hz {w.getnchannels()}ch")
            self._pcm = w.readframes(w.getnframes())
        self._loops = loops
        self._speed = speed
        self._samples = 320  # 20ms @16k
        self._pos = 0
        self._pts = 0
        self._t0: float | None = None
        self.frames_sent = 0

    async def recv(self) -> AudioFrame:
        self.frames_sent += 1
        if self._t0 is None:
            self._t0 = time.monotonic()
            self._base = 0
        # 按 wall-clock 节流
        idx = self._pos
        if idx * self._samples * 2 >= len(self._pcm):
            if self._loops <= 1:
                # 播完后保持静音（不挂断），让 TTS 有输出时间
                self._pos += 1
                await asyncio.sleep(self._samples / 16000 / self._speed)
                return self._silence()
            self._loops -= 1
            self._pos = 0
            idx = 0
        target = self._t0 + (self._pos * self._samples / 16000 / self._speed)
        d = target - time.monotonic()
        if d > 0:
            await asyncio.sleep(d)
        chunk = self._pcm[idx * self._samples * 2:(idx + 1) * self._samples * 2]
        self._pos += 1
        if len(chunk) < self._samples * 2:
            chunk = chunk + b"\x00" * (self._samples * 2 - len(chunk))
        f = AudioFrame(format="s16", layout="mono", samples=self._samples)
        f.sample_rate = 16000
        f.pts = self._pts
        self._pts += self._samples
        f.planes[0].update(chunk)
        return f

    def _silence(self) -> AudioFrame:
        f = AudioFrame(format="s16", layout="mono", samples=self._samples)
        f.sample_rate = 16000
        f.pts = self._pts
        self._pts += self._samples
        f.planes[0].update(b"\x00" * (self._samples * 2))
        return f


async def collect_ws(events: list, stop: asyncio.Event) -> None:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(WS + "?kind=prod_e2e&role=observer") as ws:
                while not stop.is_set():
                    try:
                        msg = await asyncio.wait_for(ws.receive(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        events.append(json.loads(msg.data))
    except Exception as e:  # noqa: BLE001
        print(f"[ws] 结束: {type(e).__name__}: {e}", file=sys.stderr)


async def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--wav", default="/tmp/rec/audio_1043b9ebcaa7.wav")
    p.add_argument("--seconds", type=float, default=45.0)
    p.add_argument("--speed", type=float, default=1.0)
    p.add_argument("--no-observer", action="store_true",
                   help="不连 Gateway，验证无 UI 时 Core 仍正常")
    a = p.parse_args()

    events: list[dict] = []
    stop = asyncio.Event()
    if a.no_observer:
        wst = None
        print("[ws] 已禁用 observer —— 验证无 UI 连接时 Core/语音链路仍正常")
    else:
        wst = asyncio.create_task(collect_ws(events, stop))

    pc = RTCPeerConnection(configuration=RTCConfiguration([]))
    track = WavTrack(a.wav, speed=a.speed)
    pc.addTrack(track)
    recv_audio = bytearray()

    @pc.on("track")
    def _on_track(t):
        async def _drain():
            try:
                while True:
                    fr = await t.recv()
                    recv_audio.extend(bytes(fr.planes[0]))
            except Exception:  # noqa: BLE001
                pass
        asyncio.ensure_future(_drain())

    @pc.on("connectionstatechange")
    async def _on_state():
        print(f"[rtc] state={pc.connectionState}")

    print(f"[rtc] offer → {OFFER}")
    await pc.setLocalDescription(await pc.createOffer())
    async with aiohttp.ClientSession() as s:
        async with s.post(OFFER, json={
            "sdp": pc.localDescription.sdp,
            "type": pc.localDescription.type,
        }) as r:
            if r.status != 200:
                print(f"[rtc] offer 失败 HTTP {r.status}: {await r.text()}", file=sys.stderr)
                stop.set(); wst.cancel()
                return 1
            ans = await r.json()
    await pc.setRemoteDescription(RTCSessionDescription(sdp=ans["sdp"], type=ans["type"]))
    print("[rtc] 已连接，开始送音频 …")

    await asyncio.sleep(a.seconds)
    stop.set()
    await pc.close()
    if wst is not None:
        try:
            await asyncio.wait_for(wst, timeout=5)
        except Exception:  # noqa: BLE001
            wst.cancel()

    print("\n" + "=" * 74)
    print(f"事件流（{len(events)} 条）")
    print("=" * 74)
    for i, e in enumerate(events, 1):
        d = e.get("data") or {}
        extra = ""
        t = e.get("type", "")
        if t == "wake.detected":
            extra = f"keyword={d.get('keyword')}"
        elif t.endswith("transcript.partial") or t.endswith("transcript.final"):
            extra = repr(d.get("text", ""))[:60]
        elif t == "assistant.text.delta":
            extra = repr(d.get("delta") or d.get("text", ""))[:60]
        elif t.startswith("state."):
            extra = f"{d.get('from')}->{d.get('to')} ({d.get('reason')})"
        elif t.startswith("tts."):
            extra = str(d.get("event") or d.get("state") or "")
        elif t == "assistant.interrupted":
            extra = f"mechanism={d.get('mechanism')}"
        print(f"[{i:3d}] {e.get('timestamp', 0):.2f} {t:26s} {extra}")

    kinds = sorted({e.get("type") for e in events})
    print("\n事件类型: " + ", ".join(kinds))
    print(f"收到 TTS 音频字节数: {len(recv_audio)}")
    print(f"本地轨已送出帧数: {track.frames_sent} (≈{track.frames_sent * 0.02:.1f}s 音频)")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
