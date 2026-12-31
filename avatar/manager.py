"""AvatarManager —— registry 集成 + 后端/人物切换编排（SPEC §9）。

默认 live2d；`AVATAR_BACKEND=feathertalk` 时尝试载入 feathertalk profile，
失败自动 fallback 到 live2d 并把真实原因透出（绝不抛异常、绝不影响语音主链路）。
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Optional

from loguru import logger

from avatar.base import AvatarBackend, AvatarStatus, as_dict
from avatar.live2d import Live2DRenderer
from avatar.feathertalk import FeatherTalkRenderer
from avatar.registry import AvatarProfile, AvatarRegistry
from core.events.protocol import EventType

# 数字人状态事件的唯一真源是 core.events.protocol.EventType（禁止本地字面量）
AVATAR_STATUS_EVENT = EventType.AVATAR_STATUS

_VALID_BACKENDS = ("live2d", "feathertalk")


class AvatarManager:
    """进程级单例的装配器 + EventBus 事件镜像分发器。"""

    def __init__(self) -> None:
        try:
            from core.config.loader import get
        except Exception:  # noqa: BLE001
            def get(key: str, default: Any = None) -> Any:  # type: ignore
                return default

        req = str(
            os.environ.get("AVATAR_BACKEND") or get("avatar.backend", "live2d")
        ).strip().lower()
        self.requested = req if req in _VALID_BACKENDS else "live2d"
        if req not in _VALID_BACKENDS:
            logger.warning(f"[avatar] AVATAR_BACKEND={req!r} 不认识，回落 live2d")

        self.profile_id = str(
            os.environ.get("AVATAR_PROFILE") or get("avatar.profile", "") or ""
        ).strip()

        self.registry = AvatarRegistry()
        try:
            self.registry.ensure()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[avatar] registry.ensure 失败(忽略): {type(e).__name__}: {e}")

        self.live2d = Live2DRenderer()
        self.feathertalk = FeatherTalkRenderer(self.registry)
        self.active: AvatarBackend = self.live2d
        self._current_profile: Optional[AvatarProfile] = None
        self._fallback_notice = False
        self.video_port = self._int_env(
            os.environ.get("FEATHERTALK_VIDEO_PORT")
            or get("avatar.feathertalk.video_port", 8099) or 8099
        )
        self._pe_count = 0
        self._pe_at = 0.0

    @staticmethod
    def _int_env(value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 8099

    # ---------------------------------------------------------------- 生命周期
    async def start(self) -> None:
        """幂等启动（由 boot_stage2 调用；内部所有失败都吞掉）。"""
        try:
            self.registry.ensure()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[avatar] registry.ensure 失败(忽略): {type(e).__name__}: {e}")

        if self.requested == "feathertalk":
            target = self._resolve_target("feathertalk", self.profile_id)
            if target is None:
                await self._fallback_to_live2d("no_feathertalk_profile")
            else:
                ok = False
                try:
                    ok = await self.feathertalk.load(target)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"[avatar] feathertalk.load 失败(忽略): {type(e).__name__}: {e}")
                if ok:
                    self.active = self.feathertalk
                    self._current_profile = target
                    logger.info(f"[avatar] backend=feathertalk avatar_id={target.avatar_id}")
                else:
                    reason = self.feathertalk.get_state().get("reason") or "unavailable"
                    await self._fallback_to_live2d(reason)
        else:
            l2 = self._resolve_target("live2d", self.profile_id)
            if l2 is not None:
                try:
                    await self.live2d.load(l2)
                    self._current_profile = l2
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"[avatar] live2d.load 失败(忽略): {type(e).__name__}: {e}")
            self.active = self.live2d
            logger.info(
                f"[avatar] backend=live2d avatar_id={self._current_profile.avatar_id if self._current_profile else ''}"
            )

        try:
            await self.active.start()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[avatar] active.start 失败(忽略): {type(e).__name__}: {e}")
        self._emit_status(trigger="start")

    async def _fallback_to_live2d(self, reason: str) -> None:
        self.active = self.live2d
        self._fallback_notice = True
        self.live2d.degraded_note = f"fallback from feathertalk ({reason})"
        logger.warning(f"[avatar] fallback=live2d reason=feathertalk.{reason or 'service_down'}")
        l2 = self._resolve_target("live2d", None)
        if l2 is not None:
            try:
                await self.live2d.load(l2)
                self._current_profile = l2
            except Exception:  # noqa: BLE001
                pass
        logger.info(f"[avatar] backend=live2d")

    async def stop(self) -> None:
        for backend in (self.feathertalk, self.live2d):
            try:
                await backend.stop()
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------- 统一能力转发
    def push_audio(self, pcm: bytes, sr: int) -> None:
        """★同步、非阻塞，转发 active.push_audio。绝不上抛。"""
        try:
            if pcm and self.active is not None:
                self.active.push_audio(pcm, sr)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[avatar] push_audio 失败(忽略): {type(e).__name__}: {e}")

    async def speak(self, audio: Any = None) -> bool:
        try:
            return bool(await self.active.speak(audio))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[avatar] speak 失败(忽略): {type(e).__name__}: {e}")
            return False

    async def interrupt(self) -> None:
        try:
            await self.active.interrupt()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[avatar] interrupt 失败(忽略): {type(e).__name__}: {e}")
        self._emit_status(trigger="interrupt")

    async def idle(self) -> None:
        try:
            await self.active.idle()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[avatar] idle 失败(忽略): {type(e).__name__}: {e}")
        self._emit_status(trigger="idle")

    # ---------------------------------------------------------- 注册表 / 切换
    def list_profiles(self, enabled_only: bool = True) -> list[dict]:
        try:
            self.registry.ensure()
            return [p.to_wire() for p in self.registry.list(enabled_only=enabled_only)]
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[avatar] list_profiles 失败(忽略): {type(e).__name__}: {e}")
            return []

    def get_current(self) -> dict:
        return self.status_dict()

    async def switch_profile(self, avatar_id: str) -> dict:
        try:
            profile = self.registry.get(str(avatar_id or ""))
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"registry_error:{type(e).__name__}"}
        if profile is None:
            return {"ok": False, "error": "profile_not_found"}
        if not profile.enabled:
            return {"ok": False, "error": "disabled"}
        return await self._perform_switch(profile)

    async def switch_backend(self, backend: str, profile_id: Optional[str] = None) -> dict:
        want = str(backend or "").strip().lower()
        if want not in _VALID_BACKENDS:
            return {"ok": False, "error": "bad_backend"}
        profile = self._resolve_target(want, profile_id or "")
        if profile is None:
            return {"ok": False, "error": "profile_not_found"}
        if not profile.enabled:
            return {"ok": False, "error": "disabled"}
        return await self._perform_switch(profile)

    def _resolve_target(self, backend: str, profile_id: str = "") -> Optional[AvatarProfile]:
        try:
            pid = str(profile_id or "").strip()
            if pid:
                prof = self.registry.get(pid)
                if prof is None:
                    return None  # 显式指定但不存在的 profile → 拒绝（不回退默认）
                return prof if prof.backend == backend else None
            dft = self.registry.default_for(backend)
            return self.registry.get(dft) if dft else None
        except Exception:  # noqa: BLE001
            return None

    async def _perform_switch(self, target: AvatarProfile) -> dict:
        """SPEC §9 切换编排：interrupt → unload → load → health → active → emit。"""
        prev_profile = self._current_profile
        prev_backend = self.active

        # 1) 打断当前（停音频消费 + 停口型）
        try:
            await self.active.interrupt()
        except Exception:  # noqa: BLE001
            pass

        # 3) unload 当前 backend
        try:
            await self.active.unload()
        except Exception:  # noqa: BLE001
            pass

        # 4) load(target)；失败 → 回滚 previous
        target_backend = self._backend_for(target.backend)
        ok = False
        try:
            ok = await target_backend.load(target)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[avatar] switch load 异常: {type(e).__name__}: {e}")
            ok = False

        if not ok:
            rolled_back = await self._rollback(prev_profile)
            logger.warning(f"[avatar] switch failed -> rolled_back={rolled_back}")
            self._emit_status(trigger="switch")
            return {"ok": False, "error": "load_failed", "rolled_back": rolled_back,
                    "current": self.status_dict()}

        # 5) health 通过 → 切换 self.active
        healthy = True
        try:
            h = await target_backend.health()
            healthy = bool(h.get("ok", True))
        except Exception:  # noqa: BLE001
            healthy = False
        if not healthy:
            rolled_back = await self._rollback(prev_profile)
            logger.warning(f"[avatar] switch unhealthy -> rolled_back={rolled_back}")
            self._emit_status(trigger="switch")
            return {"ok": False, "error": "unhealthy", "rolled_back": rolled_back,
                    "current": self.status_dict()}

        self.active = target_backend
        self._current_profile = target
        self._pe_at = 0.0
        logger.info(f"[avatar] switched backend={target.backend} avatar_id={target.avatar_id}")
        # 6) 广播（含 avatar_changed: true）
        self._emit_status(trigger="switch", avatar_changed=True)
        return {"ok": True, "rolled_back": False, "current": self.status_dict()}

    async def _rollback(self, prev_profile: Optional[AvatarProfile]) -> bool:
        if prev_profile is None:
            self.active = self.live2d
            return False
        try:
            backend = self._backend_for(prev_profile.backend)
            ok = await backend.load(prev_profile)
            if ok:
                self.active = backend
                self._current_profile = prev_profile
            return bool(ok)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[avatar] rollback 失败(忽略): {type(e).__name__}: {e}")
            return False

    def _backend_for(self, backend: str) -> AvatarBackend:
        return self.feathertalk if str(backend).strip().lower() == "feathertalk" else self.live2d

    # ---------------------------------------------------------- 状态对外
    def status_dict(self) -> dict[str, Any]:
        try:
            act = self.active
            if act is None:
                out = as_dict(AvatarStatus())
            elif hasattr(act, "get_state"):
                out = dict(act.get_state())
            else:  # pragma: no cover - 兼容旧 implement
                out = as_dict(act.status())
            out["backend"] = getattr(act, "name", out.get("backend", "live2d"))
            out["requested"] = self.requested
            out["video_port"] = self.video_port
            # 下发 capabilities 时带上真实 video_port（前端据此自动拼 MJPEG 帧源，勿硬编码）
            caps = dict(out.get("capabilities") or {})
            caps.setdefault("video_port", self.video_port)
            out["capabilities"] = caps
            # 前端 applyAvatarStatus 期望的字段给出安全默认（取不到也不能缺）
            out.setdefault("display_name", "")
            out.setdefault("unavailable_reason", "")
            out.setdefault("queue_depth", 0)
            out.setdefault("dropped", 0)
            out["profiles_enabled"] = self._profiles_enabled_count()
            if self.active is not self.feathertalk and self.requested == "feathertalk":
                ft = self.feathertalk.get_state()
                out["unavailable_reason"] = ft.get("reason") or "service_down"
            return out
        except Exception as e:  # noqa: BLE001
            return {"backend": self.requested, "available": False,
                    "state": "unavailable", "reason": f"error:{type(e).__name__}",
                    "requested": self.requested, "avatar_id": "", "capabilities": {},
                    "fps": 0, "video_port": self.video_port, "profiles_enabled": 0}

    def _profiles_enabled_count(self) -> int:
        now = time.time()
        if now - self._pe_at > 2.0:
            try:
                self._pe_count = len(self.registry.list(enabled_only=True))
            except Exception:  # noqa: BLE001
                pass
            self._pe_at = now
        return self._pe_count

    def on_event(self, ev_type: str, data: dict[str, Any]) -> None:
        """EventBus → renderer 状态镜像（sync，轻量），并定期对外广播 avatar.status。"""
        try:
            if self.active is not None:
                self.active.on_event(ev_type, data)
            if ev_type in ("tts.speaking", "tts.stopped", "assistant.interrupted"):
                self._emit_status(ev_type)
        except Exception:  # noqa: BLE001
            pass

    def _emit_status(self, trigger: str = "", avatar_changed: bool = False) -> None:
        try:
            from core.events.bus import safe_emit

            safe_emit(AVATAR_STATUS_EVENT, data={
                **self.status_dict(),
                "trigger": trigger,
                "avatar_changed": bool(avatar_changed),
            })
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------- EventBus 订阅任务
    async def run_subscription(self) -> None:
        """由 boot_stage2 作为后台任务拉起：消费 bus queue 派发给 on_event。"""
        try:
            from core.events.bus import get_bus

            bus = get_bus()
            q = bus.subscribe()
            try:
                while True:
                    ev = await q.get()
                    self.on_event(str(ev.get("type", "")), ev.get("data") or {})
            finally:
                bus.unsubscribe(q)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[avatar] 订阅任务退出(忽略): {type(e).__name__}: {e}")


_MAN: Optional[AvatarManager] = None


def get_avatar_renderer() -> AvatarManager:
    """全局单例（只读接口为主；装配失败也继续返回实例）。"""
    global _MAN
    if _MAN is None:
        try:
            _MAN = AvatarManager()
        except Exception as e:  # noqa: BLE001
            logger.error(f"[avatar] manager 装配失败(降级): {type(e).__name__}: {e}")
            raise
    return _MAN


def avatar_snapshot() -> dict[str, Any]:
    """给 gateway/api/status.py 的只读快照（绝不抛异常）。"""
    try:
        return get_avatar_renderer().status_dict()
    except Exception as e:  # noqa: BLE001
        return {"backend": "live2d", "available": False, "state": "unavailable",
                "reason": f"error:{type(e).__name__}", "requested": "live2d"}
