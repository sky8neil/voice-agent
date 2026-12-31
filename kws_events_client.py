"""
kws_events_client.py — 订阅 voice-kws /ws/events，把 WAKE / SLEEP_REQUEST 交给状态机

要求:
  * 独立长连接 + 自动重连（退避 1→2→5→10s）
  * 连接失败绝不影响 Voice Agent
  * 只在状态变化时打日志，不打印异常堆栈
  * KWS 与 PTT 最终走**同一个** handle_wake_event 入口
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Awaitable, Callable, Optional

from loguru import logger

import kws_metrics as M

RECONNECT_BACKOFF = [1.0, 2.0, 5.0, 10.0]


class KwsEventsClient:
    def __init__(
        self,
        *,
        url: str = "ws://127.0.0.1:8070/ws/events",
        on_wake: Callable[[str, str], None],
        on_sleep_request: Callable[[str], None],
    ) -> None:
        self._url = url
        self._on_wake = on_wake
        self._on_sleep_request = on_sleep_request
        self._closing = False

    async def run(self) -> None:
        import websockets

        attempt = 0
        while not self._closing:
            try:
                async with websockets.connect(
                    self._url, ping_interval=20, ping_timeout=20
                ) as ws:
                    attempt = 0
                    M.set_("events_connected", True)
                    M.set_("events_last_error", None)
                    logger.info("KWS: events websocket connected")

                    async for raw in ws:
                        try:
                            ev = json.loads(raw)
                        except Exception:  # noqa: BLE001
                            continue
                        M.bump("events_received")
                        self._dispatch(ev)

                        if self._closing:
                            break
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                M.set_("events_last_error", f"{type(e).__name__}: {e}"[:200])
                logger.warning(f"KWS: events websocket error: {type(e).__name__}: {e}")
            finally:
                M.set_("events_connected", False)

            if self._closing:
                break
            delay = RECONNECT_BACKOFF[min(attempt, len(RECONNECT_BACKOFF) - 1)]
            attempt += 1
            M.bump("events_reconnect_count")
            logger.info(f"KWS: events disconnected, reconnect in {delay:g}s "
                        f"(reconnects={M.get('events_reconnect_count')})")
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise

        logger.info("KWS: events client stopped")

    # ------------------------------------------------------------------ dispatch
    def _dispatch(self, ev: dict) -> None:
        etype = ev.get("event")
        if etype == "WAKE":
            source = ev.get("source", "unknown")
            keyword = ev.get("keyword", "")
            # Stage 2: 旁路广播 wake.detected（失败绝不影响唤醒处理）
            try:
                from core.controller.bootstrap import emit_kws_native

                emit_kws_native(ev)
            except Exception:  # noqa: BLE001
                pass
            # KWS 与 PTT 共用同一个入口
            try:
                self._on_wake(source, keyword)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"KWS: WAKE handler error: {e}")
        elif etype == "SLEEP_REQUEST":
            try:
                self._on_sleep_request(ev.get("source", "ptt"))
            except Exception as e:  # noqa: BLE001
                logger.warning(f"KWS: SLEEP_REQUEST handler error: {e}")
        elif etype == "HELLO":
            logger.info(f"KWS: events hello (service={ev.get('service')} "
                        f"version={ev.get('version')} keyword={ev.get('keyword')})")
        elif etype == "ERROR":
            logger.debug(f"KWS: events server error: {ev}")

    async def stop(self) -> None:
        self._closing = True
