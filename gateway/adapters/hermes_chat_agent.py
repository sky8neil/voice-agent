"""Hermes Chat Agent 适配器（官方 api_server，仅回环）。

对外是「Hermes Chat Agent 客户端」：走 Hermes 官方 `POST /v1/chat/completions`
流式接口，人格 / 记忆 / 摘要全部由 Hermes 负责，本项目**只**转发当前一轮用户文本。

硬约束（见 docs/SPEC-hermes-backend.md）：
  · 绝不发送 system prompt / 人格文本（避免污染 Hermes 核心人格）
  · 每次请求只发当前一轮 user 消息，历史由 Hermes 按 session_id 管理
  · 不调用 Hermes 底层模型/OAI Provider API，不读写 state.db
  · 日志绝不输出 api_key；非 200 只输出状态码与响应片段
"""
from __future__ import annotations

import json
from typing import Any, AsyncIterator, Tuple

import httpx
from loguru import logger


class HermesChatAgentError(RuntimeError):
    """Hermes Chat Agent 调用失败。"""


class HermesChatAgentClient:
    """Hermes Chat Agent 官方 api_server 客户端（httpx）。"""

    def __init__(self, base_url: str, api_key: str, agent: str = "chat",
                 user: str = "sky", timeout: float = 120.0) -> None:
        self._base_url = str(base_url or "").rstrip("/")
        self._api_key = api_key
        self._agent = agent or "chat"
        self._user = user or "sky"
        self._timeout = float(timeout)

    # ------------------------------------------------------------------ 内部
    def _headers(self, session_id: str) -> dict:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        if session_id:
            headers["X-Hermes-Session-Id"] = str(session_id)
        if self._user:
            # 可选记忆域头（官方支持）
            headers["X-Hermes-Session-Key"] = str(self._user)
        return headers

    def _url(self, path: str) -> str:
        return f"{self._base_url}{path}"

    @staticmethod
    def _warn_transport_error(exc: Exception) -> None:
        """连接错误 / 401-403 / 超时给不同 warning 文案（不打印 key）。"""
        if isinstance(exc, httpx.ConnectError):
            logger.warning("HERMES: 无法连接 Hermes api_server（连接错误）")
        elif isinstance(exc, (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.TimeoutException)):
            logger.warning("HERMES: 请求超时（Hermes agent 固定开销较大，可调大 timeout）")
        else:
            logger.warning(f"HERMES: 传输异常: {type(exc).__name__}")

    def _raise_http_error(self, status: int, snippet: str) -> None:
        if status in (401, 403):
            logger.warning(f"HERMES: 认证被拒（HTTP {status}），请检查 HERMES_API_KEY")
        else:
            logger.warning(f"HERMES: HTTP {status}")
        raise HermesChatAgentError(
            f"Hermes Chat Agent HTTP {status}: {snippet[:200]!r}"
        )

    def _parse_sse_data(self, data: str) -> dict | None:
        try:
            obj = json.loads(data)
        except Exception:
            return None
        return obj if isinstance(obj, dict) else None

    # ------------------------------------------------------------------ 健康
    async def health(self) -> Tuple[bool, dict]:
        """GET /v1/capabilities；返回 (ok, 摘要dict)。任何异常 → (False, {...})，不抛。"""
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self._timeout)) as client:
                resp = await client.get(
                    self._url("/v1/capabilities"),
                    headers={"Authorization": f"Bearer {self._api_key}"},
                )
            if resp.status_code == 200:
                summary: dict[str, Any] = {"status": resp.status_code}
                try:
                    data = resp.json()
                except Exception:
                    data = None
                if isinstance(data, dict):
                    summary["capabilities"] = sorted(str(k) for k in data.keys())
                return True, summary
            logger.warning(f"HERMES: capabilities HTTP {resp.status_code}")
            return False, {"status": resp.status_code}
        except Exception as e:  # noqa: BLE001 — health 绝不抛
            self._warn_transport_error(e)
            return False, {"error": type(e).__name__}

    # ------------------------------------------------------------------ 流式
    async def stream_chat(self, text: str, session_id: str) -> AsyncIterator[str]:
        """异步生成器：逐块 yield 内容增量（仅 delta.content）。

        - POST /v1/chat/completions, stream=True, model=self._agent
        - 只解析 data: 行；忽略 event: 行（hermes.tool.progress 等）
        - data: [DONE] → 结束
        - 非 200 → raise HermesChatAgentError
        """
        body = {
            "model": self._agent,
            "messages": [{"role": "user", "content": text}],
            "stream": True,
        }
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self._timeout)) as client:
                async with client.stream(
                    "POST",
                    self._url("/v1/chat/completions"),
                    json=body,
                    headers=self._headers(session_id),
                ) as resp:
                    if resp.status_code != 200:
                        raw = await resp.aread()
                        self._raise_http_error(
                            resp.status_code,
                            raw.decode("utf-8", errors="replace"),
                        )
                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        if line.startswith("event:"):
                            continue  # hermes.tool.progress 等自定义事件 → 忽略
                        if not line.startswith("data:"):
                            continue
                        data = line[len("data:"):].strip()
                        if data == "[DONE]":
                            break
                        obj = self._parse_sse_data(data)
                        if obj is None:
                            continue
                        choices = obj.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        content = delta.get("content")
                        if content:
                            yield content
        except HermesChatAgentError:
            raise
        except Exception as e:  # noqa: BLE001
            self._warn_transport_error(e)
            raise HermesChatAgentError(
                f"Hermes Chat Agent stream failed: {type(e).__name__}"
            ) from e

    # ------------------------------------------------------------------ 非流式
    async def chat(self, text: str, session_id: str) -> str:
        """非流式：stream=False，返回 choices[0].message.content。"""
        body = {
            "model": self._agent,
            "messages": [{"role": "user", "content": text}],
            "stream": False,
        }
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self._timeout)) as client:
                resp = await client.post(
                    self._url("/v1/chat/completions"),
                    json=body,
                    headers=self._headers(session_id),
                )
            if resp.status_code != 200:
                self._raise_http_error(
                    resp.status_code,
                    resp.text or "",
                )
            data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                return ""
            message = choices[0].get("message") or {}
            content = message.get("content")
            if isinstance(content, list):
                return "".join(
                    str(part.get("text", ""))
                    for part in content
                    if isinstance(part, dict)
                )
            return str(content or "")
        except HermesChatAgentError:
            raise
        except Exception as e:  # noqa: BLE001
            self._warn_transport_error(e)
            raise HermesChatAgentError(
                f"Hermes Chat Agent request failed: {type(e).__name__}"
            ) from e
