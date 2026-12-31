"""Stage 2 引导胶水 —— 让对生产文件(voice_agent_stage2.py)的改动最小化。

设计意图:
    把「装配 EventBus / observer / TTS 观察器 / Gateway router」的全部逻辑
    收在本文件里，生产主文件只需加 **3 处一行调用**：
        1) observers=[core_observers()]              # PipelineWorker 构造
        2) safe_emit(SESSION_STARTED/ENDED, ...)     # 连接/断开回调
        3) await boot_stage2(app)                    # lifespan 启动钩子

    这样既满足「双轨旁路观察」，又把对已验证代码的侵入降到最低。

双轨保证（用户 2026-09-11）:
    现有生产路径原样继续运行 —— 本文件任何失败都只记日志，不影响语音链路。
"""
from __future__ import annotations

import asyncio
import os
from typing import Any, Optional

from loguru import logger

_BOOTED = False
_WATCHER: Optional[Any] = None
_FRAME_TRACE: Optional[Any] = None
_AVATAR_TASK: Optional[Any] = None


def frame_trace_stats() -> Optional[dict]:
    """Stage 5.1 诊断用：返回帧普查直方图（未启用时 None）。"""
    return _FRAME_TRACE.stats() if _FRAME_TRACE is not None else None


def core_observers() -> list:
    """返回要挂给 PipelineWorker 的 observer 列表。

    失败时返回**空列表** —— 保证 pipeline 照常建立（事件功能降级，语音不受影响）。
    """
    global _FRAME_TRACE
    result: list = []
    try:
        from core.events.observer import get_observer, pipecat_available

        if not pipecat_available():
            logger.warning("BOOTSTRAP: pipecat 不可用，跳过事件 observer")
            return []
        result.append(get_observer())
    except Exception as e:  # noqa: BLE001
        logger.warning(f"BOOTSTRAP: core_observers 失败(降级为空): {type(e).__name__}: {e}")
        return []

    # --- Stage 5.1 诊断仪器：帧普查（仅当 VOICE_FRAME_TRACE 环境变量设置时挂载）---
    #     只读、不改变时序；未设置环境变量时完全不实例化（生产默认不启用）。
    try:
        from core.events.frame_trace import FrameTraceObserver, trace_path_from_env

        path = trace_path_from_env()
        if path:
            _FRAME_TRACE = FrameTraceObserver(path)
            result.append(_FRAME_TRACE)
            logger.info(f"BOOTSTRAP: VOICE_FRAME_TRACE 已启用 → {path}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"BOOTSTRAP: frame trace 不可用(忽略): {type(e).__name__}: {e}")

    return result


async def boot_stage2(app: Any = None) -> dict[str, Any]:
    """进程启动钩子（幂等）。

    做三件事，全部包在 try/except 里:
        1. 启动 TTS 生命周期观察器（只读轮询 supervisor 状态 → tts.* 事件）
        2. 挂载只读 WebSocket Gateway router
        3. 广播 system.ready
    """
    global _BOOTED, _WATCHER
    result: dict[str, Any] = {"gateway": False, "watcher": False, "errors": []}

    if _BOOTED:
        result["already_booted"] = True
        return result

    # --- 1. TTS 生命周期观察器 -------------------------------------------
    try:
        if os.environ.get("CORE_TTS_WATCHER_ENABLED", "1").strip().lower() not in (
            "0", "false", "no", "off"
        ):
            import asyncio

            from core.gpu_manager.facade import TtsLifecycleWatcher

            _WATCHER = TtsLifecycleWatcher()
            _WATCHER.start()
            result["watcher"] = True
            logger.info("BOOTSTRAP: TtsLifecycleWatcher 已启动")
    except Exception as e:  # noqa: BLE001
        result["errors"].append(f"watcher: {type(e).__name__}: {e}")
        logger.warning(f"BOOTSTRAP: TtsLifecycleWatcher 启动失败(忽略): {type(e).__name__}: {e}")

    # --- 2. 只读 WebSocket Gateway ---------------------------------------
    try:
        if app is not None:
            from gateway.websocket.server import build_gateway_router

            router = build_gateway_router()
            if router is not None:
                app.include_router(router)
                result["gateway"] = True
                logger.info("BOOTSTRAP: Gateway router 已挂载")
    except Exception as e:  # noqa: BLE001
        result["errors"].append(f"gateway: {type(e).__name__}: {e}")
        logger.warning(f"BOOTSTRAP: Gateway 挂载失败(忽略): {type(e).__name__}: {e}")

    # --- 2.5. Avatar 抽象层（FeatherTalk Stage1，默认 live2d；失败不影响语音）---
    try:
        from avatar.manager import get_avatar_renderer

        man = get_avatar_renderer()
        await man.start()                      # 日志 [avatar] backend=… / fallback=…
        _AVATAR_TASK = asyncio.create_task(man.run_subscription())
        result["avatar"] = man.status_dict().get("backend")
        logger.info(f"BOOTSTRAP: AvatarManager 已启动 backend={result['avatar']}")
    except Exception as e:  # noqa: BLE001
        result["errors"].append(f"avatar: {type(e).__name__}: {e}")
        logger.warning(f"BOOTSTRAP: AvatarManager 启动失败(降级, 忽略): {type(e).__name__}: {e}")

    # --- 3. 广播 system.ready -------------------------------------------
    try:
        from core.events.bus import safe_emit
        from core.events.protocol import EventType

        safe_emit(EventType.SYSTEM_READY, data={
            "component": "core",
            "gateway": result["gateway"],
            "watcher": result["watcher"],
            "pid": os.getpid(),
        })
    except Exception as e:  # noqa: BLE001
        result["errors"].append(f"ready: {type(e).__name__}: {e}")

    _BOOTED = True
    logger.info(f"BOOTSTRAP: Stage2 完成 {result}")
    return result


async def shutdown_stage2() -> None:
    global _WATCHER, _AVATAR_TASK
    if _AVATAR_TASK is not None:
        _AVATAR_TASK.cancel()
        _AVATAR_TASK = None
    try:
        from avatar.manager import get_avatar_renderer

        await get_avatar_renderer().stop()
    except Exception as e:  # noqa: BLE001
        logger.debug(f"BOOTSTRAP: avatar stop: {type(e).__name__}: {e}")
    try:
        if _WATCHER is not None:
            await _WATCHER.stop()
            _WATCHER = None
    except Exception as e:  # noqa: BLE001
        logger.debug(f"BOOTSTRAP: watcher stop: {e}")


# ------------------------------------------------- 连接/断开 → session 事件
def emit_session_event(kind: str, client: Any = None) -> None:
    """在 transport 的 on_client_connected / on_client_disconnected 里调用。

    绝不抛异常；session_id 由 SessionRegistry 维护
    （**session ≠ client connection**，用户 2026-09-11 决策）。
    """
    try:
        from core.events.bus import safe_emit
        from core.events.protocol import EventType
        from core.session.registry import get_registry

        reg = get_registry()
        if kind == "connected":
            sid = reg.begin_session()
            safe_emit(EventType.SESSION_STARTED, session_id=sid, data={
                "source": "pipecat_transport", "client": str(client)[:120],
            })
        else:
            sid = reg.active_session_id
            reg.end_session(sid)
            safe_emit(EventType.SESSION_ENDED, session_id=sid, data={
                "source": "pipecat_transport", "client": str(client)[:120],
            })
    except Exception as e:  # noqa: BLE001
        logger.debug(f"BOOTSTRAP: emit_session_event({kind}) 忽略: {type(e).__name__}: {e}")


def emit_state_change(old: str, new: str, reason: str = "") -> None:
    """广播三态变化（由 voice_state_machine._set_state 调用）。

    签名 = (old, new, reason)，与状态机调用点一致。
    绝不抛异常；失败静默。
    """
    try:
        from core.events.bus import safe_emit
        from core.events.protocol import EventType
        from core.session.registry import get_registry

        m = {
            "ACTIVE": EventType.STATE_ACTIVE,
            "WARM_IDLE": EventType.STATE_WARM_IDLE,
            "IDLE": EventType.STATE_IDLE,
        }
        t = m.get(str(new).upper())
        if t:
            safe_emit(
                t,
                session_id=get_registry().active_session_id,
                data={"from": str(old), "to": str(new), "reason": reason},
            )
    except Exception:  # noqa: BLE001
        pass


def emit_kws_native(native: dict[str, Any]) -> None:
    """把 voice-kws 的**原生**事件翻译成 v1 envelope 并广播（唤醒路径用）。

    只翻译、不改写 —— 唤醒处理逻辑完全不动。
    """
    try:
        from core.events.bus import safe_emit
        from core.session.registry import get_registry
        from gateway.adapters.kws_adapter import translate_native

        env = translate_native(native, session_id=get_registry().active_session_id)
        if env:
            safe_emit(env["type"], session_id=env.get("session_id"),
                      data=env.get("data") or {}, timestamp=env.get("timestamp"))
    except Exception:  # noqa: BLE001
        pass
