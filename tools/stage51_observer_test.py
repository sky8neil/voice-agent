#!/usr/bin/env python3
"""Stage 5.1 自检：帧 → 事件映射与**去重**（纯模块级，不连 Gateway、不碰生产进程）。

为什么需要这个自检：
    线上 VAD 帧由 `VADProcessor.broadcast_frame()` 发出 —— 它会生成**上下行两个帧实例**
    （互为 `broadcast_sibling_id`）。若 observer 只按帧 id 去重，一次真实说话会发出
    **两个** user.speech_start。本自检用**真实的 broadcast_frame** 复现这一点。

覆盖：
    S1 VAD 说话开始（广播对）        → 恰好 1 次 user.speech_start
    S2 同一次说话再收到旧帧（兼容）  → 仍然只有 1 次（跨帧族窗口去重）
    S3 VAD 说话结束（广播对）+ 旧帧  → 恰好 1 次 user.speech_end
    S4 只有旧帧（其它 Pipecat 版本） → 仍能发出（向后兼容未被破坏）
    S5 InterruptionFrame（广播对）   → 恰好 1 次 assistant.interrupted
    S6 两次真实打断间隔 > 窗口       → 2 次（不过度合并）
    S7 同一帧实例重复 push           → 去重
    S8 完整一轮插话序列              → 事件序列/次数逐项匹配
    S9 计数器自洽（emitted == 事件总数）
"""
from __future__ import annotations

import asyncio
import sys
import time

sys.path.insert(0, "/opt/voice-agent")

from core.events.bus import get_bus  # noqa: E402
from core.events.observer import (  # noqa: E402
    INTERRUPT_COALESCE_MS,
    SPEECH_COMPAT_WINDOW_MS,
    get_observer,
)

from pipecat.frames.frames import (  # noqa: E402
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    InterruptionFrame,
    InterimTranscriptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    TextFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.observers.base_observer import FramePushed  # noqa: E402
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor  # noqa: E402

CHECKS: list[dict] = []


def check(cid: str, ok: bool, detail: str = "") -> None:
    CHECKS.append({"id": cid, "pass": bool(ok), "detail": detail})
    print(("  ✅" if ok else "  ❌") + f" {cid}" + (f" — {detail}" if detail else ""))


class Pusher(FrameProcessor):
    """把本处理器的所有 push 直接喂给 observer —— 与 pipeline 内真实通知路径一致。"""

    def __init__(self, obs) -> None:
        super().__init__(name="TestPusher")
        self._obs = obs

    async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):  # type: ignore[override]
        await self._obs.on_push_frame(
            FramePushed(
                source=self,
                destination=None,
                frame=frame,
                direction=direction,
                timestamp=time.time(),
            )
        )


def drain(q) -> list[dict]:
    out: list[dict] = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def types_only(events: list[dict]) -> list[str]:
    return [e.get("type") for e in events]


