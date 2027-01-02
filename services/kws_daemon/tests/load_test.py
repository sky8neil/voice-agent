#!/usr/bin/env python3
"""
load_test.py — 实时 PCM 流负载测试 (用于 Test 9 资源测量)

模拟 N 个客户端按实时速率(160ms/帧)把 16kHz 单声道 PCM 送进 /ws/audio,
持续 D 秒, 统计送帧数 / 检出数 / 端到端检出延迟。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
import wave

import websockets


def load_pcm(path):
    with wave.open(path, "rb") as f:
        return f.readframes(f.getnframes()), f.getframerate()


async def client(idx, stream_url, ev_url, pcm, sr, duration, stats):
    chunk = int(0.160 * sr) * 2
    end = time.perf_counter() + duration
    frames = 0
    try:
        async with websockets.connect(stream_url, max_size=None) as ws:
            await ws.send(json.dumps({"type": "hello", "sample_rate": sr,
                                      "channels": 1, "sample_format": "pcm_s16le"}))
            await ws.recv()
            pos = 0
            while time.perf_counter() < end:
                if pos >= len(pcm):
                    pos = 0
                ws_chunk = pcm[pos:pos + chunk]
                pos += chunk
                if not ws_chunk:
                    continue
                await ws.send(ws_chunk)
                frames += 1
                await asyncio.sleep(0.160)
    except Exception as e:
        stats["errors"].append(f"client{idx}: {e}")
    stats["frames"] += frames
    stats["clients_done"] += 1


async def listener(ev_url, stop_ev, stats):
    try:
        async with websockets.connect(ev_url) as ev:
            await ev.recv()  # HELLO
            while not stop_ev.is_set():
                try:
                    m = await asyncio.wait_for(ev.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                j = json.loads(m)
                if j.get("event") == "WAKE":
                    stats["detections"].append(j)
    except Exception as e:
        stats["errors"].append(f"listener: {e}")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="ws://127.0.0.1:8071/ws/audio")
    ap.add_argument("--clients", type=int, default=4)
    ap.add_argument("--duration", type=float, default=30.0)
    ap.add_argument("--wav", default="models/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20/test_wavs/zh_3.wav")
    args = ap.parse_args()

    pcm, sr = load_pcm(args.wav)
    ev_url = args.url.replace("/ws/audio", "/ws/events")
    stats = {"frames": 0, "clients_done": 0, "detections": [], "errors": []}
    stop_ev = asyncio.Event()

    lt = asyncio.create_task(listener(ev_url, stop_ev, stats))
    t0 = time.perf_counter()
    await asyncio.gather(*[client(i, args.url, ev_url, pcm, sr, args.duration, stats)
                           for i in range(args.clients)])
    dur = time.perf_counter() - t0
    await asyncio.sleep(1.0)
    stop_ev.set()
    await asyncio.wait_for(lt, timeout=5)

    print(f"clients={args.clients} duration={dur:.1f}s frames_sent={stats['frames']} "
          f"audio_seconds={stats['frames']*0.160:.1f} "
          f"detections={len(stats['detections'])} keywords={[d.get('keyword') for d in stats['detections']][:8]} "
          f"errors={stats['errors'][:3]}")


if __name__ == "__main__":
    asyncio.run(main())
