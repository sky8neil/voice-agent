"""Qwen TTS Adapter（Stage 2）

包装**现有** qwentts.cpp 服务（/opt/qwentts-cpp，端口 8021，OpenAI 兼容）。
生产音频链路仍走既有 Pipecat TTS 服务（`qwen_tts_service.py`）——本 Adapter
提供标准接口，且 **start()/stop() 委托 Core GPU Manager**，
绝不自己 kill / 起进程 / 碰 nvidia-smi。

端点（实测自 qwen_tts_service.py，量化版分支）:
    POST /v1/audio/speech  {input, voice, response_format:"pcm"}
    -> s16le 24kHz 单声道，边生成边流式返回

参考实现（Legacy, 未改动，供 Stage 3 对照）:
    /opt/voice-agent/legacy/qwen_tts_service.py
"""
from __future__ import annotations

import os
import time
from typing import Optional

from loguru import logger

from core.events.bus import safe_emit
from core.events.protocol import EventType
from gateway.adapters.base import HealthStatus, TTSProvider, _http_probe, register

DEFAULT_HEALTH = os.environ.get("TTS_READY_URL", "http://127.0.0.1:8021/health")
DEFAULT_BASE = f"http://127.0.0.1:{os.environ.get('TTS_PORT', '8021')}"
HEALTH_CONTAINS = os.environ.get("TTS_HEALTH_CONTAINS", "")


@register("tts", "qwen")
class QwenTTSAdapter(TTSProvider):
    name = "qwen"

    def __init__(self, base_url: str = "", health_url: str = "", voice: str = "") -> None:
        self.base_url = base_url or DEFAULT_BASE
        self.health_url = health_url or DEFAULT_HEALTH
        self.voice = voice or os.environ.get("TTS_VOICE", "serena")

    # ------------------------------------------------------------- health
    async def health(self) -> HealthStatus:
        t0 = time.monotonic()
        ok, detail = await _http_probe(self.health_url)
        if ok and HEALTH_CONTAINS and HEALTH_CONTAINS not in detail:
            ok = False
            detail += f" (missing {HEALTH_CONTAINS!r})"
        return HealthStatus(
            ok=ok,
            component="tts",
            detail=detail,
            latency_ms=(time.monotonic() - t0) * 1000,
            extra={"provider": self.name, "voice": self.voice},
        )

    # --------------------------------------------------------- synthesize
    async def synthesize(
        self,
        text: str,
        *,
        voice: Optional[str] = None,
        sample_rate: int = 24000,
        timeout: float = 60.0,
    ) -> bytes:
        """返回 PCM16 s16le 单声道字节。失败返回 b""（不抛异常）。"""
        import aiohttp

        text = (text or "").strip()
        if not text:
            return b""
        url = f"{self.base_url}/v1/audio/speech"
        payload = {
            "input": text,
            "voice": (voice or self.voice).lower(),
            "response_format": "pcm",
        }
        buf = bytearray()
        t0 = time.monotonic()
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    url, json=payload, timeout=aiohttp.ClientTimeout(total=timeout)
                ) as resp:
                    if resp.status != 200:
                        body = (await resp.text())[:200]
                        logger.warning(f"TTS_ADAPTER: HTTP {resp.status}: {body}")
                        return b""
                    async for chunk in resp.content.iter_chunked(8192):
                        if chunk:
                            buf += chunk
        except Exception as e:  # noqa: BLE001
            logger.warning(f"TTS_ADAPTER: synthesize failed: {type(e).__name__}: {e}")
            try:
                safe_emit(EventType.TTS_ERROR, data={
                    "component": "tts", "op": "synthesize",
                    "error": f"{type(e).__name__}: {e}",
                })
            except Exception:  # noqa: BLE001
                pass
            return b""
        logger.info(
            f"TTS_ADAPTER: synthesize {len(text)} chars -> {len(buf)}B "
            f"({time.monotonic() - t0:.2f}s)"
        )
        return bytes(buf)

    # ------------------------------------------------- 生命周期（委托 Core）
    async def start(self) -> bool:
        """⚠️ 委托 Core GPU Manager —— 唯一允许管理 TTS 生命周期的地方。"""
        from core.gpu_manager.facade import get_gpu_manager

        return await get_gpu_manager().ensure_tts_ready()

    async def stop(self) -> bool:
        from core.gpu_manager.facade import get_gpu_manager

        return await get_gpu_manager().stop_tts()
