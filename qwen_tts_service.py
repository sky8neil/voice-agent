"""
Qwen3TTSService — Pipecat TTSService for the local Qwen3-TTS HTTP server.

Consumes TextFrame / AggregatedTextFrame (assistant replies) and synthesizes
speech via the streaming endpoint of the resident Qwen3-TTS service
(/opt/qwen3-tts/tts_server_stream.py, default http://127.0.0.1:8021):

    POST /v1/audio/speech/stream?chunk_frames=12
    body: {"text": ..., "speaker": "Serena", "language": "chinese"}
    → chunked raw PCM (audio/L16, rate=24000, mono, int16 LE)

Chunks are forwarded as TTSAudioRawFrame (a subclass of OutputAudioRawFrame),
so the SmallWebRTC transport plays them on the browser side.

Flow (Stage-3 closed loop):
    LLM (LLMTextFrame) -> LLMTextProcessor (sentence aggregation)
      -> this TTS service -> TTSAudioRawFrame -> transport.output() -> WebRTC
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time

from loguru import logger

from pipecat.frames.frames import (
    ErrorFrame,
    Frame,
    TTSAudioRawFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
)
from pipecat.services.tts_service import TTSService

TTS_OUT_SAMPLE_RATE = 24_000
TTS_CHANNELS = 1


class Qwen3TTSService(TTSService):
    """Synthesize assistant text with the local Qwen3-TTS streaming server."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:8021",
        speaker: str = "Serena",
        language: str = "chinese",
        chunk_frames: int = 12,
        initial_buffer_ms: int = 1000,
        backend: str = "qwentts",
        sample_rate: int = TTS_OUT_SAMPLE_RATE,
        **kwargs,
    ):
        super().__init__(sample_rate=sample_rate, **kwargs)
        self._base_url = base_url.rstrip("/")
        self._speaker = speaker
        self._language = language
        self._chunk_frames = chunk_frames
        # TTS 后端：qwentts（默认，量化版 :8021）| faster（未量化版，保留可切回）
        self._backend = backend.strip().lower()
        # 初始缓冲：攒够这段时间的音频才开始播（防开头/块间卡顿）
        self._initial_buffer_ms = max(0, initial_buffer_ms)
        self._initial_buffer_bytes = self._initial_buffer_ms / 1000 * sample_rate * 2
        self._session = None
        self._owns_session = False

    async def start(self, frame: Frame):
        await super().start(frame)
        if self._session is None:
            import aiohttp

            self._session = aiohttp.ClientSession()
            self._owns_session = True

    async def cleanup(self):
        if self._owns_session and self._session:
            await self._session.close()
            self._session = None
        await super().cleanup()

    async def process_frame(self, frame, direction):
        # 调试：跟踪非 TTS 消息帧（bot-llm-text 等）是否穿过本服务到达 transport
        from pipecat.frames.frames import OutputTransportMessageFrame

        if isinstance(frame, OutputTransportMessageFrame):
            logger.info(f"[TTS-PASSTHROUGH] recv {frame.message.get('type')}")
        await super().process_frame(frame, direction)

    def _backend_ready(self) -> bool:
        """Stage 3.1: 经 **GpuManagerFacade** 只读查询 TTS 就绪状态。

        安全第一 —— 以下任一情况都返回 True（不阻断 TTS，保持原行为）：
          · 降级开关关闭
          · facade / supervisor 不可用 / 抛出任何异常
          · **supervisor 从未真正探测过 tts**（避免"未被探测=STOPPED"误判为不可用）
        只有"确实探测过、且状态不是 READY"才降级为纯文本。
        """
        try:
            if os.environ.get("TTS_SKIP_WHEN_NOT_READY", "1").strip().lower() not in (
                    "1", "true", "yes", "on"):
                return True
            from core.gpu_manager.facade import READY as _READY, get_gpu_manager

            gm = get_gpu_manager()
            if not gm.available():
                return True
            if not gm.tts_probed():                # 从未探测 -> 不阻断
                return True
            return gm.tts_state() == _READY
        except Exception:  # noqa: BLE001
            return True

    async def _ensure_backend_ready(self, timeout: float) -> bool:
        """Stage6 4F-v1 / Stage 3.1: TTS 未就绪时，经 **GpuManagerFacade** 唤醒并等待。

        **这是"不要因为 TTS 尚未 READY 丢弃本轮回复"的实现**：
          · STOPPED / FAILED -> facade.start_tts()（唯一入口，幂等，绝不起第二个实例）
          · WAKING / 其它    -> 直接进入等待
          · READY / 未配置   -> 直接返回 True
        任何异常都返回 False（由调用方降级为纯文本），绝不抛出。
        配置: TTS_WAKE_WAIT_S=40 等待上限; TTS_WAKE_WAIT_ENABLED=1 开关。
        """
        try:
            if os.environ.get("TTS_WAKE_WAIT_ENABLED", "1").strip().lower() not in (
                    "1", "true", "yes", "on"):
                return self._backend_ready()
            from core.gpu_manager.facade import FAILED, READY, STOPPED, get_gpu_manager

            gm = get_gpu_manager()
            if not gm.available():
                return True                      # 无 supervisor -> 保持原行为
            st = gm.tts_state()
            if st is None or st == READY:
                return True
            # STOPPED / FAILED -> 主动拉起（facade = 唯一入口，幂等且带显存沉降互锁）
            if st in (STOPPED, FAILED):
                logger.warning(f"[TTS] backend {st} -> 主动唤醒 via GpuManagerFacade"
                               f"（唯一入口，绝不起第二个实例）")
                await gm.start_tts(reason="tts_service_ensure_backend_ready")
            # 等待 READY：委托 facade -> supervisor.wait_ready（本服务不再自行轮询 supervisor）
            t0 = time.time()
            ok = await gm.wait_tts_ready(timeout)
            waited = time.time() - t0
            if ok:
                logger.warning(f"[TTS] backend READY after {waited:.2f}s wait "
                               f"(本轮回复未丢弃)")
                try:
                    import kws_metrics
                    kws_metrics.update({"tts_wake_wait_s": round(waited, 2)})
                except Exception:  # noqa: BLE001
                    pass
                return True
            logger.warning(f"[TTS] backend still {gm.tts_state()} after "
                           f"{timeout}s -> 降级为纯文本")
            return False
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[TTS] _ensure_backend_ready error (ignored): "
                           f"{type(e).__name__}: {e}")
            return self._backend_ready()

    async def run_tts(self, text: str, context_id: str):
        """POST text to the local Qwen3-TTS streaming endpoint, yield PCM frames.

        Stage4A-prep (G4): 若 GPU supervisor 明确报告 TTS 后端不是 READY,
        则**直接降级为"仅文本回复"**：不发起 HTTP 调用、不产生 ErrorFrame,
        只记录日志并结束本段 TTS。这样 Stage 4B 停掉 TTS 时:
          · 浏览器会话不会因反复失败的 TTS 调用而中断
          · 用户仍能通过 RTVI data channel 收到 bot-llm-text 文本回复
        配置: TTS_SKIP_WHEN_NOT_READY=0 可关闭该降级(恢复原行为)。
        """
        # Stage6 4F-v1: 不再"看到非 READY 就直接降级"，而是先尝试唤醒并等待，
        # 以免丢弃本轮回复（TTS 卸载后首次说话时尤其重要）。
        _wait_s = float(os.environ.get("TTS_WAKE_WAIT_S", "40"))
        if not await self._ensure_backend_ready(_wait_s):
            logger.warning(
                f"[TTS] backend not READY after wait -> text-only reply "
                f"(ctx={context_id}, text={text[:40]!r})"
            )
            try:
                yield TTSStoppedFrame()
            except Exception:
                pass
            return

        text = text.strip()
        if not text:
            return
        t0 = time.time()
        logger.info(
            f"[TTS] synth start: text={text[:60]!r} ctx={context_id}"
        )
        if self._backend == "faster":
            # 未量化版（faster-qwen3-tts）自定义流式端点
            url = f"{self._base_url}/v1/audio/speech/stream?chunk_frames={self._chunk_frames}"
            payload = {
                "text": text,
                "speaker": self._speaker,
                "language": self._language,
            }
        else:
            # qwentts.cpp（OpenAI 兼容，量化版）：input / voice / response_format
            #   - 音色名为小写（Serena -> serena）
            #   - response_format=pcm 时按 s16le 24kHz 边生成边流式返回
            #   - 语言由服务端 --lang 决定（请求体无语言字段）
            url = f"{self._base_url}/v1/audio/speech"
            payload = {
                "input": text,
                "voice": self._speaker.lower(),
                "response_format": "pcm",
            }
        headers = {"Content-Type": "application/json"}

        try:
            if self._session is None:
                raise RuntimeError("HTTP session not initialized; call start() first")
            yield TTSStartedFrame()
            total_bytes = 0
            n_chunks = 0
            first_at = None
            buffered = bytearray()
            async with self._session.post(url, json=payload, headers=headers) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    logger.error(f"[TTS] HTTP {resp.status}: {body[:200]}")
                    yield ErrorFrame(error=f"Qwen3TTS HTTP {resp.status}: {body[:200]}")
                    yield TTSStoppedFrame()
                    return
                async for chunk in resp.content.iter_chunked(8192):
                    if not chunk:
                        continue
                    if first_at is None:
                        first_at = time.time()
                        logger.info(f"[TTS] first audio chunk @ {first_at - t0:.2f}s (TTFA)")
                    # 初始缓冲：攒够 initial_buffer_ms 才开始播放（防开头卡顿）
                    if len(buffered) < self._initial_buffer_bytes:
                        buffered += chunk
                        total_bytes += len(chunk)
                        if len(buffered) < self._initial_buffer_bytes:
                            continue
                        # 攒够了：一次发出整段缓冲
                        buf_start = time.time()
                        logger.info(
                            f"[TTS] initial buffer filled: {len(buffered)/48000:.2f}s "
                            f"audio @ {buf_start - t0:.2f}s -> start playback"
                        )
                        yield TTSAudioRawFrame(
                            audio=bytes(buffered),
                            sample_rate=TTS_OUT_SAMPLE_RATE,
                            num_channels=TTS_CHANNELS,
                            context_id=context_id,
                        )
                        n_chunks += 1
                        buffered.clear()
                        continue
                    # 正常流：直接 yield
                    yield TTSAudioRawFrame(
                        audio=chunk,
                        sample_rate=TTS_OUT_SAMPLE_RATE,
                        num_channels=TTS_CHANNELS,
                        context_id=context_id,
                    )
                    total_bytes += len(chunk)
                    n_chunks += 1
                # 结尾残留（短音频不足缓冲的情况）
                if buffered:
                    yield TTSAudioRawFrame(
                        audio=bytes(buffered),
                        sample_rate=TTS_OUT_SAMPLE_RATE,
                        num_channels=TTS_CHANNELS,
                        context_id=context_id,
                    )
                    total_bytes += len(buffered)
                    n_chunks += 1
                    logger.info(f"[TTS] flush tail {len(buffered)/48000:.2f}s")
                    buffered.clear()
            dt = time.time() - t0
            logger.info(
                f"[TTS] synth done: {total_bytes/48000:.2f}s audio "
                f"({n_chunks} chunks) in {dt:.2f}s ctx={context_id}"
            )
            yield TTSStoppedFrame()
        except asyncio.CancelledError:
            logger.info(f"[TTS] synthesis cancelled ctx={context_id}")
            raise
        except Exception as e:
            logger.error(f"[TTS] error: {e}")
            import traceback

            logger.error(traceback.format_exc())
            yield ErrorFrame(error=f"Qwen3TTS error: {e}")
            yield TTSStoppedFrame()
