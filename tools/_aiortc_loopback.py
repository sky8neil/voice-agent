#!/usr/bin/env python3
"""aiortc 回环: pc1(送 WavTrack) -> pc2(收)。验证 track+sender 是否正常。"""
import asyncio, sys
sys.path.insert(0, "/opt/voice-agent/tools")
from aiortc import RTCPeerConnection, RTCConfiguration
from prod_voice_e2e import WavTrack

async def main():
    pc1 = RTCPeerConnection(RTCConfiguration([]))
    pc2 = RTCPeerConnection(RTCConfiguration([]))
    got = {"n": 0, "bytes": 0}

    @pc2.on("track")
    def _t(t):
        async def _drain():
            while True:
                try:
                    f = await t.recv()
                except Exception:
                    return
                got["n"] += 1
                got["bytes"] += len(bytes(f.planes[0]))
        asyncio.ensure_future(_drain())

    track = WavTrack("/tmp/rec/audio_1043b9ebcaa7.wav")
    pc1.addTrack(track)

    await pc1.setLocalDescription(await pc1.createOffer())
    await pc2.setRemoteDescription(pc1.localDescription)
    await pc2.setLocalDescription(await pc2.createAnswer())
    await pc1.setRemoteDescription(pc2.localDescription)

    print("pc1:", pc1.connectionState, "| pc2:", pc2.connectionState)
    await asyncio.sleep(8)
    print(f"发送帧数={track.frames_sent}  接收帧数={got['n']} 字节={got['bytes']}")
    print("VERDICT:", "track+sender 正常 ✅" if track.frames_sent > 300 else "sender 未拉取 ❌")
    await pc1.close(); await pc2.close()

asyncio.run(main())
