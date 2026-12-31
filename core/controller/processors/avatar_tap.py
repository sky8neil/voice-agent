"""AvatarAudioTap —— 纯转发 FrameProcessor（SPEC §10）。

**只做转发**，不含任何推理/人物逻辑：
    · TTSAudioRawFrame                        → manager.push_audio(同步、非阻塞)
    · InterruptionFrame(/StartInterruptionFrame) → asyncio.create_task(manager.interrupt())
    · BotStoppedSpeakingFrame / TTSStoppedFrame  → asyncio.create_task(manager.idle())
    · 其它帧一律 pass-through（不修改、不放慢）

禁止 await 阻塞式 HTTP；音频转发必须同步非阻塞。
构造失败 / manager 不可用 → build_avatar_tap() 返回 None，pipeline 照常建立。
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional

from loguru import logger

from pipecat.frames.frames import (
    BotStoppedSpeakingFrame,
    Frame,
    InterruptionFrame,
    TTSAudioRawFrame,
    TTSStoppedFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

_INTERRUPT_TYPES: tuple = (InterruptionFrame,)
try:  # 旧版 Pipecat 才有
    from pipecat.frames.frames import StartInterruptionFrame  # type: ignore

    _INTERRUPT_TYPES = (InterruptionFrame, StartInterruptionFrame)
except Exception:  # noqa: BLE001
    pass

_IDLE_TYPES: tuple = (BotStoppedSpeakingFrame, TTSStoppedFrame)


class AvatarAudioTap(FrameProcessor):
    """只做转发，不含任何推理/人物逻辑。"""

    def __init__(self, manager: Any = None, *, name: str = "AvatarAudioTap"):
        super().__init__(name=name)
        self._mgr = manager
        self._log_bad = 0

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        mgr = self._mgr
        if mgr is not None:
            try:
                if isinstance(frame, TTSAudioRawFrame):
                    # ★同步、非阻塞（只入队）
                    mgr.push_audio(frame.audio, frame.sample_rate)
                elif isinstance(frame, _INTERRUPT_TYPES):
                    asyncio.create_task(self._interrupt())
                elif isinstance(frame, _IDLE_TYPES):
                    asyncio.create_task(self._idle())
            except Exception as e:  # noqa: BLE001 —— 旁路失败绝不能影响主链路
                self._log_bad += 1
                if self._log_bad == 1:
                    logger.debug(f"[avatar.tap] 转发失败(忽略): {type(e).__name__}: {e}")
        # 一律 pass-through：不修改、不放慢
        await self.push_frame(frame, direction)

    async def _interrupt(self) -> None:
        try:
            await self._mgr.interrupt()
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[avatar.tap] interrupt 失败(忽略): {type(e).__name__}: {e}")

    async def _idle(self) -> None:
        try:
            await self._mgr.idle()
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[avatar.tap] idle 失败(忽略): {type(e).__name__}: {e}")


def build_avatar_tap(manager: Any = None) -> Optional[AvatarAudioTap]:
    """装配失败返回 None（降级，不影响 pipeline 建立）。"""
    try:
        if manager is None:
            try:
                from avatar.manager import get_avatar_renderer

                manager = get_avatar_renderer()
            except Exception:  # noqa: BLE001
                manager = None
        if manager is None:
            logger.warning("[avatar.tap] manager 不可用，跳过 AvatarAudioTap")
            return None
        return AvatarAudioTap(manager)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[avatar.tap] 装配失败(降级跳过): {type(e).__name__}: {e}")
        return None
