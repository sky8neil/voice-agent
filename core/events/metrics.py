"""kws_metrics.py — 进程级共享指标（供 /tmp status 文件与日志使用，无外部依赖）"""
from __future__ import annotations

from typing import Any, Dict

METRICS: Dict[str, Any] = {
    # audio tap
    "audio_connected": False,
    "audio_reconnect_count": 0,
    "audio_frames_sent": 0,
    "audio_frames_dropped": 0,
    "audio_bytes_sent": 0,
    "audio_queue_size": 0,
    "audio_queue_max": 0,
    "audio_last_connect_ts": None,
    "audio_last_error": None,
    # events client
    "events_connected": False,
    "events_reconnect_count": 0,
    "events_received": 0,
    "events_last_error": None,
}


def snapshot() -> Dict[str, Any]:
    return dict(METRICS)


def get(key: str, default: Any = None) -> Any:
    return METRICS.get(key, default)


def bump(key: str, delta: int = 1) -> None:
    METRICS[key] = METRICS.get(key, 0) + delta


def set_(key: str, value: Any) -> None:
    METRICS[key] = value


def update(d: Dict[str, Any]) -> None:
    """批量写入（Stage 4A: GPU supervisor 状态上报用）。"""
    try:
        METRICS.update(d)
    except Exception:
        pass
