"""Hermes / OpenAI-compatible LLM Adapter（Stage 2）

包装现有 LLM（.env: LLM_BASE_URL / LLM_MODEL，含 fallback 端点）。
仅供 Core 侧辅助调用；生产对话仍走既有 Pipecat LLM 处理器。
"""
from __future__ import annotations

import os
import time
from typing import Any, AsyncIterator, Optional

from loguru import logger

from gateway.adapters.base import HealthStatus, LLMProvider, _http_probe, register


@register("llm", "hermes")
class HermesLLMAdapter(LLMProvider):
    name = "hermes"

    def __init__(
        self,
        base_url: str = "",
        api_key: str = "",
        model: str = "",
        fallback_base_url: str = "",
        fallback_api_key: str = "",
        fallback_model: str = "",
    ) -> None:
        self.base_url = base_url or os.environ.get("LLM_BASE_URL", "")
        self.api_key = api_key or os.environ.get("LLM_API_KEY", "")
        self.model = model or os.environ.get("LLM_MODEL", "")
        self.fallback_base_url = fallback_base_url or os.environ.get("LLM_FALLBACK_BASE_URL", "")
        self.fallback_api_key = fallback_api_key or os.environ.get("LLM_FALLBACK_API_KEY", "")
        self.fallback_model = fallback_model or os.environ.get("LLM_FALLBACK_MODEL", "")

    # ------------------------------------------------------------- health
    async def health(self) -> HealthStatus:
        t0 = time.monotonic()
        if not self.base_url:
            return HealthStatus(ok=False, component="llm", detail="LLM_BASE_URL 未配置")
        ok, detail = await _http_probe(f"{self.base_url.rstrip('/')}/models", timeout=5.0)
        return HealthStatus(
            ok=ok,
            component="llm",
            detail=detail,
            latency_ms=(time.monotonic() - t0) * 1000,
            extra={"provider": self.name, "model": self.model,
                   "has_fallback": bool(self.fallback_base_url)},
        )

    # --------------------------------------------------------------- 端点
    def _endpoints(self) -> list[tuple[str, str, str]]:
        """[(base_url, api_key, model)] —— 主 + 备。"""
        out = [(self.base_url, self.api_key, self.model)]
        if self.fallback_base_url:
            out.append((self.fallback_base_url, self.fallback_api_key, self.fallback_model))
        return [(b, k, m) for b, k, m in out if b and m]

    # -------------------------------------------------------------- chat
    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        stream: bool = False,
        timeout: float = 20.0,
        **kwargs: Any,
    ) -> Any:
        import aiohttp

        for base, key, model in self._endpoints():
            try:
                payload = {"model": model, "messages": messages, "stream": stream}
                payload.update(kwargs)
                headers = {"Content-Type": "application/json"}
                if key:
                    headers["Authorization"] = f"Bearer {key}"
                async with aiohttp.ClientSession() as s:
                    async with s.post(
                        f"{base.rstrip('/')}/chat/completions",
                        json=payload, headers=headers,
                        timeout=aiohttp.ClientTimeout(total=timeout),
                    ) as resp:
                        if resp.status != 200:
                            logger.warning(f"LLM_ADAPTER: {model} HTTP {resp.status}")
                            continue
                        if stream:
                            return resp.content
                        data = await resp.json()
                return (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"LLM_ADAPTER: {model} failed: {type(e).__name__}: {e}")
                continue
        return "" if not stream else None
