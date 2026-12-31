"""KWS Adapter — 把 voice-kws 原生事件转换成 v1 envelope。

为什么需要它:
    voice-kws 是**独立服务**（用户决策：保持独立、不搬入本仓），
    它说自己的原生协议（`{"event": "WAKE", ...}`，timestamp 为 ISO8601 字符串）。
    本 Adapter 负责翻译 → 统一 envelope。**voice-kws 一行都不用改。**

原生事件 → v1 事件映射:
    WAKE            -> wake.detected
    SLEEP_REQUEST   -> (仅日志；不代表状态机立即 idle)
    READY / HELLO   -> 不转发（连接握手噪音）

⚠️ 与既有 kws_events_client.emit_local_wake() 的关系:
    本文件是**独立旁路**，不替代、不修改既有客户端。
    Stage 2 期间两条路径互不影响。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from loguru import logger

from gateway.adapters.base import HealthStatus, KWSProvider, register
from core.events.protocol import EventType, make_event

# voice-kws 原生事件名 -> v1 type
KWS_EVENT_MAP: dict[str, str] = {
    "WAKE": EventType.WAKE_DETECTED,
    "SLEEP_REQUEST": EventType.STATE_IDLE,
}

# 握手 / 噪音事件：不转发
KWS_IGNORED = {"READY", "HELLO", "PONG", "SUBSCRIBED"}


def _to_epoch(ts: Any) -> Optional[float]:
    """ISO8601 字符串 / 数字 → epoch 秒。转换失败返回 None（由 make_event 兜底 now）。"""
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    if isinstance(ts, str):
        s = ts.strip().replace("Z", "+00:00")
        try:
            d = datetime.fromisoformat(s)
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return d.timestamp()
        except Exception:  # noqa: BLE001
            return None
    return None


def translate_native(raw: dict[str, Any], *, session_id: Optional[str] = None) -> Optional[dict[str, Any]]:
    """voice-kws 原生事件 → v1 envelope。返回 None 表示「已忽略」。

    ⚠️ 刻意不使用 Protocol 的 EVENT_KWS 常量，因为 voice-kws 的原生字段名是 "keyword"。
    """
    if not isinstance(raw, dict):
        return None
    native = str(raw.get("event") or raw.get("type") or "").upper()
    if not native:
        return None
    if native in KWS_IGNORED:
        logger.debug(f"KWS_ADAPTER: ignored native event {native}")
        return None

    v1_type = KWS_EVENT_MAP.get(native)
    if v1_type is None:
        logger.debug(f"KWS_ADAPTER: unknown native event {native!r}; forwarded as-is")
        v1_type = EventType.ERROR

    data = {
        "source": "kws",
        "native_event": native,
        "keyword": raw.get("keyword"),
        "score": raw.get("score"),
        "provider": "voice-kws",
    }
    data = {k: v for k, v in data.items() if v is not None or k in ("source", "native_event")}

    return make_event(
        v1_type,
        data=data,
        session_id=session_id,
        timestamp=_to_epoch(raw.get("timestamp") or raw.get("ts")),
    )


@register("kws", "voice-kws")
class VoiceKwsAdapter(KWSProvider):
    """voice-kws 适配器（把事件推进 Core EventBus）。"""

    name = "voice-kws"

    def __init__(self, endpoint: str = "") -> None:
        import os

        self.endpoint = endpoint or os.environ.get(
            "KWS_EVENTS_WS", "ws://127.0.0.1:8070/events"
        )

    async def health(self) -> HealthStatus:
        import time

        from gateway.adapters.base import _http_probe  # 复用内部探针

        url = self.endpoint.replace("ws://", "http://").replace("/events", "/health")
        t0 = time.monotonic()
        ok, detail = await _http_probe(url)
        return HealthStatus(
            ok=ok,
            component="kws",
            detail=detail,
            latency_ms=(time.monotonic() - t0) * 1000,
            extra={"endpoint": self.endpoint},
        )

    async def listen(self, on_event) -> None:  # pragma: no cover - 由 gateway 运行时驱动
        """订阅原生事件并回调**已翻译**的 envelope。

        真正的长连接由既有 `kws_events_client.py` 负责（它已生产验证）。
        本方法提供标准入口，供未来替换实现。
        """
        raise NotImplementedError(
            "Stage 2: 由既有 kws_events_client 驱动；本类提供翻译函数 translate_native()"
        )
