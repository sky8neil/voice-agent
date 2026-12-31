"""avatar 控制面 HTTP API（SPEC §11）。

仿 core/gpu_manager/control_api.py 的 build_router() 形态，在 voice_agent_stage2.py
的 __main__ 里 `app.include_router(build_avatar_router(get_avatar_renderer))`。

    GET  /avatar/profiles   列出 profiles + current
    GET  /avatar/current    当前状态（= status_dict()）
    POST /avatar/switch     {avatar_id} 或 {backend, profile_id}
    GET  /avatar/health     聚合 active.health()

约束：仅 loopback 可访问；所有 handler 内部 try/except，返回 {ok:false,error} 而非 500。
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from loguru import logger

_LOOPBACK = {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"}


def _client_host(request: Request) -> str:
    try:
        return (request.client.host if request.client else "") or ""
    except Exception:  # noqa: BLE001
        return ""


def _deny(reason: str, host: str) -> JSONResponse:
    logger.warning(f"AVATAR_API: DENIED {reason} client={host!r}")
    return JSONResponse({"ok": False, "error": reason, "client": host}, status_code=403)


def _err(exc: Exception) -> JSONResponse:
    logger.warning(f"AVATAR_API: handler error (ignored): {type(exc).__name__}: {exc}")
    return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status_code=200)


def build_avatar_router(get_renderer: Callable[[], Any]) -> Optional[APIRouter]:
    """构建 avatar 控制路由（失败返回 None；不影响 Core 启动）。"""
    router = APIRouter(prefix="/avatar", tags=["avatar"])

    def _guard(request: Request):
        host = _client_host(request)
        if host not in _LOOPBACK:
            return _deny("loopback only", host)
        return None

    @router.get("/profiles")
    async def profiles(request: Request):
        g = _guard(request)
        if g:
            return g
        try:
            mgr = get_renderer()
            return {"ok": True, "data": {
                "profiles": mgr.list_profiles(enabled_only=True),
                "current": mgr.get_current(),
            }}
        except Exception as e:  # noqa: BLE001
            return _err(e)

    @router.get("/current")
    async def current(request: Request):
        g = _guard(request)
        if g:
            return g
        try:
            return {"ok": True, "current": get_renderer().get_current()}
        except Exception as e:  # noqa: BLE001
            return _err(e)

    @router.post("/switch")
    async def switch(request: Request):
        g = _guard(request)
        if g:
            return g
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            body = {}
        try:
            mgr = get_renderer()
            avatar_id = str(body.get("avatar_id") or "").strip()
            backend = str(body.get("backend") or "").strip()
            profile_id = str(body.get("profile_id") or "").strip()
            if avatar_id:
                result = await mgr.switch_profile(avatar_id)
            elif backend:
                result = await mgr.switch_backend(backend, profile_id or None)
            else:
                return {"ok": False, "error": "missing avatar_id or backend",
                        "rolled_back": False, "current": mgr.get_current()}
            result = dict(result or {})
            result.setdefault("current", mgr.get_current())
            return result
        except Exception as e:  # noqa: BLE001
            return _err(e)

    @router.get("/health")
    async def health(request: Request):
        g = _guard(request)
        if g:
            return g
        try:
            mgr = get_renderer()
            active = getattr(mgr, "active", None)
            data = await active.health() if active is not None else {"ok": False}
            return {"ok": True, "health": data, "current": mgr.get_current()}
        except Exception as e:  # noqa: BLE001
            return _err(e)

    logger.info("AVATAR_API: routes registered at /avatar/{profiles,current,switch,health} (loopback only)")
    return router
