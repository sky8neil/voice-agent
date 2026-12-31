"""Hermes 会话 id 映射（JSON 持久化，原子写，永不抛异常）。

只存「语音侧 → Hermes session id」的映射，供 `X-Hermes-Session-Id` 使用。
**不读写 Hermes state.db**，也不在项目侧重建记忆/人格。

策略：
  · `per_user`（默认）：用稳定的 `identity`（= Hermes user/sky）作为 key，
    跨连接、跨进程重启复用同一 Hermes 会话（避免每句话新建 session）。
  · `per_connection`：按 `voice_session_id` 一一映射。

并发：简单 `threading.Lock`；文件损坏/不存在 → 重建并继续，绝不抛异常。
写盘：先写 `.tmp` 再 `os.replace`，保证原子。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict

from loguru import logger


class HermesSessionMap:
    """voice_session_id → hermes_session_id 的线程安全 JSON 映射。"""

    def __init__(self, path: str, *, strategy: str = "per_user",
                 identity: str = "sky"):
        self._path = Path(path)
        self._strategy = strategy if strategy in ("per_user", "per_connection") else "per_user"
        self._identity = identity or "sky"
        self._lock = threading.Lock()
        self._map: Dict[str, str] = {}
        self.load()

    # ------------------------------------------------------------------ 内部
    def _key(self, voice_session_id: str) -> str:
        if self._strategy == "per_user":
            return f"user:{self._identity}"
        return f"conn:{voice_session_id}"

    @staticmethod
    def _new_id() -> str:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return f"voice_{ts}_{os.urandom(3).hex()}"

    def _save_locked(self) -> None:
        payload = {
            "version": 1,
            "strategy": self._strategy,
            "identity": self._identity,
            "map": self._map,
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(str(tmp), str(self._path))
        except Exception as e:  # noqa: BLE001 — 落盘失败绝不影响语音
            logger.warning(
                f"HERMES_SESSION_MAP: save failed (ignored): {type(e).__name__}: {e}"
            )

    # ------------------------------------------------------------------ 公共
    def get_or_create(self, voice_session_id: str) -> str:
        with self._lock:
            key = self._key(voice_session_id)
            sid = self._map.get(key)
            if sid:
                return sid
            sid = self._new_id()
            self._map[key] = sid
            self._save_locked()
            return sid

    def set(self, voice_session_id: str, hermes_session_id: str) -> None:
        with self._lock:
            self._map[self._key(voice_session_id)] = str(hermes_session_id)
            self._save_locked()

    def load(self) -> None:
        with self._lock:
            self._map = {}
            try:
                if not self._path.is_file():
                    return
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    inner = raw.get("map", raw)
                    if isinstance(inner, dict):
                        self._map = {str(k): str(v) for k, v in inner.items()}
            except Exception as e:  # noqa: BLE001 — 损坏文件重建即可
                logger.warning(
                    f"HERMES_SESSION_MAP: 文件损坏/不可解析，已重建: "
                    f"{type(e).__name__}: {e}"
                )
                self._map = {}
                self._save_locked()

    def as_dict(self) -> dict:
        with self._lock:
            return dict(self._map)