async def main() -> int:
    obs = get_observer()
    obs.reset_dedup()
    bus = get_bus()
    q = bus.subscribe()
    push = Pusher(obs)

    print("=== Stage 5.1 帧→事件映射/去重自检 ===")
    print(f"窗口：兼容去重 {SPEECH_COMPAT_WINDOW_MS}ms / 打断合并 {INTERRUPT_COALESCE_MS}ms\n")

    # ---------------------------------------------------------------- S1
    base = obs.emitted
    await push.broadcast_frame(VADUserStartedSpeakingFrame, start_secs=0.2)
    ev = drain(q)
    check(
        "S1 一次真实 VAD 说话开始（广播对）→ 恰好 1 个 user.speech_start",
        types_only(ev) == ["user.speech_start"],
        f"got={types_only(ev)} collapsed_broadcast={obs.collapsed_broadcast}",
    )
    check(
        "S1b 事件带真实来源标注",
        bool(ev) and ev[0]["data"].get("frame") == "VADUserStartedSpeakingFrame"
        and ev[0]["data"].get("source") == "vad",
        f"data={ev[0]['data'] if ev else None}",
    )

    # ---------------------------------------------------------------- S2
    await push.push_frame(UserStartedSpeakingFrame())  # 同一次说话，另一帧族，窗口内
    ev = drain(q)
    check(
        "S2 同一次说话再收到旧 UserStartedSpeakingFrame → 不重复（跨族窗口去重）",
        types_only(ev) == [],
        f"got={types_only(ev)} collapsed_compat={obs.collapsed_compat}",
    )

    # ---------------------------------------------------------------- S3
    await push.broadcast_frame(VADUserStoppedSpeakingFrame, stop_secs=0.5)
    await push.push_frame(UserStoppedSpeakingFrame())
    ev = drain(q)
    check(
        "S3 VAD 说话结束（广播对）+ 旧帧 → 恰好 1 个 user.speech_end",
        types_only(ev) == ["user.speech_end"],
        f"got={types_only(ev)}",
    )

    # ---------------------------------------------------------------- S4
    # 模拟「另一套 Pipecat 版本：只有旧帧、没有 VAD 帧」→ 重置状态以代表全新会话
    obs.reset_dedup()
    await asyncio.sleep(SPEECH_COMPAT_WINDOW_MS / 1000.0 + 0.05)  # 跨过兼容窗口
    await push.push_frame(UserStartedSpeakingFrame())
    await push.push_frame(UserStoppedSpeakingFrame())
    ev = drain(q)
    check(
        "S4 仅旧帧（无 VAD 帧的其它 Pipecat 版本）→ 仍能发出（兼容未破坏）",
        types_only(ev) == ["user.speech_start", "user.speech_end"],
        f"got={types_only(ev)}",
    )

    # ---------------------------------------------------------------- S5
    await push.broadcast_frame(InterruptionFrame)
    ev = drain(q)
    check(
        "S5 一次 InterruptionFrame（广播对）→ 恰好 1 个 assistant.interrupted",
        types_only(ev) == ["assistant.interrupted"],
        f"got={types_only(ev)}",
    )

    # ---------------------------------------------------------------- S6
    await asyncio.sleep(INTERRUPT_COALESCE_MS / 1000.0 + 0.15)
    await push.broadcast_frame(InterruptionFrame)
    ev = drain(q)
    check(
        "S6 两次真实打断（间隔 > 合并窗口）→ 2 次，未被过度合并",
        types_only(ev) == ["assistant.interrupted"],
        f"got={types_only(ev)}（第二次）; interruptions={obs.interruptions}",
    )

    # ---------------------------------------------------------------- S7
    obs.reset_dedup()  # 清空去重/窗口状态，只验证「同实例重复 push」
    f = VADUserStartedSpeakingFrame(start_secs=0.2)
    await push.push_frame(f)
    await push.push_frame(f)
    await push.push_frame(f)
    ev = drain(q)
    check(
        "S7 同一帧实例被 push 3 次 → 只 1 个事件",
        types_only(ev) == ["user.speech_start"],
        f"got={types_only(ev)} deduped={obs.deduped}",
    )

    # ---------------------------------------------------------------- S8
    before = obs.emitted
    await push.broadcast_frame(VADUserStartedSpeakingFrame, start_secs=0.2)   # 唤醒词说话
    await push.push_frame(InterimTranscriptionFrame(text="哈喽", user_id="u", timestamp=""))
    await push.push_frame(TranscriptionFrame(text="哈喽哈喽", user_id="u", timestamp=""))
    await push.broadcast_frame(VADUserStoppedSpeakingFrame, stop_secs=0.5)
    await push.push_frame(LLMFullResponseStartFrame())
    await push.push_frame(TextFrame(text="你好"))
    await push.push_frame(LLMFullResponseEndFrame())
    await push.broadcast_frame(BotStartedSpeakingFrame)                     # TTS 开始播报
    await push.broadcast_frame(VADUserStartedSpeakingFrame, start_secs=0.2)  # ← 真人插话
    await push.broadcast_frame(InterruptionFrame)                            # ← Pipecat 原生打断
    await push.broadcast_frame(BotStoppedSpeakingFrame)                     # TTS 被打断而停
    await push.broadcast_frame(VADUserStoppedSpeakingFrame, stop_secs=0.5)
    await push.push_frame(TranscriptionFrame(text="停一下", user_id="u", timestamp=""))
    await push.push_frame(LLMFullResponseStartFrame())
    await push.push_frame(TextFrame(text="好"))
    await push.push_frame(LLMFullResponseEndFrame())
    got = types_only(drain(q))
    want = [
        "user.speech_start", "user.transcript.partial", "user.transcript.final",
        "user.speech_end", "assistant.thinking", "assistant.text.delta",
        "assistant.text.done", "tts.speaking",
        "user.speech_start", "assistant.interrupted", "tts.speaking",
        "user.speech_end", "user.transcript.final", "assistant.thinking",
        "assistant.text.delta", "assistant.text.done",
    ]
    check("S8 完整一轮（含真人插话）事件序列逐项匹配", got == want, f"\n      got ={got}\n      want={want}")
    check(
        "S8b 插话序列里 speech_start / interrupted 各只 1 次",
        got.count("user.speech_start") == 2 and got.count("assistant.interrupted") == 1,
        f"speech_start={got.count('user.speech_start')} (含唤醒那 1 次) interrupted={got.count('assistant.interrupted')}",
    )
    check("S8c 该轮事件数 == 预期 16", obs.emitted - before == 16, f"emitted_delta={obs.emitted - before}")

    # ---------------------------------------------------------------- S8d
    # Stage 5.2：UserTurnProcessor 会广播 UserStarted/StoppedSpeakingFrame 作为
    # turn 事件 —— 那是「回声」，在 VAD 已提供真源时不得产生额外事件。
    # 尤其「迟到的 turn 结束回声」（转写后 ~0.5s 才到，已越过兼容窗口）。
    await asyncio.sleep(SPEECH_COMPAT_WINDOW_MS / 1000.0 + 0.05)
    await push.broadcast_frame(VADUserStartedSpeakingFrame, start_secs=0.2)  # 真源
    await push.broadcast_frame(UserStartedSpeakingFrame)                    # turn 回声
    await push.broadcast_frame(VADUserStoppedSpeakingFrame, stop_secs=0.5)  # 真源
    await asyncio.sleep(SPEECH_COMPAT_WINDOW_MS / 1000.0 + 0.05)           # 越过窗口
    await push.broadcast_frame(UserStoppedSpeakingFrame)                    # 迟到回声
    ev = types_only(drain(q))
    check(
        "S8d VAD 真源 + turn 回声帧（含迟到回声）→ 仍只 2 个事件",
        ev == ["user.speech_start", "user.speech_end"] and obs.suppressed_legacy >= 2,
        f"got={ev} suppressed_legacy={obs.suppressed_legacy}",
    )

    # ---------------------------------------------------------------- S9
    check(
        "S9 observer 无内部错误",
        obs.errors == 0,
        f"errors={obs.errors} stats={obs.stats()}",
    )

    bus.unsubscribe(q)
    ok = sum(1 for c in CHECKS if c["pass"])
    print(f"\n=== 结果 {ok}/{len(CHECKS)} PASS ===")
    for c in CHECKS:
        if not c["pass"]:
            print(f"  FAIL {c['id']} — {c['detail']}")
    return 0 if ok == len(CHECKS) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
