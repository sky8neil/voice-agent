#!/usr/bin/env python3
"""诊断 WebRTC 音频 m-line 协商。"""
import asyncio, re, sys
import aiohttp
from aiortc import RTCPeerConnection, RTCConfiguration, RTCSessionDescription
sys.path.insert(0, "/opt/voice-agent/tools")
from prod_voice_e2e import WavTrack


def mlines(sdp: str, tag: str) -> None:
    print(f"\n===== {tag} =====")
    for m in re.findall(r"m=audio[^\r\n]*", sdp):
        print("  ", m)
    for ln in sdp.splitlines():
        if ln.startswith("a=sendrecv") or ln.startswith("a=recvonly") \
           or ln.startswith("a=sendonly") or ln.startswith("a=inactive"):
            print("  dir:", ln)
    print("  (audio 段计数:", sdp.count("m=audio"), ")")


async def main():
    pc = RTCPeerConnection(RTCConfiguration([]))
    pc.addTrack(WavTrack("/tmp/rec/audio_1043b9ebcaa7.wav"))
    await pc.setLocalDescription(await pc.createOffer())
    mlines(pc.localDescription.sdp, "LOCAL OFFER")
    async with aiohttp.ClientSession() as s:
        async with s.post("http://127.0.0.1:8000/api/offer", json={
            "sdp": pc.localDescription.sdp, "type": pc.localDescription.type}) as r:
            ans = await r.json()
    mlines(ans["sdp"], "REMOTE ANSWER")
    await pc.setRemoteDescription(RTCSessionDescription(sdp=ans["sdp"], type=ans["type"]))
    await asyncio.sleep(6)
    print("\nconnectionState:", pc.connectionState)
    for t in pc.getTransceivers():
        print("  transceiver:", t.kind, "dir=", t.direction, "current=", t.currentDirection)
    await pc.close()

asyncio.run(main())
