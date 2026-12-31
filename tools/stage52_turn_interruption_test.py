#!/usr/bin/env python3
"""Stage 5.2 隔离测试：Pipecat 原生 turn-taking → InterruptionFrame。

不连生产、不碰外部服务：在**合成 Pipeline** 里注入 VAD 帧，验证
    VADUserStartedSpeakingFrame
        → VADUserTurnStartStrategy
        → UserTurnProcessor
        → broadcast_interruption()
        → InterruptionFrame（观测点）
并验证：
    ① 一次真实说话只广播 1 个 InterruptionFrame（controller 抑制连续 start）；
    ② turn 关闭后，下一次说话能再次广播（保证第 2、3 次插话仍然有效）；
    ③ 无 VAD 帧时不产生任何打断；
    ④ 处理器不吞帧（普通帧照常下行）；
    ⑤ 不产生 UserSpeakingFrame 以外的副作用帧（列出实际产生的帧类）。

用法：.venv/bin/python tools/stage52_turn_interruption_test.py
"""
from __future__ import annotations

import asyncio
import sys
import time

sys.path.insert(0, "/opt/voice-agent")

from pipecat.frames.frames import (  # noqa: E402
    EndFrame,
    Frame,
    InterruptionFrame,
    TextFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline  # noqa: E402
from pipecat.pipeline.runner import PipelineRunner  # noqa: E402
from pipecat.pipeline.worker import PipelineWorker  # noqa: E402
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor  # noqa: E402
from pipecat.turns.user_start import VADUserTurnStartStrategy  # noqa: E402
from pipecat.turns.user_stop import ExternalUserTurnStopStrategy  # noqa: E402
from pipecat.turns.user_turn_processor import UserTurnProcessor  # noqa: E402
from pipecat.turns.user_turn_strategies import UserTurnStrategies  # noqa: E402

CHECKS: list[dict] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    print(("✅" if ok else "❌"), name, ("— " + detail) if detail else "")


class Source(FrameProcessor):
    """测试用源：把帧推入 pipeline。"""

    async def push(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
        await self.push_frame(frame, direction)

    async def process_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class Sink(FrameProcessor):
    """观测点：记录所有经过的帧。"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.seen: list[str] = []
        self.interruptions: list[float] = []

    async def process_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
        await super().process_frame(frame, direction)
        self.seen.append(type(frame).__name__)
        if isinstance(frame, InterruptionFrame):
            self.interruptions.append(time.monotonic())
        await self.push_frame(frame, direction)


def build_user_turn_processor() -> UserTurnProcessor:
    """与生产完全一致的构造方式（Stage 5.2 事实来源）。"""
    return UserTurnProcessor(
        user_turn_strategies=UserTurnStrategies(
            start=[VADUserTurnStartStrategy()],
            stop=[ExternalUserTurnStopStrategy()],
        ),
    )


async def with_pipeline(fn, **proc_kwargs):
    """跑一次 fn(source, sink, proc)；结束后返回 (sink, extra)。"""
    source = Source(name="TestSource")
    sink = Sink(name="TestSink")
    proc = build_user_turn_processor()
    worker = PipelineWorker(
        Pipeline([source, proc, sink]),
        **proc_kwargs,
    )
    runner = PipelineRunner(handle_sigint=False)
    result = {}

    async def script():
        await asyncio.sleep(0.6)  # 等 pipeline 起来
        result["value"] = await fn(source, sink, proc)
        await asyncio.sleep(0.3)
        await worker.queue_frame(EndFrame())

    task = asyncio.create_task(script())
    try:
        await asyncio.wait_for(runner.run(worker), timeout=40)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        pass
    task.cancel()
    return sink, result.get("value")


async def main() -> None:
    print("=== 场景 1：一次真实说话 → 恰好 1 个 InterruptionFrame；turn 关闭后可再次插话 ===")

    async def script1(source, sink, proc):
        await source.push(VADUserStartedSpeakingFrame(start_secs=0.2))
        await asyncio.sleep(0.4)
        await source.push(VADUserStoppedSpeakingFrame())
        await asyncio.sleep(0.2)
        first = len(sink.interruptions)
        # 转写 → ExternalUserTurnStopStrategy 在 ~0.5s 超时后关闭 turn
        await source.push(TranscriptionFrame(text="你好呀", user_id="u", timestamp="t"))
        await asyncio.sleep(1.6)
        # 第二次说话（新 turn）→ 应再次产生打断
        await source.push(VADUserStartedSpeakingFrame(start_secs=0.2))
        await asyncio.sleep(0.4)
        return first

    sink, first = await with_pipeline(script1)
    check("场景1 第一次说话产生打断", first == 1, f"count={first}")
    check(
        "场景1 第二次说话再次产生打断（turn 已关闭）",
        len(sink.interruptions) == 2,
        f"total={len(sink.interruptions)}",
    )
    check(
        "场景1 同时广播 UserStartedSpeakingFrame（官方行为）",
        sink.seen.count("UserStartedSpeakingFrame") == 2,
        f"count={sink.seen.count('UserStartedSpeakingFrame')}",
    )
    check(
        "场景1 turn 关闭时广播 UserStoppedSpeakingFrame",
        sink.seen.count("UserStoppedSpeakingFrame") >= 1,
        f"count={sink.seen.count('UserStoppedSpeakingFrame')}",
    )

    print("\n=== 场景 2：turn 未关闭时连续 VAD start → 仍然只 1 个打断 ===")

    async def script2(source, sink, proc):
        await source.push(VADUserStartedSpeakingFrame(start_secs=0.2))
        await asyncio.sleep(0.3)
        await source.push(VADUserStoppedSpeakingFrame())
        await asyncio.sleep(0.3)
        await source.push(VADUserStartedSpeakingFrame(start_secs=0.2))  # 抖动/紧接
        await asyncio.sleep(0.3)
        await source.push(VADUserStoppedSpeakingFrame())
        await asyncio.sleep(0.3)
        return None

    sink2, _ = await with_pipeline(script2)
    check("场景2 连续 VAD start 只产生 1 个打断", len(sink2.interruptions) == 1,
          f"count={len(sink2.interruptions)}")

    print("\n=== 场景 3：无 VAD 帧（VAD 关闭）→ 不产生任何打断 ===")

    async def script3(source, sink, proc):
        await source.push(TextFrame("普通文本"))
        await asyncio.sleep(0.4)
        await source.push(TranscriptionFrame(text="只有转写", user_id="u", timestamp="t"))
        await asyncio.sleep(1.2)
        return None

    sink3, _ = await with_pipeline(script3)
    check("场景3 无 VAD 时零打断", len(sink3.interruptions) == 0,
          f"count={len(sink3.interruptions)}")

    print("\n=== 场景 4：处理器不吞帧（普通帧与系统帧照常下行）===")
    check("场景4 TextFrame 到达 sink", "TextFrame" in sink3.seen,
          f"seen={sorted(set(sink3.seen))}")
    check("场景4 TranscriptionFrame 到达 sink", "TranscriptionFrame" in sink3.seen)
    check("场景4 VAD 帧到达 sink（下游可见，供 observer 使用）",
          "VADUserStartedSpeakingFrame" in sink2.seen)

    print("\n=== 场景 5：帧类型副作用清单（是否引入意外帧）===")
    introduced = sorted(
        n for n in set(sink.seen + sink2.seen + sink3.seen)
        if n not in {
            "TextFrame", "TranscriptionFrame", "InterruptionFrame",
            "VADUserStartedSpeakingFrame", "VADUserStoppedSpeakingFrame",
            "UserStartedSpeakingFrame", "UserStoppedSpeakingFrame",
            "StartFrame", "EndFrame",
            # RTVI observer 对 TranscriptionFrame 的既有副作用（Stage 5.1 帧普查中
            # 生产环境已存在 323 次，早于本次改动，与本处理器无关）
            "OutputTransportMessageUrgentFrame",
        }
    )
    check("场景5 无意外帧类型", not introduced, f"introduced={introduced}")

    total = len(CHECKS)
    passed = sum(1 for c in CHECKS if c["ok"])
    print(f"\n=== 结果 {passed}/{total} PASS ===")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
