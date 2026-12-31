"""FeatherTalkRenderer —— 真实 backend（SPEC §8）。

职责:
    · 从 avatar.registry 取指定/默认 feathertalk profile
    · load(profile)  → POST {endpoint}/load（registry.bind 生成的 profile spec）
    · push_audio(pcm, sr) **同步、非阻塞**入 deque；后台 asyncio 任务 `_pump()` 合批 POST
    · interrupt()/idle() → best-effort HTTP 控制
    · get_state() 合并本地状态 + worker /state 缓存（后台 1s 轮询）
所有 HTTP 用 stdlib `urllib.request`（不引入新依赖）；任何失败都降级，绝不抛到主链路。
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.request
from collections import deque
from typing import Any, Optional

from avatar.base import AvatarBackend
from avatar.registry import AvatarProfile, AvatarRegistry

try:  # 配置层可选（测试/独立运行时不强依赖）
    from core.config.loader import get as _cfg_get
except Exception:  # noqa: BLE001
    def _cfg_get(key: str, default: Any = None) -> Any:  # type: ignore
        return default


_FLUSH_BYTES = 2048
_FLUSH_INTERVAL = 0.04


class FeatherTalkRenderer(AvatarBackend):
    name = "feathertalk"
    _log_tag = "feathertalk"
    capabilities = {"render": "server", "video": "mjpeg", "audio_in": "tts_tap"}

    def __init__(self, registry: Optional[AvatarRegistry] = None) -> None:
        super().__init__()
        self.endpoint = str(
            os.environ.get("FEATHERTALK_ENDPOINT")
            or _cfg_get("avatar.feathertalk.endpoint", None)
            or _cfg_get("feathertalk.endpoint", "http://127.0.0.1:8099")
        ).rstrip("/")
        self.QUEUE_MAX = int(
            os.environ.get("FEATHERTALK_QUEUE_MAX")
            or _cfg_get("avatar.feathertalk.queue_max", 256)
            or 256
        )
        self.threads = int(
            os.environ.get("FEATHERTALK_THREADS")
            or _cfg_get("avatar.feathertalk.threads", None)
            or _cfg_get("feathertalk.threads", 2)
            or 2
        )
        self.registry = registry or AvatarRegistry()

        self._http = _make_http(self.endpoint)
        self.audio_queue: deque = deque(maxlen=max(1, self.QUEUE_MAX))
        self.dropped = 0
        self._profile: Optional[AvatarProfile] = None
        self._worker_state: dict = {}
        self._http_fail = 0
        self._last_flush = 0.0
        self._pump_task: Optional[asyncio.Task] = None
        self._poll_task: Optional[asyncio.Task] = None

    # ------------------------------------------------------------ 生命周期
    async def start(self) -> None:
        self._log(f"backend=CPU threads={self.threads} endpoint={self.endpoint}")
        await self.refresh()

    async def stop(self) -> None:
        self.audio_queue.clear()
        await self._cancel_tasks()

    async def load(self, profile: Any = None) -> bool:
        """载入人物。成功 True；任何失败置 unavailable 并返回 False（不抛）。"""
        try:
            prof = self._resolve_profile(profile)
        except Exception as e:  # noqa: BLE001
            self.set_unavailable(f"error:{type(e).__name__}")
            return False
        if prof is None:
            self.set_unavailable("no_feathertalk_profile")
            return False
        if not prof.enabled:
            self.set_unavailable("disabled")
            return False
        if not prof.available:
            self.set_unavailable(prof.reason or "unavailable")
            return False

        try:
            if not await self._probe_health():
                self.set_unavailable("service_down")
                return False
        except Exception:  # noqa: BLE001
            self.set_unavailable("service_down")
            return False

        try:
            spec = self.registry.bind(prof.avatar_id)
        except Exception:  # noqa: BLE001
            spec = {}
        if not spec:
            self.set_unavailable("bad_profile")
            return False

        try:
            payload = json.dumps(spec, ensure_ascii=False).encode("utf-8")
            status, body = await asyncio.to_thread(
                self._http, "POST", "/load", payload, 30.0
            )
            data = self._parse_json(body)
            if status != 200 or not data.get("ok"):
                err = data.get("error") or f"http_{status}"
                self.set_unavailable(f"worker_load_failed:{err}")
                return False
        except Exception as e:  # noqa: BLE001
            self.set_unavailable(f"worker_load_failed:{type(e).__name__}")
            return False

        self._profile = prof
        self._avatar_id = prof.avatar_id
        self._fps = prof.fps
        self._status.avatar_id = prof.avatar_id
        self._status.fps = prof.fps
        self._status.available = True
        self._status.reason = ""
        self._status.state = "idle"
        self.audio_queue.clear()
        self._ensure_tasks()
        self._log(f"load ok avatar_id={prof.avatar_id} fps={prof.fps}")
        return True

    async def unload(self) -> None:
        self.audio_queue.clear()
        try:
            await asyncio.to_thread(self._http, "POST", "/unload", b"", 1.0)
        except Exception:  # noqa: BLE001
            pass
        self._profile = None
        self._avatar_id = ""
        self._status.avatar_id = ""
        self._status.state = "idle"

    async def refresh(self) -> None:
        """重新评估可用性。只做状态设置，不抛异常（SPEC §8 可用性链）。"""
        try:
            self.registry.ensure()
            prof = self._resolve_profile(None)
            if prof is None:
                self.set_unavailable("no_feathertalk_profile")
                return
            if not prof.enabled:
                self.set_unavailable("disabled")
                return
            if not prof.available:
                self.set_unavailable(prof.reason or "unavailable")
                return
            if not await self._probe_health():
                self.set_unavailable("service_down")
                return
            self._profile = prof
            self._avatar_id = prof.avatar_id
            self._status.avatar_id = prof.avatar_id
            self._status.fps = prof.fps
            self._status.available = True
            self._status.reason = ""
            if self._status.state in ("", "unavailable"):
                self._status.state = "idle"
        except Exception as e:  # noqa: BLE001 —— 任何异常都只是「不可用」
            self.set_unavailable(f"error:{type(e).__name__}")

    # ------------------------------------------------------------ 音频
    def push_audio(self, pcm: bytes, sample_rate: int) -> None:
        """同步、非阻塞：只入队。队列满丢最旧并累计 dropped。SPEC §8。"""
        try:
            if not pcm or self._profile is None or not self._status.available:
                return
            if len(self.audio_queue) >= self.QUEUE_MAX:
                self.dropped += 1
            self.audio_queue.append(bytes(pcm))
            if self._status.state != "speaking":
                self._set_state("speaking")
        except Exception:  # noqa: BLE001
            pass

    async def speak(self, audio: Any = None) -> bool:
        if audio is not None:
            self.push_audio(audio if isinstance(audio, bytes) else bytes(audio), 24000)
        return bool(self._status.available)

    async def _pump(self) -> None:
        """后台合批：>=2048B 或距上次 flush >=40ms 就 POST /audio（超时 1s）。"""
        buf = bytearray()
        try:
            while True:
                await asyncio.sleep(0.01)
                while self.audio_queue:
                    try:
                        buf += self.audio_queue.popleft()
                    except Exception:  # noqa: BLE001
                        break
                    if len(buf) >= _FLUSH_BYTES:
                        break
                now = time.monotonic()
                if buf and (len(buf) >= _FLUSH_BYTES or (now - self._last_flush) >= _FLUSH_INTERVAL):
                    data = bytes(buf)
                    buf.clear()
                    self._last_flush = now
                    try:
                        await asyncio.to_thread(self._http, "POST", "/audio?sr=24000", data, 1.0)
                    except Exception:  # noqa: BLE001
                        self._http_fail += 1
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._log(f"_pump 退出(忽略): {type(e).__name__}: {e}")

    async def interrupt(self) -> None:
        self.audio_queue.clear()
        self._set_state("interrupted")
        try:
            await asyncio.to_thread(self._http, "POST", "/ctrl/interrupt", b"", 0.5)
        except Exception:  # noqa: BLE001
            pass

    async def idle(self) -> None:
        self._set_state("idle")
        try:
            await asyncio.to_thread(self._http, "POST", "/ctrl/idle", b"", 0.5)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 状态
    def get_state(self) -> dict:
        out = super().get_state()
        out["endpoint"] = self.endpoint
        out["queue_depth"] = len(self.audio_queue)
        out["dropped"] = self.dropped
        out["http_fail"] = self._http_fail
        out["worker"] = dict(self._worker_state)
        if self._profile is not None:
            out["display_name"] = self._profile.display_name
        return out

    async def health(self) -> dict:
        try:
            ok = await self._probe_health()
        except Exception:  # noqa: BLE001
            ok = False
        return {
            "ok": bool(ok and self._status.available),
            "backend": self.name,
            "avatar_id": self._avatar_id,
            "service_ok": bool(ok),
            "available": bool(self._status.available),
            "state": self._status.state,
            "reason": self._status.reason,
            "endpoint": self.endpoint,
            "worker": dict(self._worker_state),
        }

    # ------------------------------------------------------------ 内部
    def _resolve_profile(self, profile: Any) -> Optional[AvatarProfile]:
        if isinstance(profile, AvatarProfile):
            return profile
        if isinstance(profile, str) and profile:
            return self.registry.get(profile)
        pid = str(os.environ.get("AVATAR_PROFILE") or _cfg_get("avatar.profile", "") or "").strip()
        if pid:
            prof = self.registry.get(pid)
            if prof is not None:
                return prof
        dft = self.registry.default_for("feathertalk")
        return self.registry.get(dft) if dft else None

    async def _probe_health(self) -> bool:
        try:
            status, _body = await asyncio.wait_for(
                asyncio.to_thread(self._http, "GET", "/health", None, 0.8), timeout=1.5
            )
            return status == 200
        except Exception:  # noqa: BLE001
            return False

    def _ensure_tasks(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except Exception:  # noqa: BLE001
            return
        if self._pump_task is None or self._pump_task.done():
            self._pump_task = loop.create_task(self._pump())
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = loop.create_task(self._poll_state())

    async def _cancel_tasks(self) -> None:
        for task in (self._pump_task, self._poll_task):
            if task is not None and not task.done():
                task.cancel()
        self._pump_task = None
        self._poll_task = None

    async def _poll_state(self) -> None:
        try:
            while True:
                await asyncio.sleep(1.0)
                try:
                    status, body = await asyncio.wait_for(
                        asyncio.to_thread(self._http, "GET", "/state", None, 0.4), timeout=1.0
                    )
                    if status == 200:
                        data = self._parse_json(body)
                        if isinstance(data, dict):
                            self._worker_state = data
                except Exception:  # noqa: BLE001
                    self._http_fail += 1
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._log(f"_poll_state 退出(忽略): {type(e).__name__}: {e}")

    @staticmethod
    def _parse_json(body: bytes) -> dict:
        try:
            data = json.loads(body.decode("utf-8") or "{}")
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}


# ------------------------------------------------------------------ HTTP 绑定
def _make_http(endpoint: str):
    """给实例绑定 endpoint，避免把 URL 拼装泄漏到 http 调用点。"""

    def _http(method: str, path: str, data: Optional[bytes], timeout: float):
        req = urllib.request.Request(
            f"{endpoint}{path}", data=data, method=method, headers={"Connection": "close"}
        )
        if data is not None:
            req.add_header("Content-Type", "application/octet-stream")
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, resp.read()

    return _http
