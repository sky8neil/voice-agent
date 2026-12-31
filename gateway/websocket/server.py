"""只读 WebSocket Gateway（Stage 2）。

角色与边界（用户 2026-09-11 决策）:
    * 复用当前 :8000 进程，但代码边界独立（gateway/ ≠ core/ ≠ services/）
    * WS 客户端**一律是 observer**（绝不创建 Pipecat Pipeline / 不触发 ASR/TTS/LLM）
    * 只通过 Core 公开接口 + EventBus 工作
    * Stage 2 只开放安全只读命令: command.get_status / command.ping
    * command.wake / interrupt / end_session 等**明确拒绝**

双轨保证:
    订阅者用独立有界队列；EventBus/Gateway 整体故障时
    只吞异常 + 打日志，对音频链路零影响。

挂载方式与既有 gpu_worker_control.build_router 完全一致:
    app.include_router(build_gateway_router())
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from loguru import logger

from core.events.bus import get_bus
from core.events.protocol import EventType, make_event
from core.session.registry import get_registry, new_client_id
from gateway.api.status import build_status
from gateway.protocol.envelope import (
    RESERVED_COMMANDS,
    SAFE_COMMANDS,
    dumps,
    loads,
    make_reply,
)

WS_PATH = os.environ.get("GATEWAY_WS_PATH", "/gateway/ws")
HEALTH_PATH = os.environ.get("GATEWAY_HEALTH_PATH", "/gateway/health")
# Stage 4: 只读状态快照 HTTP 出口（供 voicectl / 运维工具用，**不注册 WS 客户端**）
STATUS_PATH = os.environ.get("GATEWAY_STATUS_PATH", "/gateway/status")
OUT_QUEUE_MAX = 256
DEFAULT_KIND = "generic"


def _enabled() -> bool:
    return os.environ.get("GATEWAY_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


class GatewayRouter:
    """把 Core EventBus 暴露为只读 WebSocket 事件流。"""

    def __init__(self) -> None:
        self.clients: dict[str, dict[str, Any]] = {}
        self.pings = 0

    # ------------------------------------------------------------ 连接生命周期
    async def _on_connect(self, ws: WebSocket) -> tuple[str, str, asyncio.Queue]:
        await ws.accept()
        # 查询参数仅供 UI 自报身份；role **强制 observer**
        qp = ws.query_params
        kind = qp.get("kind") or DEFAULT_KIND
        ua = (ws.headers.get("user-agent") or "")[:120]
        requested_role = qp.get("role") or "observer"
        if requested_role != "observer":
            logger.warning(
                f"GATEWAY: client requested role={requested_role!r} -> forced observer "
                f"(WS gateway never creates pipelines)"
            )
        client_id = new_client_id("obs" if kind != "audio" else "aud")

        reg = get_registry()
        reg.register_client(client_id=client_id, role="observer", kind=kind, user_agent=ua)
        bus = get_bus()
        q = bus.subscribe()
        self.clients[client_id] = {
            "queue": q, "kind": kind, "connected_at": time.time(),
            "sent": 0, "recv": 0, "last_error": "",
        }

        # 新客户端补发一次当前数字人快照（经 EventBus，client_id 标记定向于本连接）。
        # 这样页面无需任何 URL 参数/额外请求即可选对 backend 与 MJPEG 帧源。
        try:
            from avatar.manager import avatar_snapshot

            snapshot = avatar_snapshot()
            if isinstance(snapshot, dict):
                bus.emit_now(
                    EventType.AVATAR_STATUS,
                    data=snapshot,
                    session_id=reg.active_session_id,
                    client_id=client_id,
                )
        except Exception as e:  # noqa: BLE001 — 快照失败绝不影响连接
            logger.debug(f"GATEWAY: avatar snapshot emit skipped: {type(e).__name__}: {e}")

        # 首帧：握手 + 当前状态快照（UI 无需再发 get_status 即可初始化）
        hello = make_event(
            EventType.SYSTEM_READY,
            data={
                "gateway": "stage2-readonly",
                "ws_path": WS_PATH,
                "role": "observer",
                "kind": kind,
                "capabilities": {
                    "events": True,
                    "commands": sorted(SAFE_COMMANDS),
                    "reserved_commands": sorted(RESERVED_COMMANDS),
                },
                "status": build_status(),
            },
            session_id=reg.active_session_id,
            client_id=client_id,
        )
        await ws.send_text(dumps(hello))

        # 向全体广播「有新观察者」（老客户端能感知 UI 数量变化）
        bus.emit_now(
            EventType.CLIENT_CONNECTED,
            data={"client_id": client_id, "role": "observer", "kind": kind,
                  "observers_total": bus.subscriber_count},
            session_id=reg.active_session_id,
        )
        logger.info(f"GATEWAY: observer connected {client_id} kind={kind} (clients={len(self.clients)})")
        return client_id, kind, q

    async def _cleanup(self, client_id: str) -> None:
        info = self.clients.pop(client_id, None)
        bus = get_bus()
        if info:
            try:
                bus.unsubscribe(info["queue"])
            except Exception:  # noqa: BLE001
                pass
        try:
            get_registry().unregister_client(client_id)
        except Exception:  # noqa: BLE001
            pass
        try:
            bus.emit_now(
                EventType.CLIENT_DISCONNECTED,
                data={"client_id": client_id, "observers_total": bus.subscriber_count},
                session_id=get_registry().active_session_id,
            )
        except Exception:  # noqa: BLE001
            pass
        logger.info(f"GATEWAY: observer disconnected {client_id} (clients={len(self.clients)})")

    # ------------------------------------------------------------ 主循环
    async def _pump(self, ws: WebSocket, client_id: str, q: asyncio.Queue) -> None:
        """EventBus -> WebSocket。"""
        while True:
            ev = await q.get()
            await ws.send_text(dumps(ev))
            info = self.clients.get(client_id)
            if info:
                info["sent"] += 1

    async def _reader(self, ws: WebSocket, client_id: str) -> None:
        """WebSocket -> 命令处理（Stage 2 只读）。"""
        while True:
            raw = await ws.receive_text()
            info = self.clients.get(client_id)
            if info:
                info["recv"] += 1
            msg = loads(raw)
            if msg is None:
                await ws.send_text(dumps(make_reply(
                    request_id=None, ok=False, error="malformed json",
                    client_id=client_id)))
                continue
            await self._handle_command(ws, client_id, msg)

    async def _handle_command(self, ws: WebSocket, client_id: str, msg: dict) -> None:
        mtype = str(msg.get("type") or "")
        rid = msg.get("request_id")
        reg = get_registry()
        sid = reg.active_session_id

        if mtype == "command.ping":
            self.pings += 1
            await ws.send_text(dumps(make_reply(
                request_id=rid, ok=True,
                data={"pong": True, "server_time": time.time()},
                session_id=sid, client_id=client_id)))
            return

        if mtype == "command.get_status":
            await ws.send_text(dumps(make_reply(
                request_id=rid, ok=True, data=build_status(),
                session_id=sid, client_id=client_id)))
            return

        if mtype in RESERVED_COMMANDS:
            logger.warning(f"GATEWAY: {client_id} 请求未开放命令 {mtype} -> 拒绝")
            await ws.send_text(dumps(make_reply(
                request_id=rid, ok=False,
                error=f"{mtype} not enabled in stage 2 (read-only gateway)",
                session_id=sid, client_id=client_id)))
            return

        await ws.send_text(dumps(make_reply(
            request_id=rid, ok=False, error=f"unknown command: {mtype!r}",
            session_id=sid, client_id=client_id)))

    async def endpoint(self, ws: WebSocket) -> None:
        client_id = "unknown"
        try:
            client_id, _kind, q = await self._on_connect(ws)
            pump = asyncio.create_task(self._pump(ws, client_id, q), name=f"gw-pump-{client_id}")
            reader = asyncio.create_task(self._reader(ws, client_id), name=f"gw-recv-{client_id}")
            done, pending = await asyncio.wait(
                {pump, reader}, return_when=asyncio.FIRST_COMPLETED
            )
            for t in pending:
                t.cancel()
            for t in done | pending:
                try:
                    t.exception()
                except Exception:  # noqa: BLE001
                    pass
        except WebSocketDisconnect:
            logger.debug(f"GATEWAY: {client_id} disconnect (client initiated)")
        except Exception as e:  # noqa: BLE001 — 单个客户端异常绝不影响 Core
            logger.warning(f"GATEWAY: client {client_id} session error (isolated): {type(e).__name__}: {e}")
        finally:
            await self._cleanup(client_id)


_ROUTER_INSTANCE: Optional[GatewayRouter] = None


def get_gateway() -> GatewayRouter:
    global _ROUTER_INSTANCE
    if _ROUTER_INSTANCE is None:
        _ROUTER_INSTANCE = GatewayRouter()
    return _ROUTER_INSTANCE


def build_gateway_router() -> Optional[APIRouter]:
    """构造 FastAPI router（与 gpu_worker_control.build_router 同款风格）。"""
    if not _enabled():
        logger.info("GATEWAY: disabled by GATEWAY_ENABLED=0")
        return None
    gw = get_gateway()
    r = APIRouter()

    @r.websocket(WS_PATH)
    async def _ws(websocket: WebSocket):  # noqa: ANN202
        await gw.endpoint(websocket)

    @r.get(HEALTH_PATH)
    async def _health():  # noqa: ANN202
        bus = get_bus()
        return {
            "ok": True,
            "gateway": "stage2-readonly",
            "ws_path": WS_PATH,
            "clients": len(gw.clients),
            "eventbus": bus.stats,
            "pings": gw.pings,
        }

    @r.get(STATUS_PATH)
    async def _status():  # noqa: ANN202
        """Stage 4: 只读全量状态快照（与 WS 首帧同一份 build_status()）。

        边界:
          · **纯 HTTP GET，不注册任何 WS 客户端**（运维查询不污染 session/client 计数）
          · 只读，无副作用；build_status() 内部已保证「绝不抛异常」
          · 供 voicectl status / doctor 使用
        """
        try:
            st = build_status()
        except Exception as e:  # noqa: BLE001 — 双轨：查询失败也绝不影响语音链路
            logger.warning(f"GATEWAY: status build failed: {type(e).__name__}: {e}")
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        return {"ok": True, **st}

    logger.info(f"GATEWAY: router built (ws={WS_PATH} health={HEALTH_PATH} status={STATUS_PATH})")
    return r
