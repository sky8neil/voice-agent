#!/usr/bin/env python3
"""Stage 2 网关冒烟台 —— 在**不碰生产**的前提下端到端验证:

    真 Pipecat 帧 → 真 VoiceEventObserver → 真 EventBus → 真 Gateway WS → 真 test_client

用法（一个终端跑服务、另一个跑客户端）:
    .venv/bin/python tools/stage2_gateway_smoke.py --port 8099
    python3 clients/test_client/test_client.py --url ws://127.0.0.1:8099/gateway/ws --duration 25

它会按脚本注入一轮完整对话的**真实 Pipecat 帧**（含 InterruptionFrame），
用来证明事件链路与 test_client 工作正常（生产端由重启后的 observer 提供同样序列）。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from contextlib import asynccontextmanager

sys.path.insert(0, "/opt/voice-agent")

from fastapi import FastAPI  # noqa: E402

from core.events.observer import get_observer  # noqa: E402
from gateway.websocket.server import build_gateway_router  # noqa: E402


async def _script() -> None:
    """注入一轮完整对话的真实帧（含打断）。"""
    from pipecat.frames.frames import (
        BotStartedSpeakingFrame, BotStoppedSpeakingFrame, InterruptionFrame,
        InterimTranscriptionFrame, LLMFullResponseEndFrame, LLMFullResponseStartFrame,
        TextFrame, TranscriptionFrame, UserStartedSpeakingFrame, UserStoppedSpeakingFrame,
    )
    from pipecat.observers.base_observer import FramePushed

    obs = get_observer()
    # 等真实客户端连上（最多 30s），否则注入的帧没人接收
    from core.events.bus import get_bus
    for _ in range(300):
        if get_bus().stats.get("subscribers", 0) > 0:
            break
        await asyncio.sleep(0.1)
    else:
        print("[smoke] 30s 内无客户端连接，取消注入")
        return
    await asyncio.sleep(0.4)  # 等订阅稳定

    def push(f):
        return obs.on_push_frame(FramePushed(
            source=None, destination=None, frame=f, direction=None, timestamp=0))

    print("[smoke] 开始注入对话帧 …")
    seq = [
        (UserStartedSpeakingFrame(), 0.4),
        (InterimTranscriptionFrame(text="你好我", user_id="u", timestamp=""), 0.4),
        (InterimTranscriptionFrame(text="你好我想问", user_id="u", timestamp=""), 0.4),
        (TranscriptionFrame(text="你好我想问个问题", user_id="u", timestamp=""), 0.4),
        (UserStoppedSpeakingFrame(), 0.3),
        (LLMFullResponseStartFrame(), 0.3),
        (TextFrame(text="当然可以"), 0.25),
        (TextFrame(text="，请讲。"), 0.25),
        (LLMFullResponseEndFrame(), 0.3),
        (BotStartedSpeakingFrame(), 3.0),
        (InterruptionFrame(), 0.2),
        (BotStoppedSpeakingFrame(), 0.3),
    ]
    for f, d in seq:
        await push(f)
        await asyncio.sleep(d)

    # 再放一轮"被打断后重说"
    for f, d in [
        (UserStartedSpeakingFrame(), 0.3),
        (TranscriptionFrame(text="算了没事", user_id="u", timestamp=""), 0.3),
        (UserStoppedSpeakingFrame(), 0.3),
        (BotStartedSpeakingFrame(), 1.5),
        (BotStoppedSpeakingFrame(), 0.3),
    ]:
        await push(f)
        await asyncio.sleep(d)
    print("[smoke] 注入完成")


@asynccontextmanager
async def _lifespan(app: FastAPI):
    from core.events.bus import safe_emit
    from core.events.protocol import EventType

    safe_emit(EventType.SYSTEM_READY, data={"component": "smoke", "port": 8099})
    task = asyncio.create_task(_script())
    yield
    task.cancel()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8099)
    a = p.parse_args()

    import uvicorn

    app = FastAPI(lifespan=_lifespan)
    app.include_router(build_gateway_router())
    print(f"[smoke] 监听 http://127.0.0.1:{a.port}/gateway/ws")
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
