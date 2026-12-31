"""Core EventBus — 进程内 asyncio pub/sub（Stage 2）。

硬性约束（用户 2026-09-11 明确）:
  * EventBus / Gateway 失败**不得**影响现有语音链路：
        ASR 失败 / TTS 失败 / Pipeline 停止 / session 终止 —— 都不允许发生
  * 事件发射绝不阻塞音频路径（满则丢最旧，与本机 voice-kws 已生产验证的策略一致）
  * emit 必须包在 try/except 里，任何异常只记日志

实现要点:
  * publish() 是**同步**的（只做 put_nowait），因此可从任何上下文调用，永不 await 阻塞
  * 同时提供 async emit()/apublish()，满足 `await events.emit(...)` 的调用习惯；
    它们内部仍然是同一套非阻塞逻辑（await 一个同步实现是安全的）
  * seq 全局单调递增，便于 UI 检测丢事件
  * 无订阅者时零开销（早退）

蓝本：/opt/voice-kws/app/event_bus.py（已生产验证的同类实现）。
"""
from __future__ import annotations

import asyncio
import itertools
from typing import Any, Optional

from loguru import logger

from core.events.protocol import PROTOCOL_VERSION, make_event

QUEUE_MAX = 500           # 每个订阅者的队列上限
DROP_LOG_EVERY = 100      # 每丢 N 条打一次日志（避免刷屏）


class EventBus:
    """极简 pub/sub。订阅者各自一条有界队列；慢订阅者丢最旧，绝不拖慢生产者。"""

    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()
        self._seq = itertools.count(1)
        self._dropped = 0
        self._published = 0
        self._errors = 0

    # ------------------------------------------------------------ 订阅管理
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAX)
        self._subs.add(q)
        logger.info(f"EVENTBUS: subscriber added (subscribers={len(self._subs)})")
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)
        logger.info(f"EVENTBUS: subscriber removed (subscribers={len(self._subs)})")

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)

    @property
    def stats(self) -> dict[str, int]:
        return {
            "subscribers": len(self._subs),
            "published": self._published,
            "dropped": self._dropped,
            "errors": self._errors,
        }

    # ------------------------------------------------------------ 发布 (同步)
    def publish(self, event: dict[str, Any]) -> int:
        """投递一条 envelope。**绝不抛异常、绝不阻塞。** 返回投递到的订阅者数。"""
        try:
            self._published += 1
            delivered = 0
            for q in list(self._subs):
                try:
                    q.put_nowait(event)
                    delivered += 1
                except asyncio.QueueFull:
                    # 慢订阅者：丢其最旧一条再放入新的
                    try:
                        q.get_nowait()
                        q.put_nowait(event)
                        delivered += 1
                        self._dropped += 1
                        if self._dropped % DROP_LOG_EVERY == 1:
                            logger.warning(
                                f"EVENTBUS: slow subscriber, dropped oldest "
                                f"(total dropped={self._dropped})"
                            )
                    except Exception:  # noqa: BLE001
                        pass
                except Exception:  # noqa: BLE001
                    pass
            return delivered
        except Exception as e:  # noqa: BLE001 — 事件系统故障绝不上抛
            self._errors += 1
            logger.warning(f"EVENTBUS: publish failed (ignored): {type(e).__name__}: {e}")
            return 0

    # ------------------------------------------------------------ emit (便捷)
    def emit_now(
        self,
        type_: str,
        *,
        data: Optional[dict[str, Any]] = None,
        session_id: Optional[str] = None,
        client_id: Optional[str] = None,
        request_id: Optional[str] = None,
        timestamp: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """构造 envelope 并投递（同步）。返回 envelope，失败返回 None。"""
        try:
            ev = make_event(
                type_,
                data=data,
                session_id=session_id,
                client_id=client_id,
                request_id=request_id,
                timestamp=timestamp,
                seq=next(self._seq),
            )
            self.publish(ev)
            return ev
        except Exception as e:  # noqa: BLE001
            self._errors += 1
            logger.warning(f"EVENTBUS: emit failed (ignored): {type(e).__name__}: {e}")
            return None

    async def emit(
        self,
        type_: str,
        *,
        data: Optional[dict[str, Any]] = None,
        session_id: Optional[str] = None,
        client_id: Optional[str] = None,
        request_id: Optional[str] = None,
        timestamp: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """async 便捷入口：`await events.emit("tts.ready", data={...})`。"""
        return self.emit_now(
            type_, data=data, session_id=session_id, client_id=client_id,
            request_id=request_id, timestamp=timestamp,
        )


# --------------------------------------------------------------- 进程级单例
_BUS: Optional[EventBus] = None


def get_bus() -> EventBus:
    """进程级单例 EventBus。"""
    global _BUS
    if _BUS is None:
        _BUS = EventBus()
    return _BUS


def safe_emit(type_: str, **kw) -> Optional[dict[str, Any]]:
    """模块级安全发射器 —— 供**既有代码**旁路调用。

    用法（在已验证的生产代码里只加 1 行，且不带任何行为副作用）:
        from core.events.bus import safe_emit
        safe_emit(EventType.STATE_IDLE, data={...})

    特性：即使 EventBus / protocol 整体故障，也**只吞异常**，绝不影响调用方。
    """
    try:
        return get_bus().emit_now(type_, **kw)
    except Exception:  # noqa: BLE001
        return None
