"""Event Protocol v1 — 权威定义（Core 侧，叶子模块，零内部依赖）。

为什么定义在 core 而不是 gateway:
    依赖方向必须是  clients → gateway → core → services。
    事件的「类型集合」与「envelope 形状」由 Core 定义（Core 知道发生了什么），
    gateway/protocol 只负责**线格式/序列化/版本协商**。
    这样 core 不需要 import gateway，未来把 gateway 拆成独立进程时 Core 零改动。

协议稳定性承诺（Stage 2 起生效）:
    * 字段只增不改不删；新增字段必须可选
    * type 字符串只增不改（改名 = breaking change）
    * protocol_version 在发生 breaking change 时 +1

session_id / client_id / request_id 三者语义（用户 2026-09-11 决策）:
    session_id  一次真实语音对话（可被多个 client 共享观察）
    client_id   一个 Gateway/UI 连接
    request_id  一次具体请求/命令（command.* 的应答配对用）
"""
from __future__ import annotations

import time
from typing import Any, Optional

# --------------------------------------------------------------------- 版本
PROTOCOL_VERSION = 1

# ------------------------------------------------------------- 事件类型 (v1)
# 全部 type 字符串集中在此，禁止在别处硬编码字面量。


class EventType:
    """Event Protocol v1 事件类型注册表。"""

    # --- 系统 ---
    SYSTEM_READY = "system.ready"

    # --- 三态状态机 ---
    STATE_ACTIVE = "state.active"
    STATE_WARM_IDLE = "state.warm_idle"
    STATE_IDLE = "state.idle"

    # --- 唤醒 ---
    WAKE_DETECTED = "wake.detected"

    # --- 用户语音 ---
    USER_SPEECH_START = "user.speech_start"
    USER_SPEECH_END = "user.speech_end"
    USER_TRANSCRIPT_PARTIAL = "user.transcript.partial"
    USER_TRANSCRIPT_FINAL = "user.transcript.final"

    # --- 助手思考/文本 ---
    ASSISTANT_THINKING = "assistant.thinking"
    ASSISTANT_TEXT_DELTA = "assistant.text.delta"
    ASSISTANT_TEXT_DONE = "assistant.text.done"

    # --- TTS 生命周期 ---
    TTS_STARTING = "tts.starting"
    TTS_READY = "tts.ready"
    TTS_SPEAKING = "tts.speaking"
    TTS_STOPPED = "tts.stopped"
    TTS_ERROR = "tts.error"

    # --- 打断 ---
    # Stage 2 只「观察并广播」：由 Pipecat 内建机制产生 InterruptionFrame，
    # 我方 observer 捕获后转发，**不重新实现打断、不改变时序**。
    ASSISTANT_INTERRUPTED = "assistant.interrupted"

    # --- 会话 ---
    SESSION_STARTED = "session.started"
    SESSION_ENDED = "session.ended"

    # --- 客户端连接（Gateway 侧，供 UI 感知 observer 数量）---
    CLIENT_CONNECTED = "client.connected"
    CLIENT_DISCONNECTED = "client.disconnected"

    # --- 错误 ---
    ERROR = "error"

    # --- 数字人（FeatherTalk Stage1: 只读状态广播）---
    AVATAR_STATUS = "avatar.status"


# 完整类型清单（供测试/文档/校验）
ALL_EVENT_TYPES: tuple[str, ...] = tuple(
    v for k, v in vars(EventType).items() if not k.startswith("_") and isinstance(v, str)
)


# ------------------------------------------------------------------ envelope
def make_event(
    type_: str,
    *,
    data: Optional[dict[str, Any]] = None,
    session_id: Optional[str] = None,
    client_id: Optional[str] = None,
    request_id: Optional[str] = None,
    seq: Optional[int] = None,
    timestamp: Optional[float] = None,
) -> dict[str, Any]:
    """构造 v1 envelope。

    timestamp 统一为 **epoch 秒（float）**。
    ⚠️ voice-kws 原生事件用 ISO8601 字符串 —— 由 gateway/adapters/kws_adapter.py
       负责转换，Core 与 UI 一律只面对 epoch 秒。
    """
    return {
        "type": type_,
        "timestamp": float(timestamp) if timestamp is not None else time.time(),
        "session_id": session_id,
        "client_id": client_id,
        "request_id": request_id,
        "seq": seq,
        "protocol_version": PROTOCOL_VERSION,
        "data": data if data is not None else {},
    }


def validate_event(ev: dict[str, Any]) -> list[str]:
    """校验 envelope；返回问题列表（空 = 合法）。供测试与 gateway 入口使用。"""
    problems: list[str] = []
    if not isinstance(ev, dict):
        return ["not a dict"]
    for field in ("type", "timestamp", "data", "protocol_version"):
        if field not in ev:
            problems.append(f"missing field: {field}")
    t = ev.get("type")
    if t is not None and t not in ALL_EVENT_TYPES:
        problems.append(f"unknown type: {t!r}")
    ts = ev.get("timestamp")
    if ts is not None and not isinstance(ts, (int, float)):
        problems.append(f"timestamp must be numeric (epoch seconds), got {type(ts).__name__}")
    if ev.get("protocol_version") != PROTOCOL_VERSION:
        problems.append(f"protocol_version != {PROTOCOL_VERSION}")
    if not isinstance(ev.get("data"), dict):
        problems.append("data must be an object")
    return problems
