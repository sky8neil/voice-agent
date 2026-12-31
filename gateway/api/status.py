"""Gateway · 只读状态聚合（command.get_status 的实现）。

⚠️ 边界铁律（用户 2026-09-11）:
    Gateway 只能通过 **Core 公开接口 / EventBus** 工作。禁止:
        Gateway → supervisor      (必须走 core.gpu_manager.facade)
        Gateway → TTS 进程
        Gateway → nvidia-smi      (必须走 Core)
        Gateway → ASR 内部实现    (必须走 Adapter)
    本文件严格遵守：所有数据都从 core.* 或 adapters 拿。
"""
from __future__ import annotations

import os
import time
from typing import Any, Optional

from core.events.bus import get_bus
from core.gpu_manager.facade import ASR, TTS, get_gpu_manager
from core.session.registry import get_registry

_STARTED_AT = time.time()


def _state_label(states: dict[str, str]) -> str:
    """由 worker 状态推断对外三态标签（仅供展示，不改变真实状态机）。"""
    tts = states.get(TTS)
    if tts in ("WAKING", "STARTING", "RUNNING", "READY"):
        return "ACTIVE"
    # 状态机真实三态由 Core 上报；此处只是兜底展示
    return "IDLE"


def build_status(*, extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """聚合状态快照。**绝不抛异常**（任何子项失败都降级为 null）。"""
    gm = get_gpu_manager()
    reg = get_registry()
    bus = get_bus()

    gpu_status: dict[str, Any] = {}
    try:
        gpu_status = gm.get_status()
    except Exception as e:  # noqa: BLE001
        gpu_status = {"available": False, "error": f"{type(e).__name__}: {e}"}

    states = {
        "asr": gpu_status.get("asr_state") or gm.state_of(ASR),
        "tts": gpu_status.get("tts_state") or gm.state_of(TTS),
    }

    session_view: dict[str, Any] = {}
    try:
        session_view = reg.snapshot()
    except Exception as e:  # noqa: BLE001
        session_view = {"error": f"{type(e).__name__}: {e}"}

    out: dict[str, Any] = {
        "gateway": {
            "uptime_s": round(time.time() - _STARTED_AT, 1),
            "pid": os.getpid(),
            "ws_clients": bus.subscriber_count,
            "eventbus": bus.stats,
        },
        "core": {
            "pid": os.getpid(),
            "state": _state_label(states),
            "active_session_id": session_view.get("active_session_id"),
            "sessions_total": session_view.get("sessions_total", 0),
        },
        "workers": states,
        "gpu": gpu_status,
        "sessions": session_view,
        "protocol_version": 1,
    }
    # FeatherTalk Stage1: 数字人状态只读快照（失败绝不影响快照本身）
    try:
        from avatar.manager import avatar_snapshot

        out["avatar"] = avatar_snapshot()
    except Exception as e:  # noqa: BLE001
        out["avatar"] = {"available": False, "error": f"{type(e).__name__}: {e}"}
    if extra:
        out.update(extra)
    return out


async def get_status() -> dict[str, Any]:
    return build_status()
