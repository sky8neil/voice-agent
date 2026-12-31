#!/usr/bin/env python3
"""WebRTC 音频 idle 恢复验收（Stage 5.4）。

复现用户场景：真实 WebRTC 会话里，静默期**完全不发 RTP**（模拟页面后台/麦克风暂停），
随后播放「唤醒词+问题」录音，检查第一次就唤醒、首段音频不丢。

用法:
  python3 tools/audio_idle_probe.py --gaps 5,60 --out /tmp/audio_probe/idle.json
  # A/B（关掉守卫复现问题）: AUDIO_RECEIVER_GUARD=0 + 重启 Core 后再跑
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import aiohttp
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

from live2d_tts_e2e import OFFER, Ev, ScriptedTrack, load_pcm, now_ms, ws_collector


class GapTrack(ScriptedTrack):
    """pause() 期间完全不发帧（真 RTP 空档）；resume() 后恢复。"""

    def __init__(self) -> None:
        super().__init__()
        self._paused = False
        self.recv_calls = 0

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    async def recv(self):
        self.recv_calls += 1
        while self._paused:
            await asyncio.sleep(0.02)
        return await super().recv()


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gaps", default="5,60", help="静默时长列表（秒），每段后说一次唤醒词")
    ap.add_argument("--wav", default="/tmp/rec/audio_683115a4d42c.wav")
    ap.add_argument("--from", dest="frm", type=float, default=0.0)
    ap.add_argument("--dur", type=float, default=20.0)
    ap.add_argument("--gain", type=float, default=2.0)
    ap.add_argument("--wake-timeout", type=float, default=12.0)
    ap.add_argument("--tts-timeout", type=float, default=35.0)
    ap.add_argument("--out", default="/tmp/audio_probe/idle.json")
    a = ap.parse_args()
    gaps = [float(x) for x in a.gaps.split(",") if x.strip()]

    pcm = load_pcm(a.wav, a.frm, a.dur, a.gain)
    ev = Ev()
    stop = asyncio.Event()
    wst = asyncio.create_task(ws_collector(ev, stop))

    pc = RTCPeerConnection(configuration=RTCConfiguration([]))
    track = GapTrack()
    pc.addTrack(track)

    @pc.on("track")
    def _on_track(t):
        async def _drain():
            try:
                while True:
                    await t.recv()
            except Exception:  # noqa: BLE001
                pass
        asyncio.ensure_future(_drain())

    await pc.setLocalDescription(await pc.createOffer())
    async with aiohttp.ClientSession() as s:
        async with s.post(OFFER, json={"sdp": pc.localDescription.sdp,
                                       "type": pc.localDescription.type}) as r:
            if r.status != 200:
                print(f"[rtc] offer 失败 HTTP {r.status}", file=sys.stderr)
                return 1
            ans = await r.json()
    await pc.setRemoteDescription(RTCSessionDescription(sdp=ans["sdp"], type=ans["type"]))
    print(f"[rtc] 已连接 epoch={now_ms()} 静默序列={gaps}", flush=True)
    await asyncio.sleep(4.0)

    out: dict = {"t_start": now_ms(), "gaps": gaps, "phases": {}}
    for i, gap in enumerate(gaps):
        tag = f"gap{int(gap)}s"
        # 1) 先说话一次（保证链路已工作），再进入静默
        if i == 0:
            t0 = now_ms()
            track.play(pcm, f"{tag}-warmup")
            w = await ev.wait_for(lambda e: "wake" in e["type"].lower(), a.wake_timeout, since=t0)
            print(f"[{tag}-warmup] 唤醒={'YES' if w else 'NO'}", flush=True)
            await asyncio.sleep(6.0)  # 让回答播一会儿/自然结束
        # 2) 静默：完全不发 RTP
        track.pause()
        s0 = now_ms()
        print(f"[{tag}] 静默开始，{gap:g}s 不发任何 RTP", flush=True)
        await asyncio.sleep(gap)
        # 3) 恢复并播放唤醒词+问题（第一次说话）
        t_play = now_ms()
        track.resume()
        track.play(pcm, tag)
        print(f"[{tag}] 静默 {gap:g}s 后开始说话 epoch={t_play}", flush=True)
        wake = await ev.wait_for(lambda e: "wake" in e["type"].lower(), a.wake_timeout, since=t_play)
        vad = await ev.wait_for(lambda e: e["type"].endswith("speech_start"), a.wake_timeout, since=t_play)
        tts = await ev.wait_for(
            lambda e: e["type"] == "tts.speaking" and (e.get("data") or {}).get("phase") == "start",
            a.tts_timeout, since=t_play)
        seen = {}
        for e in ev.all:
            if e["_epoch"] >= t_play:
                seen[e["type"]] = seen.get(e["type"], 0) + 1
        rec = {
            "gap_s": gap,
            "wake_on_first_try": wake is not None,
            "wake_after_ms": (wake["_epoch"] - t_play) if wake else None,
            "vad_after_ms": (vad["_epoch"] - t_play) if vad else None,
            "tts_after_ms": (tts["_epoch"] - t_play) if tts else None,
            "events_seen": seen,
        }
        out["phases"][tag] = rec
        print(f"[{tag}] 结果 {json.dumps(rec, ensure_ascii=False)}", flush=True)
        if tts:
            st = await ev.wait_for(
                lambda e: e["type"] == "tts.speaking" and (e.get("data") or {}).get("phase") == "stop",
                a.tts_timeout, since=tts["_epoch"])
            print(f"[{tag}] 回答结束 {'OK' if st else 'TIMEOUT'}", flush=True)
        await asyncio.sleep(3.0)

    out["t_end"] = now_ms()
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=2))
    ok = sum(1 for v in out["phases"].values() if v["wake_on_first_try"])
    print(f"[SUMMARY] 首句即唤醒 {ok}/{len(out['phases'])} → {a.out}", flush=True)
    stop.set()
    wst.cancel()
    await pc.close()
    return 0 if ok == len(out["phases"]) else 2


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
