"""统一事件总线 — KWS 唤醒 与 PTT 触发走同一条事件通道 (/ws/events)

事件类型:
  WAKE           source: kws | ptt     关键词唤醒 或 外部触发(PTT/快捷键/按钮)
  SLEEP_REQUEST  source: ptt           仅生成事件, 绝不直接停止现有 Voice Agent
  HELLO          订阅成功握手
  ERROR          音频格式等协议错误 (仅回给对应连接)
预留 (下一阶段): ACTIVE / WARM_IDLE / SLEEP / USER_ACTIVITY
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger("voice-kws.events")

QUEUE_MAX = 200


class EventBus:
    """极简 pub/sub; 每个订阅者一个 asyncio.Queue, 慢订阅者丢旧事件而不阻塞生产者"""

    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()
        self._lock = asyncio.Lock()

    async def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAX)
        async with self._lock:
            self._subs.add(q)
        log.info("event client connected (subscribers=%d)", len(self._subs))
        return q

    async def unsubscribe(self, q: asyncio.Queue) -> None:
        async with self._lock:
            self._subs.discard(q)
        log.info("event client disconnected (subscribers=%d)", len(self._subs))

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)

    async def publish(self, event: dict[str, Any]) -> int:
        delivered = 0
        for q in list(self._subs):
            try:
                q.put_nowait(event)
                delivered += 1
            except asyncio.QueueFull:
                # 慢订阅者: 丢弃其最旧事件, 保证不阻塞
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                    delivered += 1
                except Exception:
                    pass
        log.info("event publish: %s -> %d subscriber(s)", event.get("event"), delivered)
        return delivered
