"""Hermes Chat Agent Processor（帧契约与 FallbackLLMProcessor 完全一致）。

消费 `LLMContextFrame`，把**本轮最后一条 user 消息**经 `HermesChatAgentClient`
发给 Hermes Chat Agent，随后把流式内容作为 `LLMTextFrame` 推送，并用
`LLMFullResponseStartFrame` / `LLMFullResponseEndFrame` 包住整个回复。

多轮历史 / 人格 / 记忆全部由 Hermes 按 session_id 负责，本处理器**只发当前一轮**。

打断（barge-in）语义：
  · 收到 `InterruptionFrame`：generation_id += 1，cancel 当前请求 task
    （关闭 HTTP 连接 → 触发 Hermes 侧 agent.interrupt()），旧 generation 的
    后续 delta 全部静默丢弃，绝不推给 TTS。
  · 每轮请求绑定当时的 generation_id；push 前校验，不等则丢弃。
  · 打断后仍保证 `LLMFullResponseEndFrame` 不缺失（下游不挂）。

失败（不可达 / 超时 / 401）→ 记 error 日志 + 仍 push EndFrame，绝不吞掉整条管线。
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Optional

from loguru import logger

from pipecat.frames.frames import (
    Frame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor


class HermesChatAgentProcessor(FrameProcessor):
    """把 Hermes Chat Agent 接入 Pipecat 管线（仅 LLM 文本流）。"""

    def __init__(self, client, session_map, *, stream: bool = True,
                 user_text_getter: Optional[Callable[[Frame], Optional[str]]] = None,
                 name: Optional[str] = None):
        super().__init__(name=name)
        self._client = client
        self._session_map = session_map
        self._stream = bool(stream)
        self._user_text_getter = user_text_getter
        self._generation_id = 0
        self._task: Optional[asyncio.Task] = None
        # per_connection 策略下用于区分语音连接；per_user 策略忽略此值。
        self.voice_session_id = "voice"

    # ------------------------------------------------------------------ 工具
    @staticmethod
    def _content_to_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        return str(content or "")

    def _extract_user_text(self, frame: LLMContextFrame) -> Optional[str]:
        if self._user_text_getter is not None:
            try:
                text = self._user_text_getter(frame)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"HERMES_PROC: user_text_getter failed: {type(e).__name__}")
                return None
            return text if text else None
        try:
            messages = frame.context.messages
        except Exception:  # noqa: BLE001
            return None
        if not messages:
            return None
        last = messages[-1]
        if not isinstance(last, dict) or last.get("role") != "user":
            return None
        text = self._content_to_text(last.get("content"))
        return text.strip() or None

    async def _cancel_current(self) -> None:
        task = self._task
        self._task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001
            logger.debug(f"HERMES_PROC: cancelled task raised {type(e).__name__}")

    # ------------------------------------------------------------------ 生成
    async def _generate(self, text: str, gen: int) -> None:
        started = False
        try:
            session_id = self._session_map.get_or_create(self.voice_session_id)
            await self.push_frame(
                LLMFullResponseStartFrame(), FrameDirection.DOWNSTREAM
            )
            started = True
            if self._stream:
                async for delta in self._client.stream_chat(text, session_id):
                    if gen != self._generation_id:
                        return  # 旧 generation 的后续 delta 一律丢弃
                    if delta:
                        await self.push_frame(
                            LLMTextFrame(text=delta), FrameDirection.DOWNSTREAM
                        )
            else:
                reply = await self._client.chat(text, session_id)
                if gen == self._generation_id and reply:
                    await self.push_frame(
                        LLMTextFrame(text=reply), FrameDirection.DOWNSTREAM
                    )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — 失败必须降级，不吞掉管线
            logger.error(
                f"HERMES_PROC: generation failed: {type(e).__name__}: {e}"
            )
        finally:
            if started:
                try:
                    await self.push_frame(
                        LLMFullResponseEndFrame(), FrameDirection.DOWNSTREAM
                    )
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"HERMES_PROC: push EndFrame failed: {type(e).__name__}")

    # ------------------------------------------------------------------ 帧入口
    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, InterruptionFrame):
            self._generation_id += 1
            await self._cancel_current()
            # 透传打断帧（下游 TTS / 输出传输据此清缓冲）
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, LLMContextFrame):
            text = self._extract_user_text(frame)
            if not text:
                logger.debug("HERMES_PROC: 无本轮用户文本，跳过请求")
                return
            await self._cancel_current()
            gen = self._generation_id
            self._task = asyncio.create_task(self._generate(text, gen))
            return
        await self.push_frame(frame, direction)
