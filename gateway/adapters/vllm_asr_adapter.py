"""vLLM ASR Adapter（Stage 2）

包装**现有** vLLM realtime ASR（/opt/vllm-pascal，端口 8010）。
刻意不重写音频链路 —— 生产音频仍走既有 Pipecat STT 服务
（`qwen_realtime_stt.py`）。本 Adapter 提供标准接口，供:
  * non-realtime / 批量 / 辅助转写
  * 未来把 STT 从 Pipecat 内部迁到 Core 时替换实现

协议（与 qwen_realtime_stt.py 实测一致）:
    session.update -> input_audio_buffer.append(PCM16/16k/mono/base64)
                   -> input_audio_buffer.commit(start)
                   -> input_audio_buffer.commit{final:true}(end)
                   <- transcription.delta / transcription.done{text}

🚫 绝不触碰 ASR 生命周期：本文件无 start/stop，只有 health + transcribe。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from typing import Optional

from loguru import logger

from core.events.protocol import EventType
from core.events.bus import safe_emit
from gateway.adapters.base import ASRProvider, HealthStatus, _http_probe, register

DEFAULT_WS = os.environ.get("ASR_WS_URL", "ws://127.0.0.1:8010/v1/realtime")
DEFAULT_HEALTH = os.environ.get("ASR_READY_URL", "http://127.0.0.1:8010/health")
DEFAULT_MODEL = os.environ.get("ASR_MODEL", "Qwen3-ASR")


@register("asr", "vllm")
class VllmASRAdapter(ASRProvider):
    name = "vllm"

    def __init__(self, ws_url: str = "", health_url: str = "", model: str = "") -> None:
        self.ws_url = ws_url or DEFAULT_WS
        self.health_url = health_url or DEFAULT_HEALTH
        self.model = model or DEFAULT_MODEL

    # ------------------------------------------------------------- health
    async def health(self) -> HealthStatus:
        t0 = time.monotonic()
        ok, detail = await _http_probe(self.health_url)
        return HealthStatus(
            ok=ok,
            component="asr",
            detail=detail,
            latency_ms=(time.monotonic() - t0) * 1000,
            extra={"provider": self.name, "ws": self.ws_url},
        )

    # ---------------------------------------------------------- transcribe
    async def transcribe(
        self,
        audio: bytes,
        *,
        sample_rate: int = 16000,
        language: Optional[str] = None,
        timeout: float = 30.0,
    ) -> str:
        """一次性转写 PCM16 单声道音频。失败返回 ""（不抛异常）。"""
        import aiohttp

        if not audio:
            return ""
        t0 = time.monotonic()
        finals: list[str] = []
        try:
            session = aiohttp.ClientSession()
            try:
                async with session.ws_connect(self.ws_url, timeout=timeout) as ws:
                    first = json.loads(await asyncio.wait_for(ws.receive_str(), timeout=10))
                    logger.debug(f"ASR_ADAPTER: first event {first.get('type')}")
                    await ws.send_str(json.dumps({
                        "type": "session.update",
                        "model": self.model,
                        "modalities": ["text"],
                    }))
                    await ws.send_str(json.dumps({"type": "input_audio_buffer.commit"}))
                    # 分块 append（PCM16 16k mono）
                    for i in range(0, len(audio), 8192):
                        b64 = base64.b64encode(audio[i:i + 8192]).decode()
                        await ws.send_str(json.dumps({
                            "type": "input_audio_buffer.append", "audio": b64,
                        }))
                    await ws.send_str(json.dumps({
                        "type": "input_audio_buffer.commit", "final": True,
                    }))

                    deadline = time.monotonic() + timeout
                    async for msg in ws:
                        if time.monotonic() > deadline:
                            break
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            data = json.loads(msg.data)
                        except Exception:  # noqa: BLE001
                            continue
                        et = data.get("type")
                        if et == "transcription.done":
                            txt = (data.get("text") or "").strip()
                            if txt:
                                finals.append(txt)
                            break
                        if et == "error":
                            logger.warning(f"ASR_ADAPTER: server error {data}")
                            break
            finally:
                await session.close()
        except Exception as e:  # noqa: BLE001 — Adapter 不把异常带给调用方
            logger.warning(f"ASR_ADAPTER: transcribe failed: {type(e).__name__}: {e}")
            try:
                safe_emit(EventType.ERROR, data={
                    "component": "asr", "op": "transcribe",
                    "error": f"{type(e).__name__}: {e}",
                })
            except Exception:  # noqa: BLE001
                pass
            return ""

        text = " ".join(finals).strip()
        logger.info(
            f"ASR_ADAPTER: transcribe {len(audio)}B -> {text[:60]!r} "
            f"({time.monotonic() - t0:.2f}s)"
        )
        return text
