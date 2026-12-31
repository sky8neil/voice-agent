"""
kws_audio_tap.py — 方案3 第二阶段：只读音频 tap（麦克风 PCM 复制一份给 voice-kws）

架构（**复制，非串联**）:
                 ┌──→ KwsAudioTap ──WS──→ voice-kws /ws/audio
    麦克风/transport ┤
                 └──→ 原 Pipecat 链路 (VAD → ASR → LLM → TTS) 完全不变

铁律:
  1. 原始音频回调里只做 `queue.put_nowait()` —— 绝不 await / connect / retry / sleep / 阻塞 IO
  2. 队列满 -> 丢弃 KWS 的帧（宁可 KWS 漏一帧，也不能卡住 Voice Agent）
  3. 后台独立 task 负责 WS 连接、发送、重连（退避 1→2→5→10s）
  4. 任何异常都不允许冒泡进 Pipecat 管线
  5. 不消费 / 不修改 / 不延迟原 frame；始终 `push_frame` 原样下游
  6. 不打印每帧日志
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Optional

from loguru import logger

import kws_metrics as M

try:
    from pipecat.frames.frames import Frame, InputAudioRawFrame
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
except Exception:  # pragma: no cover — 允许在没有 pipecat 的环境下被 import (测试用)
    Frame = object  # type: ignore
    FrameProcessor = object  # type: ignore
    FrameDirection = None  # type: ignore

    class InputAudioRawFrame:  # type: ignore
        pass


# Stage 5.4: 首段重连要快 —— 断线时 KWS 收不到音频，队列只缓冲 queue_max 帧，
# 恢复越慢越可能把唤醒词开头挤掉（0.2s 首重试，仍非忙等）
RECONNECT_BACKOFF = [0.2, 0.5, 1.0, 2.0, 5.0, 10.0]


class KwsAudioTap(FrameProcessor):
    """把 InputAudioRawFrame 的 PCM 复制一份异步送往 voice-kws。"""

    def __init__(
        self,
        *,
        url: str = "ws://127.0.0.1:8070/ws/audio",
        enabled: bool = True,
        queue_max: int = 64,
        sample_rate: int = 16000,
        channels: int = 1,
        sample_format: str = "pcm_s16le",
        name: str = "KwsAudioTap",
        **kwargs,
    ) -> None:
        super().__init__(name=name, **kwargs)
        self._url = url
        self._enabled = bool(enabled) and bool(url)
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=max(1, int(queue_max)))
        self._sample_rate = int(sample_rate)
        self._channels = int(channels)
        self._sample_format = str(sample_format)

        self._sender_task: Optional[asyncio.Task] = None
        self._ws = None
        self._started = False
        self._closing = False

        M.set_("audio_queue_max", self._queue.maxsize)
        M.set_("audio_connected", False)
        if self._enabled:
            logger.info(
                f"KWS: audio tap armed -> {self._url} "
                f"({self._sample_rate}Hz/{self._channels}ch/{self._sample_format}, queue={self._queue.maxsize})"
            )
        else:
            logger.info("KWS: audio tap disabled (KWS_ENABLED=0 or empty url)")

    # ------------------------------------------------------------------ ingest
    def _enqueue(self, pcm: bytes) -> None:
        """热路径：必须非阻塞。"""
        try:
            self._queue.put_nowait(pcm)
        except asyncio.QueueFull:
            # 丢最旧的一帧再放新帧，保证延迟不累积
            try:
                self._queue.get_nowait()
            except Exception:  # noqa: BLE001
                pass
            try:
                self._queue.put_nowait(pcm)
            except Exception:  # noqa: BLE001
                pass
            M.bump("audio_frames_dropped")
        M.set_("audio_queue_size", self._queue.qsize())

    async def process_frame(self, frame, direction):  # type: ignore[override]
        # 绝不吞帧：先让基类处理，再原样下游
        await super().process_frame(frame, direction)  # type: ignore[misc]

        if self._enabled and isinstance(frame, InputAudioRawFrame):
            if not self._started:
                self._started = True
                try:
                    self._sender_task = self.create_task(self._sender())
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"KWS: cannot start audio sender task: {e}")
                    self._enabled = False
            if self._enabled:
                audio = getattr(frame, "audio", None)
                if audio:
                    self._enqueue(audio)

        await self.push_frame(frame, direction)  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ sender
    async def _sender(self) -> None:
        import websockets  # 局部导入：pipecat 已依赖 websockets

        attempt = 0
        resumed = False  # Stage 5.4: 上一轮是否刚断过线 → 重连成功后打 [KWS] audio resumed
        while not self._closing:
            try:
                async with websockets.connect(
                    self._url, max_size=None, ping_interval=20, ping_timeout=20
                ) as ws:
                    self._ws = ws
                    attempt = 0
                    M.set_("audio_connected", True)
                    M.set_("audio_last_connect_ts", time.time())
                    M.set_("audio_last_error", None)
                    logger.info("KWS: audio websocket connected")

                    await ws.send(json.dumps({
                        "type": "hello",
                        "sample_rate": self._sample_rate,
                        "channels": self._channels,
                        "sample_format": self._sample_format,
                    }))
                    try:
                        first = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                        if first.get("event") == "ERROR":
                            M.set_("audio_last_error", str(first)[:200])
                            logger.warning(f"KWS: audio handshake rejected: {first}")
                        else:
                            logger.info(f"KWS: audio handshake ok ({first.get('event')})")
                    except Exception as e:  # noqa: BLE001
                        logger.debug(f"KWS: no handshake ack: {e}")

                    if resumed:
                        resumed = False
                        logger.info(f"[KWS] audio resumed "
                                    f"(reconnects={M.get('audio_reconnect_count')})")

                    await self._pump(ws)

            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                M.set_("audio_last_error", f"{type(e).__name__}: {e}"[:200])
                M.set_("audio_connected", False)
                logger.warning(f"KWS: audio websocket error: {type(e).__name__}: {e}")
            finally:
                self._ws = None
                M.set_("audio_connected", False)

            if self._closing:
                break

            delay = RECONNECT_BACKOFF[min(attempt, len(RECONNECT_BACKOFF) - 1)]
            attempt += 1
            resumed = True
            M.bump("audio_reconnect_count")
            logger.info(f"KWS: audio disconnected, reconnect in {delay:g}s "
                        f"(reconnects={M.get('audio_reconnect_count')})")
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise

        logger.info("KWS: audio sender task stopped")

    async def _pump(self, ws) -> None:
        """把队列里的 PCM 发出去；断开时抛异常由 _sender 重连。"""
        while not self._closing:
            try:
                pcm = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            M.set_("audio_queue_size", self._queue.qsize())
            await ws.send(pcm)
            M.bump("audio_frames_sent")
            M.set_("audio_bytes_sent", M.get("audio_bytes_sent", 0) + len(pcm))

    # ------------------------------------------------------------------ teardown
    async def cleanup(self) -> None:
        self._closing = True
        if self._sender_task:
            try:
                self._sender_task.cancel()
            except Exception:  # noqa: BLE001
                pass
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            await super().cleanup()  # type: ignore[misc]
        except Exception:  # noqa: BLE001
            pass
        logger.info("KWS: audio tap cleaned up")
