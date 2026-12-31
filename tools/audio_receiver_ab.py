#!/usr/bin/env python3
"""A/B 证据：Pipecat idle watcher 是否会把 aiortc audio receiver 关掉（关掉即丢 RTP 包）。

A) 不装守卫（库原行为）  → 期望 receiver._enabled 变 False
B) 装守卫（Stage 5.4）    → 期望 receiver._enabled 恒为 True
"""
import asyncio
import sys

from pipecat.transports.smallwebrtc.connection import SmallWebRTCTrack


class FakeTrack:
    kind = "audio"
    readyState = "live"

    def __init__(self):
        self._queue = asyncio.Queue()

    async def recv(self):
        return await self._queue.get()


class FakeReceiver:
    def __init__(self):
        self._enabled = True
        self.track = FakeTrack()


async def probe(guard: bool) -> str:
    if guard:
        sys.path.insert(0, "/opt/voice-agent")
        from core.audio_receiver import install_audio_receiver_guard
        install_audio_receiver_guard()
    rcv = FakeReceiver()
    tr = SmallWebRTCTrack(rcv)
    task = asyncio.create_task(tr.recv())      # 模拟 transport 的 wait_for(recv(), 2.0)
    await asyncio.sleep(3.2)                   # 静默 3.2s（> 库 2.0s idle 阈值）
    state = "enabled" if rcv._enabled else "DISABLED"
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):  # noqa: BLE001
        pass
    return state


async def main() -> int:
    a = await probe(guard=False)
    b = await probe(guard=True)
    print(f"[A/B] 无守卫: receiver={a}")
    print(f"[A/B] 有守卫: receiver={b}")
    ok = (a == "DISABLED" and b == "enabled")
    print(f"[A/B] 结论: {'PASS —— 守卫确实阻止了 idle-disable' if ok else 'UNEXPECTED'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
