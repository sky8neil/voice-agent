"""AvatarBackend 抽象基类（SPEC §6）。

统一能力: load/unload/start/stop/push_audio/interrupt/idle/health/get_state/refresh/speak。
任何实现都**不允许**抛异常中断 ASR/LLM/TTS 主流程。

向后兼容：`AvatarRenderer = AvatarBackend`（旧名别名，Stage-1 代码可继续引用）。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any


@dataclass
class AvatarStatus:
    """对外状态快照（可整体放进 status 快照 / 事件）。"""

    backend: str = "live2d"
    state: str = "idle"            # idle | speaking | interrupted | unavailable
    available: bool = True
    reason: str = ""               # 不可用原因（availability 检查器语义）
    avatar_id: str = ""            # SPEC §6 新增
    capabilities: dict = field(default_factory=dict)  # SPEC §6 新增
    fps: int = 0                   # SPEC §6 新增


def as_dict(s: AvatarStatus) -> dict[str, Any]:
    try:
        return asdict(s)
    except Exception:  # noqa: BLE001
        return {
            "backend": s.backend,
            "state": s.state,
            "available": s.available,
            "reason": s.reason,
            "avatar_id": getattr(s, "avatar_id", ""),
            "capabilities": getattr(s, "capabilities", {}),
            "fps": getattr(s, "fps", 0),
        }


class AvatarBackend:
    """数字人后端接口。子类实现 visible/partially 可用即可。"""

    name: str = "base"
    capabilities: dict = {"render": "none", "video": "none", "audio_in": "none"}

    def __init__(self) -> None:
        self._status = AvatarStatus(
            backend=self.name, capabilities=dict(self.capabilities))
        self._last_state = ""
        self._avatar_id = ""
        self._fps = 0

    # ------------------------------------------------------------ 生命周期
    async def start(self) -> None:  # pragma: no cover - 接口
        """幂等启动资源。不可用时只置 unavailable，**绝不抛异常**。"""

    async def stop(self) -> None:  # pragma: no cover - 接口
        """停止资源（幂等）。"""

    async def load(self, profile: Any) -> bool:
        """载入/切换人物；幂等；失败返回 False（不抛）。SPEC §6。"""
        return True

    async def unload(self) -> None:
        """释放当前人物资源。SPEC §6。"""
        self._set_state("idle")

    # ------------------------------------------------------------ 能力
    def push_audio(self, pcm: bytes, sample_rate: int) -> None:
        """喂 TTS PCM（**同步、非阻塞**，只入队）。SPEC §6。"""
        return None

    async def speak(self, audio: Any = None) -> bool:
        """兼容旧调用，等价于 push_audio(None)。"""
        if audio is not None:
            try:
                self.push_audio(audio, 24000)
            except Exception:  # noqa: BLE001
                return False
        self._set_state("speaking")
        return True

    async def interrupt(self) -> None:
        """打断：立即回 idle（由 specific 实现清空队列）。"""
        self._set_state("interrupted")

    async def idle(self) -> None:
        """进入 idle（嘴闭合/持续显示）。"""
        self._set_state("idle")

    # ------------------------------------------------------------ 状态
    def status(self) -> AvatarStatus:
        return self._status

    def set_unavailable(self, reason: str) -> None:
        self._status.backend = self.name
        self._status.available = False
        self._status.reason = reason
        self._status.state = "unavailable"
        self._log_transition(f"unavailable reason={reason}")

    def get_state(self) -> dict[str, Any]:
        """含 avatar_id/backend/state/available/reason/capabilities/fps。SPEC §6。"""
        out = as_dict(self._status)
        caps = dict(self.capabilities)
        out["capabilities"] = caps or out.get("capabilities") or {}
        out["avatar_id"] = self._status.avatar_id or self._avatar_id
        out["fps"] = self._status.fps or self._fps
        out["backend"] = self.name
        return out

    async def health(self) -> dict[str, Any]:
        """可用性健康快照 {"ok":bool,"reason":str,...}。SPEC §6。"""
        st = self._status
        return {
            "ok": bool(st.available and st.state != "unavailable"),
            "backend": self.name,
            "avatar_id": st.avatar_id,
            "state": st.state,
            "reason": st.reason,
        }

    async def refresh(self) -> None:
        """可用性复评（保留旧名）。"""
        return None

    def _set_state(self, state: str) -> None:
        self._status.state = state
        self._log_transition(state)

    def _log_transition(self, new_state: str) -> None:
        """状态迁移才打日志（绝不每帧打印）。"""
        if new_state != self._last_state:
            self._last_state = new_state
            self._log(f"state={new_state}")

    def _log(self, msg: str) -> None:
        try:
            from loguru import logger

            logger.info(f"[{self._log_tag}] {msg}")
        except Exception:  # noqa: BLE001
            pass

    _log_tag: str = "avatar"

    # ------------------------------------------------------------ 事件
    def on_event(self, ev_type: str, data: dict[str, Any]) -> None:
        """订阅 EventBus 的镜像钩子（由 manager 统一派发；实现可选）。

        sync 方法：子类只做轻量状态操作；带 IO 的放 async hook `on_event_async`。
        """
        return None


# Stage-1 兼容别名（SPEC §6：保留旧名 AvatarRenderer）
AvatarRenderer = AvatarBackend
