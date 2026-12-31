"""
gpu_worker_control.py — Stage 4B: controller 自身暴露的 **localhost-only** GPU worker 控制入口

为什么必须由 controller 自己提供（Stage 4B 实测结论）:
  跨进程 stop 会与 controller 的 auto_recover 互相打架 -> stop 永远失败。
  DEEP_SLEEP 的 stop/start 必须由 controller 作为**唯一决策者**发起。

安全边界（本入口的设计红线）:
  · 仅接受 **loopback** 客户端（127.0.0.1 / ::1）—— 逐请求校验 request.client.host
  · 默认**关闭**，需显式 GPU_SUPERVISOR_CONTROL_API=1 才注册
  · 只操作 supervisor 白名单内的 worker（ASR 在 4B 阶段仍被拒绝）
  · 不写文件、不执行任意命令；命令只来自 .env 的 *_LAUNCH_CMD
  · 所有调用都写入日志（含客户端 IP、动作、结果）
  · Stage 3.1: start/stop **一律经 GpuManagerFacade**（TTS 生命周期唯一入口），
    本路由不再直接调用 supervisor，避免形成第二条控制路径

路由:
  GET  /control/gpu-worker/health
  GET  /control/gpu-worker/status
  POST /control/gpu-worker/start/{key}
  POST /control/gpu-worker/stop/{key}
  GET  /control/gpu-worker/policy          （策略查看）
  POST /control/gpu-worker/policy          （策略内存态热切换，不写文件）
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from loguru import logger

_LOOPBACK = {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"}


def _envb(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _client_host(request: Request) -> str:
    try:
        return (request.client.host if request.client else "") or ""
    except Exception:  # noqa: BLE001
        return ""


def _deny(reason: str, host: str, code: int = 403) -> JSONResponse:
    logger.warning(f"GPU_CONTROL: DENIED {reason} client={host!r}")
    return JSONResponse({"ok": False, "error": reason, "client": host}, status_code=code)


def build_router(get_sup: Callable[[], Any]) -> Optional[APIRouter]:
    """构建控制路由。未启用时返回 None。"""
    if not _envb("GPU_SUPERVISOR_CONTROL_API", False):
        logger.info("GPU_CONTROL: disabled (GPU_SUPERVISOR_CONTROL_API != 1)")
        return None

    router = APIRouter(prefix="/control/gpu-worker", tags=["gpu-worker"])

    def _guard(request: Request):
        host = _client_host(request)
        if host not in _LOOPBACK:
            return _deny("loopback only", host)
        return None

    def _sup_or_503():
        sup = get_sup()
        if sup is None:
            return None, JSONResponse(
                {"ok": False, "error": "supervisor not configured"}, status_code=503
            )
        return sup, None

    def _facade_or_error():
        """Stage 3.1: 控制面统一走 GpuManagerFacade（唯一入口）。"""
        sup, err = _sup_or_503()
        if err:
            return None, err
        try:
            from core.gpu_manager.facade import GpuManagerFacade

            return GpuManagerFacade(sup), None
        except Exception as e:  # noqa: BLE001
            logger.error(f"GPU_CONTROL: facade unavailable: {type(e).__name__}: {e}")
            return None, JSONResponse(
                {"ok": False, "error": f"facade unavailable: {type(e).__name__}"},
                status_code=503,
            )

    @router.get("/health")
    async def health(request: Request):
        g = _guard(request)
        if g:
            return g
        sup, err = _sup_or_503()
        if err:
            return err
        st = sup.get_status()
        return {"ok": True, "service": "orchestrator",
                "control_enabled": st.get("control_enabled"),
                "control_allow": st.get("control_allow"),
                "auto_recover": st.get("auto_recover"),
                "adopted": st.get("adopted")}

    @router.get("/status")
    async def status(request: Request):
        g = _guard(request)
        if g:
            return g
        sup, err = _sup_or_503()
        if err:
            return err
        return {"ok": True, "ts": time.time(), "state": sup.get_status()}

    @router.post("/start/{key}")
    async def start(key: str, request: Request):
        g = _guard(request)
        if g:
            return g
        gm, err = _facade_or_error()
        if err:
            return err
        host = _client_host(request)
        logger.warning(f"GPU_CONTROL: START {key} requested by {host}")
        try:
            r = await gm.start_worker(key, reason=f"control_api:{host}", probe_first=True)
        except Exception as e:  # noqa: BLE001
            logger.error(f"GPU_CONTROL: start {key} raised {type(e).__name__}: {e}")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
        logger.warning(f"GPU_CONTROL: START {key} -> ok={r.get('ok')} state={r.get('state')}")
        return {"ok": bool(r.get("ok")), "action": "start", "worker": key, "result": r,
                "state": gm.get_status()}

    @router.post("/stop/{key}")
    async def stop(key: str, request: Request):
        g = _guard(request)
        if g:
            return g
        gm, err = _facade_or_error()
        if err:
            return err
        host = _client_host(request)
        logger.warning(f"GPU_CONTROL: STOP {key} requested by {host}")
        try:
            r = await gm.stop_worker(key, reason=f"control_api:{host}")
        except Exception as e:  # noqa: BLE001
            logger.error(f"GPU_CONTROL: stop {key} raised {type(e).__name__}: {e}")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
        logger.warning(f"GPU_CONTROL: STOP {key} -> ok={r.get('ok')} state={r.get('state')}")
        return {"ok": bool(r.get("ok")), "action": "stop", "worker": key, "result": r,
                "state": gm.get_status()}

    # ------------------------------------------------ R5: 策略查看 / 热切换
    @router.get("/policy")
    async def get_policy(request: Request):
        g = _guard(request)
        if g:
            return g
        sup, err = _sup_or_503()
        if err:
            return err
        try:
            sup.refresh_policy()  # 顺带让文件改动即时可见（真正生效仍由 tick 负责）
        except Exception as e:  # noqa: BLE001
            logger.warning(f"GPU_CONTROL: policy refresh on GET failed (ignored): {e}")
        snap = sup.policy_snapshot()
        return {"ok": True, "policy": snap.get("policy"), "source": snap.get("source")}

    @router.post("/policy")
    async def set_policy(request: Request):
        g = _guard(request)
        if g:
            return g
        sup, err = _sup_or_503()
        if err:
            return err
        host = _client_host(request)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": "invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "body must be a JSON object"},
                                status_code=400)
        # 校验先行：非法 key/值 -> 400，且**不改变任何状态**
        try:
            sup.normalize_policy(body)
        except ValueError as e:
            logger.warning(f"GPU_CONTROL: POLICY rejected by {host}: {e}")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        try:
            snap = sup.apply_policy(body, source="api")
        except ValueError as e:  # 理论上已被上面的校验拦住；保险
            logger.warning(f"GPU_CONTROL: POLICY rejected by {host}: {e}")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        except Exception as e:  # noqa: BLE001
            logger.error(f"GPU_CONTROL: policy apply raised {type(e).__name__}: {e}")
            return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"},
                                status_code=500)
        logger.warning(f"GPU_CONTROL: POLICY applied by {host}: {body} -> "
                       f"{(snap or {}).get('policy')}")
        return {"ok": True, "applied": body, "policy": snap.get("policy"),
                "source": snap.get("source"), "client": host}

    logger.info("GPU_CONTROL: localhost-only control API registered "
                "at /control/gpu-worker/{health,status,start/{key},stop/{key},policy}")
    return router
