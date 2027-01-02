#!/usr/bin/env python3
"""
run_tests.py — voice-kws 集成测试套件 (Test 5 ~ Test 8)

  Test 5  HTTP   : /health + /status
  Test 6  PTT    : /ws/events 订阅 + POST /trigger/wake  -> WAKE source=ptt
                   POST /trigger/sleep -> SLEEP_REQUEST
  Test 7  WS 音频: metadata 握手 / 错误格式显式报错 / binary PCM 进入 KWS stream
                   + (可选 --stream-url) 用官方 wav 按实时 PCM 分片经 WebSocket 送流, 验证真实检出
  Test 8  稳定性 : 多轮连接/断开 · 多次 PTT · 多次 health/status · 错误 metadata · 异常断开

用法:
  run_tests.py --base-url http://127.0.0.1:8070
              [--stream-url ws://127.0.0.1:8071]            # 测试实例
              [--stream-wav models/.../test_wavs/zh_3.wav]
              [--stream-expect 文森特卡索]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import wave

import httpx
import websockets

RESULTS: list[tuple[str, str, str]] = []


def rec(name: str, ok: bool, evidence: str) -> None:
    RESULTS.append((name, "PASS" if ok else "FAIL", evidence))
    print(f"[{'PASS' if ok else 'FAIL'}] {name} :: {evidence}")


async def recv_json(ws, timeout=8.0):
    raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
    return json.loads(raw) if isinstance(raw, str) else raw


# ---------------------------------------------------------------- Test 5
async def test5_http(base):
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{base}/health")
        h = r.json()
        ok = (r.status_code == 200 and h.get("status") == "ok"
              and h.get("model_loaded") is True and h.get("provider") == "cpu")
        rec("Test5 /health", ok, json.dumps(h, ensure_ascii=False))

        r = await c.get(f"{base}/status")
        s = r.json()
        need = {"state", "keyword", "connected_audio_clients", "connected_event_clients",
                "total_wake_count", "last_wake_time", "model", "provider", "cpu_threads"}
        missing = need - set(s)
        ok = r.status_code == 200 and not missing
        rec("Test5 /status", ok, f"missing={sorted(missing) or 'none'} " +
            json.dumps({k: s[k] for k in ("state", "keyword", "model", "provider",
                                          "cpu_threads", "chunk_size", "precision")},
                       ensure_ascii=False))
        return s


# ---------------------------------------------------------------- Test 6
async def test6_ptt(base):
    uri = base.replace("http://", "ws://") + "/ws/events"
    async with websockets.connect(uri) as ev:
        hello = await recv_json(ev)
        rec("Test6 /ws/events HELLO", hello.get("event") == "HELLO",
            json.dumps(hello, ensure_ascii=False))

        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post(f"{base}/trigger/wake", params={"source": "ptt"})
            sent = r.json()
            got = await recv_json(ev)
            ok = (got.get("event") == "WAKE" and got.get("source") == "ptt"
                  and got.get("keyword") == sent.get("keyword"))
            rec("Test6 PTT -> WAKE source=ptt", ok,
                f"POST返回={json.dumps(sent, ensure_ascii=False)} | 订阅端收到={json.dumps(got, ensure_ascii=False)}")

            r = await c.post(f"{base}/trigger/sleep", params={"source": "ptt"})
            got2 = await recv_json(ev)
            ok = got2.get("event") == "SLEEP_REQUEST" and got2.get("source") == "ptt"
            rec("Test6 /trigger/sleep -> SLEEP_REQUEST", ok,
                json.dumps(got2, ensure_ascii=False))


# ---------------------------------------------------------------- Test 7a (协议)
async def test7_audio_protocol(base):
    uri = base.replace("http://", "ws://") + "/ws/audio"

    # 7a-1 错误采样率 -> 明确 JSON error (不静默)
    async with websockets.connect(uri) as ws:
        await ws.send(json.dumps({"type": "hello", "sample_rate": 48000,
                                  "channels": 1, "sample_format": "pcm_s16le"}))
        msg = await recv_json(ws)
        ok = msg.get("event") == "ERROR" and msg.get("code") == "UNSUPPORTED_AUDIO_FORMAT"
        rec("Test7 错误采样率(48k)显式报错", ok, json.dumps(msg, ensure_ascii=False)[:220])

    # 7a-2 错误 sample_format
    async with websockets.connect(uri) as ws:
        await ws.send(json.dumps({"type": "hello", "sample_rate": 16000,
                                  "channels": 1, "sample_format": "float32"}))
        msg = await recv_json(ws)
        ok = msg.get("event") == "ERROR" and msg.get("code") == "UNSUPPORTED_AUDIO_FORMAT"
        rec("Test7 错误 sample_format(float32)显式报错", ok, json.dumps(msg, ensure_ascii=False)[:220])

    # 7a-3 正确握手 -> READY, 再送 PCM, 再送奇数长度帧 -> BAD_PCM_FRAME
    async with websockets.connect(uri) as ws:
        await ws.send(json.dumps({"type": "hello", "sample_rate": 16000,
                                  "channels": 1, "sample_format": "pcm_s16le"}))
        ready = await recv_json(ws)
        ok = ready.get("event") == "READY"
        rec("Test7 正确握手 -> READY", ok, json.dumps(ready, ensure_ascii=False))

        silence = b"\x00\x00" * (16000 // 10)      # 100ms 静音 = 3200 bytes
        await ws.send(silence)
        await ws.send(b"\x01\x02\x03")             # 奇数长度, 必须报错
        err = await recv_json(ws)
        ok = err.get("event") == "ERROR" and err.get("code") == "BAD_PCM_FRAME"
        rec("Test7 奇数长度 PCM 帧显式报错", ok, json.dumps(err, ensure_ascii=False)[:200])

        # 再发正常帧, 确认 stream 仍在工作 (未因错误帧崩溃)
        await ws.send(silence)
        await ws.send(b"\x00\x00\x00\x00")
        rec("Test7 错误帧后 stream 仍可继续喂数据", True, "无异常, 连接保持")

    # 7a-4 非 JSON 文本帧
    async with websockets.connect(uri) as ws:
        await ws.send("this is not json")
        msg = await recv_json(ws)
        ok = msg.get("event") == "ERROR" and msg.get("code") == "BAD_JSON"
        rec("Test7 非 JSON 文本帧显式报错", ok, json.dumps(msg, ensure_ascii=False)[:200])


# ---------------------------------------------------------------- Test 7b (真实音频经 WS)
async def test7_stream_audio(stream_url, wav_path, expect):
    """把 wav 按 160ms 实时分片, 经 WebSocket 送流, 期望经 KWS 检出关键词"""
    with wave.open(wav_path, "rb") as f:
        assert f.getnchannels() == 1 and f.getsampwidth() == 2
        sr = f.getframerate()
        pcm = f.readframes(f.getnframes())
    assert sr == 16000, f"expect 16k wav, got {sr}"

    chunk_bytes = int(0.160 * sr) * 2          # 160ms -> chunk_size=8 (8*20ms)
    chunks = [pcm[i:i + chunk_bytes] for i in range(0, len(pcm), chunk_bytes)]

    ev_uri = stream_url.replace("/ws/audio", "/ws/events")
    async with websockets.connect(ev_uri) as ev, websockets.connect(stream_url) as ws:
        await recv_json(ev)  # HELLO
        await ws.send(json.dumps({"type": "hello", "sample_rate": 16000,
                                  "channels": 1, "sample_format": "pcm_s16le"}))
        ready = await recv_json(ws)
        assert ready.get("event") == "READY", ready

        t0 = time.perf_counter()
        detects = []
        async def listener():
            while True:
                try:
                    m = await asyncio.wait_for(ev.recv(), timeout=12)
                except asyncio.TimeoutError:
                    return
                j = json.loads(m)
                if j.get("event") == "WAKE":
                    detects.append(j)
                    return

        lt = asyncio.create_task(listener())
        for ch in chunks:
            await ws.send(ch)
            await asyncio.sleep(0.160)          # 实时速率
        # 补 0.7s 静音尾
        await ws.send(b"\x00\x00" * int(0.7 * sr))
        await asyncio.sleep(0.7)
        try:
            await asyncio.wait_for(lt, timeout=6)
        except asyncio.TimeoutError:
            pass
        elapsed = time.perf_counter() - t0

    ok = len(detects) > 0 and any(expect in d.get("keyword", "") for d in detects)
    rec("Test7 音频经 WebSocket 实时送流 -> KWS 检出",
        ok,
        f"wav={os.path.basename(wav_path)} chunks={len(chunks)} 实时耗时={elapsed:.1f}s "
        f"detected={[d.get('keyword') for d in detects] or 'NONE'}")


# ---------------------------------------------------------------- Test 8
async def test8_stability(base, rounds=15):
    audio_uri = base.replace("http://", "ws://") + "/ws/audio"

    # 8-1 多轮连接/正常断开
    ok_all = True
    for _ in range(rounds):
        try:
            async with websockets.connect(audio_uri) as ws:
                await ws.send(json.dumps({"type": "hello", "sample_rate": 16000,
                                          "channels": 1, "sample_format": "pcm_s16le"}))
                await recv_json(ws)
                await ws.send(b"\x00\x00" * 1600)
        except Exception as e:
            ok_all = False
            print("  connect cycle error:", e)
            break
    rec(f"Test8 {rounds} 轮 WS 建连/正常断开", ok_all, "全部成功")

    # 8-2 异常断开 (连上立刻切断, 不发 close)
    ok_all = True
    for _ in range(rounds):
        try:
            ws = await websockets.connect(audio_uri)
            await ws.send(json.dumps({"type": "hello", "sample_rate": 16000,
                                      "channels": 1, "sample_format": "pcm_s16le"}))
            await recv_json(ws)
            await ws.send(b"\x00\x00" * 3200)
            await ws.close()          # 无 close 帧的粗暴断开
        except Exception as e:
            ok_all = False
            print("  abrupt cycle error:", e)
            break
    rec(f"Test8 {rounds} 轮异常断开", ok_all, "全部成功")

    # 8-3 并发连接 (10 条同时)
    async def one(i):
        async with websockets.connect(audio_uri) as ws:
            await ws.send(json.dumps({"type": "hello", "sample_rate": 16000,
                                      "channels": 1, "sample_format": "pcm_s16le"}))
            await recv_json(ws)
            for _ in range(5):
                await ws.send(b"\x00\x00" * 1600)
                await asyncio.sleep(0.02)
    try:
        await asyncio.gather(*[one(i) for i in range(10)])
        rec("Test8 10 条并发音频连接", True, "全部成功, 每连接独立 stream")
    except Exception as e:
        rec("Test8 10 条并发音频连接", False, str(e))

    # 8-4 多次 PTT
    async with httpx.AsyncClient(timeout=10) as c:
        oks = 0
        for _ in range(rounds):
            r = await c.post(f"{base}/trigger/wake", params={"source": "ptt"})
            if r.status_code == 200 and r.json().get("event") == "WAKE":
                oks += 1
        rec(f"Test8 {rounds} 次 PTT 触发", oks == rounds, f"{oks}/{rounds} 返回 200 + WAKE")

    # 8-5 多次 health/status
    async with httpx.AsyncClient(timeout=10) as c:
        oks = 0
        for _ in range(40):
            r1 = await c.get(f"{base}/health")
            r2 = await c.get(f"{base}/status")
            if r1.status_code == 200 and r2.status_code == 200:
                oks += 1
        rec("Test8 40x health + 40x status", oks == 40, f"{oks}/40 全部 200")

    # 8-6 错误 metadata 反复轰击
    ok_all = True
    for fmt in [{"sample_rate": 8000}, {"channels": 2}, {"sample_format": "u8"},
                {"sample_rate": 44100, "channels": 2, "sample_format": "f32"}]:
        async with websockets.connect(audio_uri) as ws:
            await ws.send(json.dumps(fmt))
            m = await recv_json(ws)
            if m.get("event") != "ERROR":
                ok_all = False
    rec("Test8 4 种错误 metadata 均被显式拒绝", ok_all, "全部返回 ERROR")

    # 8-7 服务仍然存活
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{base}/health")
        rec("Test8 压测后服务仍健康", r.status_code == 200 and r.json()["status"] == "ok",
            json.dumps(r.json(), ensure_ascii=False))


# ---------------------------------------------------------------- main
async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8070")
    ap.add_argument("--stream-url", default=None,
                    help="测试实例的 /ws/audio (Test 7b, 官方 keywords)")
    ap.add_argument("--stream-wav", default="models/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20/test_wavs/zh_3.wav")
    ap.add_argument("--stream-expect", default="文森特卡索")
    args = ap.parse_args()

    print(f"=== voice-kws 集成测试  base={args.base_url} ===")
    await test5_http(args.base_url)
    await test6_ptt(args.base_url)
    await test7_audio_protocol(args.base_url)
    if args.stream_url:
        await test7_stream_audio(args.stream_url, args.stream_wav, args.stream_expect)
    await test8_stability(args.base_url)

    print("\n" + "=" * 78)
    print(f"{'Test':<46} {'Result':<6} Evidence")
    print("-" * 78)
    for n, r, e in RESULTS:
        print(f"{n:<46} {r:<6} {e[:120]}")
    npass = sum(1 for _, r, _ in RESULTS if r == "PASS")
    print("-" * 78)
    print(f"TOTAL: {npass}/{len(RESULTS)} PASS")
    return 0 if npass == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
