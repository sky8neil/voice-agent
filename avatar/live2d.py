"""Live2DRenderer —— 包装**现有** Live2D 行为（不改任何 Live2D 代码，SPEC §6/§9）。

现状: Live2D 渲染完全发生在浏览器（clients/web/src/live2d/*）：
    tts.speaking 事件 → 嘴型；assistant.interrupted → 立即闭嘴。
后端因此只需维护状态镜像与对外可用性声明 —— push_audio()/interrupt() 都是直通。
"""
from __future__ import annotations

from typing import Any

from loguru import logger

from avatar.base import AvatarBackend, AvatarStatus


class Live2DRenderer(AvatarBackend):
    name = "live2d"
    _log_tag = "avatar"
    capabilities = {"render": "browser", "video": "none", "audio_in": "tts_tap"}

    def __init__(self, *, degraded: str = "") -> None:
        """degraded 非空时表示「被 fallback 到 live2d」——状态对外仍是可用。"""
        super().__init__()
        self.degraded_note = degraded
        self._status = AvatarStatus(
            backend="live2d", capabilities=dict(self.capabilities))

    async def load(self, profile: Any = None) -> bool:
        """Live2D 无需后端资源；记录 avatar_id 供状态透出。"""
        aid = getattr(profile, "avatar_id", None) or (profile if isinstance(profile, str) else "")
        self._avatar_id = str(aid or "")
        self._status.avatar_id = self._avatar_id
        self._status.available = True
        self._status.reason = ""
        self._status.state = "idle"
        self._log(f"load avatar_id={self._avatar_id or '-'} (browser 渲染)")
        return True

    async def unload(self) -> None:
        self._set_state("idle")

    async def start(self) -> None:
        logger.info(
            f"[avatar] backend=live2d (browser 渲染)"
            f"{f'; note={self.degraded_note}' if self.degraded_note else ''}"
        )

    async def stop(self) -> None:  # noqa: D401
        return None

    def push_audio(self, pcm: bytes, sample_rate: int) -> None:
        # 浏览器 Live2D 自行由 TTS 音频驱动嘴型 —— 后端无动作
        return None

    async def speak(self, audio=None) -> bool:
        # 浏览器 Live2D 自行由 TTS 音频驱动嘴型 —— 无需后端动作
        self._set_state("speaking")
        return True

    async def interrupt(self) -> None:
        self._set_state("interrupted")

    async def idle(self) -> None:
        self._set_state("idle")

    async def health(self) -> dict:
        return {"ok": True, "backend": self.name, "avatar_id": self._status.avatar_id,
                "state": self._status.state, "reason": ""}

    def on_event(self, ev_type: str, data: dict) -> None:
        """从 EventBus 镜像状态（轻量、无 IO）。"""
        m = {
            "tts.speaking": "speaking",
            "tts.stopped": "idle",
            "tts.error": "idle",
            "assistant.interrupted": "interrupted",
            "state.idle": "idle",
            "state.warm_idle": "idle",
            "user.speech_start": "listening",
        }
        new = m.get(ev_type)
        if new:
            self._set_state(new)
