"""Gateway 线格式（wire format）— envelope 序列化 + 命令解析。

依赖方向: gateway → core（单向）。Core 永远不 import gateway。
本模块**只做格式转换**，不含业务逻辑。
"""
from __future__ import annotations

import json
import uuid
from typing import Any, Optional

from core.events.protocol import PROTOCOL_VERSION, validate_event

# ------------------------------------------------------------- 控制命令白名单
# Stage 2 刻意**只开放安全只读命令**（用户 2026-09-11 明确）:
#   command.wake / command.interrupt / command.end_session 暂不开放
SAFE_COMMANDS = {
    "command.get_status",
    "command.ping",
}

# 已定义但本阶段禁用的命令（收到即回错，避免 UI 误以为可用）
RESERVED_COMMANDS = {
    "command.wake",
    "command.interrupt",
    "command.end_session",
    "command.send_text",
    "command.set_character",
    "command.set_voice",
    "command.set_mode",
}


def dumps(ev: dict[str, Any]) -> str:
    return json.dumps(ev, ensure_ascii=False, separators=(",", ":"))


def loads(raw: str | bytes) -> Optional[dict[str, Any]]:
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except Exception:  # noqa: BLE001
        return None


def new_request_id() -> str:
    return f"req-{uuid.uuid4().hex[:10]}"


def make_reply(
    *,
    request_id: Optional[str],
    ok: bool,
    data: Optional[dict[str, Any]] = None,
    error: Optional[str] = None,
    session_id: Optional[str] = None,
    client_id: Optional[str] = None,
) -> dict[str, Any]:
    """构造命令应答。type 固定为 command.reply（不占用事件命名空间）。"""
    payload: dict[str, Any] = {"ok": ok}
    if error:
        payload["error"] = error
    if data:
        payload["data"] = data
    return {
        "type": "command.reply",
        "timestamp": __import__("time").time(),
        "session_id": session_id,
        "client_id": client_id,
        "request_id": request_id,
        "protocol_version": PROTOCOL_VERSION,
        "data": payload,
    }


__all__ = [
    "PROTOCOL_VERSION",
    "SAFE_COMMANDS",
    "RESERVED_COMMANDS",
    "dumps",
    "loads",
    "make_reply",
    "new_request_id",
    "validate_event",
]
