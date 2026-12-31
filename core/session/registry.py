"""Session / Client 模型（Stage 2）— session_id 与 client_id 严格分离。

用户 2026-09-11 决策:
    session_id = 一次真实语音对话
    client_id  = 一个 Gateway/UI 连接
    request_id = 一次具体请求/命令

目标形态（未来）:
    一个 session
    ├── Web UI
    ├── Live2D
    ├── iOS / React Native
    └── 其他 observer

**本阶段不重写 Pipecat 的 session 行为**：音频客户端仍拥有现有 Pipecat Pipeline；
其他 UI 只作为 observer 订阅同一 session。

硬性规则（防止重复 TTS / 重复 LLM / 重复 session）:
    * 一个 session 最多一个 audio 角色客户端（拥有 Pipeline）
    * observer 一律不创建 Pipeline、不触发 ASR/TTS
    * 多 UI 连接不得导致第二个 session —— observer 全部挂到当前活动 session
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from loguru import logger

ClientRole = Literal["audio", "observer"]


@dataclass
class ClientRecord:
    client_id: str
    role: ClientRole
    session_id: Optional[str]
    connected_at: float = field(default_factory=time.time)
    user_agent: str = ""
    kind: str = "generic"          # test_client / web / live2d / ios / ...

    def as_dict(self) -> dict[str, Any]:
        return {
            "client_id": self.client_id,
            "role": self.role,
            "session_id": self.session_id,
            "connected_at": self.connected_at,
            "uptime_s": round(time.time() - self.connected_at, 1),
            "user_agent": self.user_agent,
            "kind": self.kind,
        }


@dataclass
class SessionRecord:
    session_id: str
    started_at: float = field(default_factory=time.time)
    audio_client_id: Optional[str] = None
    ended_at: Optional[float] = None
    turn_count: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "started_at": self.started_at,
            "uptime_s": round((self.ended_at or time.time()) - self.started_at, 1),
            "audio_client_id": self.audio_client_id,
            "turn_count": self.turn_count,
            "ended": self.ended_at is not None,
        }


def new_session_id() -> str:
    return f"sess-{uuid.uuid4().hex[:12]}"


def new_client_id(prefix: str = "cli") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


class SessionRegistry:
    """进程级 session/client 注册表。所有方法都不抛异常（失败即降级）。"""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionRecord] = {}
        self._clients: dict[str, ClientRecord] = {}
        self._active_session_id: Optional[str] = None

    # ------------------------------------------------------------------ session
    @property
    def active_session_id(self) -> Optional[str]:
        return self._active_session_id

    def begin_session(self, *, audio_client_id: Optional[str] = None) -> str:
        """开启一次真实语音对话。已有活动 session 时**复用**（绝不重复建）。"""
        if self._active_session_id and self._active_session_id in self._sessions:
            rec = self._sessions[self._active_session_id]
            if rec.ended_at is None:
                if audio_client_id and not rec.audio_client_id:
                    rec.audio_client_id = audio_client_id
                return rec.session_id
        sid = new_session_id()
        self._sessions[sid] = SessionRecord(session_id=sid, audio_client_id=audio_client_id)
        self._active_session_id = sid
        logger.info(f"SESSION: started {sid} audio_client={audio_client_id}")
        return sid

    def end_session(self, session_id: Optional[str] = None) -> Optional[str]:
        sid = session_id or self._active_session_id
        if not sid:
            return None
        rec = self._sessions.get(sid)
        if rec is None:
            return None
        rec.ended_at = time.time()
        if self._active_session_id == sid:
            self._active_session_id = None
        # 该 session 的所有 client 解绑
        for c in self._clients.values():
            if c.session_id == sid:
                c.session_id = None
        logger.info(f"SESSION: ended {sid}")
        return sid

    def get_session(self, session_id: str) -> Optional[SessionRecord]:
        return self._sessions.get(session_id)

    def bump_turn(self, session_id: Optional[str] = None) -> None:
        sid = session_id or self._active_session_id
        rec = self._sessions.get(sid) if sid else None
        if rec is not None:
            rec.turn_count += 1

    # ------------------------------------------------------------------ client
    def register_client(
        self,
        *,
        client_id: str,
        role: ClientRole = "observer",
        kind: str = "generic",
        user_agent: str = "",
    ) -> ClientRecord:
        """注册一个连接。

        安全规则：role="audio" 但 session 已有 audio 客户端时，**降级为 observer**
        （防止第二个 Pipeline / 重复 TTS / 重复 LLM）。
        """
        sid = self.begin_session(audio_client_id=client_id if role == "audio" else None)
        rec_sess = self._sessions.get(sid)

        effective_role: ClientRole = role
        if role == "audio" and rec_sess is not None and rec_sess.audio_client_id not in (None, client_id):
            logger.warning(
                f"SESSION: audio client already exists "
                f"({rec_sess.audio_client_id}); {client_id} downgraded to observer"
            )
            effective_role = "observer"

        rec = ClientRecord(
            client_id=client_id,
            role=effective_role,
            session_id=sid,
            user_agent=user_agent,
            kind=kind,
        )
        self._clients[client_id] = rec
        logger.info(
            f"SESSION: client {client_id} registered role={effective_role} "
            f"session={sid} kind={kind} (clients={len(self._clients)})"
        )
        return rec

    def unregister_client(self, client_id: str) -> Optional[ClientRecord]:
        rec = self._clients.pop(client_id, None)
        if rec:
            logger.info(
                f"SESSION: client {client_id} removed (clients={len(self._clients)})"
            )
        return rec

    def get_client(self, client_id: str) -> Optional[ClientRecord]:
        return self._clients.get(client_id)

    def clients(self, *, session_id: Optional[str] = None) -> list[ClientRecord]:
        vals = list(self._clients.values())
        if session_id is not None:
            vals = [c for c in vals if c.session_id == session_id]
        return vals

    # ------------------------------------------------------------------ 视图
    def snapshot(self) -> dict[str, Any]:
        sid = self._active_session_id
        rec = self._sessions.get(sid) if sid else None
        obs = [c for c in self._clients.values() if c.role == "observer"]
        aud = [c for c in self._clients.values() if c.role == "audio"]
        return {
            "active_session_id": sid,
            "session": rec.as_dict() if rec else None,
            "clients_total": len(self._clients),
            "observers": len(obs),
            "audio_clients": len(aud),
            "clients": [c.as_dict() for c in self._clients.values()],
            "sessions_total": len(self._sessions),
        }


_REG: Optional[SessionRegistry] = None


def get_registry() -> SessionRegistry:
    global _REG
    if _REG is None:
        _REG = SessionRegistry()
    return _REG
