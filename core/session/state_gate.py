"""
voice_state_gate.py — 方案3 第二阶段：状态门（决定 ASR 结果是否派发给 LLM）

插入位置：`printer`（ASR 日志）之后、`user_bridge`（-> LLM）之前。

它做的事（全部是**旁路**，不改动上游任何东西）:
  1. 记录「有效用户语音」信号 -> 状态机（TranscriptionFrame / 文字输入）
  2. ACTIVE          : TranscriptionFrame 原样下游（现有行为 100% 保留）
  3. WARM_IDLE       : 先切 ACTIVE，再原样下游（用户无需再说唤醒词）
  4. IDLE            : TranscriptionFrame **不下发**（不触发 LLM/TTS），
                       同时把该句暂存；若随后收到 WAKE，则把暂存句补发下游，
                       避免「小酒馆，帮我看看……」的后半句丢失。
  5. LLMMessagesAppendFrame（浏览器文字输入）= 明确意图 -> 切 ACTIVE 并放行。

不参与音频链路：不消费/不修改/不延迟任何音频帧；barge-in 完全依赖上游 VAD，
本模块不产生任何 InterruptionFrame，也不改变其时机。
"""
from __future__ import annotations

import time
from typing import Optional

from loguru import logger

try:
    from pipecat.frames.frames import (
        Frame,
        LLMMessagesAppendFrame,
        TranscriptionFrame,
    )
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
except Exception:  # pragma: no cover
    Frame = object  # type: ignore
    FrameProcessor = object  # type: ignore
    FrameDirection = None  # type: ignore

    class TranscriptionFrame:  # type: ignore
        pass

    class LLMMessagesAppendFrame:  # type: ignore
        pass


class VoiceStateGate(FrameProcessor):
    def __init__(self, *, sm, pending_ttl: float = 5.0, name: str = "VoiceStateGate", **kwargs):
        super().__init__(name=name, **kwargs)
        self._sm = sm
        self._pending_ttl = float(pending_ttl)
        self._pending_frame: Optional[TranscriptionFrame] = None
        self._pending_at: float = 0.0
        self._suppressed_count = 0
        self._replayed_count = 0

    # ------------------------------------------------------------------ helpers
    def _maybe_replay(self) -> Optional[TranscriptionFrame]:
        """若状态已回到 ACTIVE 且有暂存句 -> 返回待补发的帧。"""
        if self._pending_frame is None:
            return None
        if (time.time() - self._pending_at) > self._pending_ttl:
            self._pending_frame = None
            return None
        if self._sm.state.value != "ACTIVE":
            return None
        f = self._pending_frame
        self._pending_frame = None
        self._replayed_count += 1
        logger.info(
            f"VOICE_STATE: replaying suppressed utterance to LLM "
            f"({len(f.text)} chars, {time.time() - self._pending_at:.2f}s after suppression)"
        )
        return f

    # ------------------------------------------------------------------ pipeline
    async def process_frame(self, frame, direction):  # type: ignore[override]
        await super().process_frame(frame, direction)  # type: ignore[misc]

        # 1) 先看有没有需要补发的暂存句（WAKE 之后的下一个帧即触发，~20ms）
        replay = self._maybe_replay()
        if replay is not None:
            await self.push_frame(replay, FrameDirection.DOWNSTREAM)

        # 2) 有效用户语音 -> 状态机
        if isinstance(frame, TranscriptionFrame):
            text = (getattr(frame, "text", "") or "").strip()
            if text:
                self._sm.note_user_activity("asr")

            if self._sm.allows_llm_dispatch():
                await self.push_frame(frame, direction)
            else:
                if text:
                    self._suppressed_count += 1
                    self._pending_frame = frame
                    self._pending_at = time.time()
                    self._sm.buffer_suppressed(
                        text,
                        getattr(frame, "user_id", ""),
                        getattr(frame, "timestamp", ""),
                    )
                    logger.info(
                        f"VOICE_STATE: speech suppressed in {self._sm.state.value} "
                        f"(no LLM dispatch) text={text[:40]!r} "
                        f"suppressed_total={self._suppressed_count}"
                    )
                # 不下发 —— 这是 IDLE 下「普通语音不触发 AI 回复」的实现点
            return

        # 3) 浏览器文字输入 = 明确意图
        if isinstance(frame, LLMMessagesAppendFrame):
            self._sm.note_explicit_user_input("text_input")
            await self.push_frame(frame, direction)
            return

        # 4) 其余帧一律原样透传
        await self.push_frame(frame, direction)  # type: ignore[attr-defined]

    def stats(self) -> dict:
        return {
            "suppressed": self._suppressed_count,
            "replayed": self._replayed_count,
            "pending": self._pending_frame is not None,
        }
