"""Core · GPU Manager Facade（Stage 2）

用户要求的**唯一** TTS 生命周期入口（长期目标）:

    await gpu_manager.ensure_tts_ready()

七步收敛逻辑**已经存在且已验证** —— 就是 core/gpu_manager/supervisor.py:
    旧进程检查 → 8021 端口检查 → GPU 旧进程检查 → 显存沉降等待
    → 启动 → 等 health ready → SIGTERM/SIGKILL 安全收敛
本 facade 只做「收口 + 命名」，**不重写任何一条已稳定的逻辑**。

⚠️ Stage 3.1 状态:
    本文件**自 Stage 3.1 起即为 TTS 生命周期唯一入口**。
    已收口的调用方（不再出现任何直接 supervisor 调用）:
      · voice_state_machine.py（IDLE 卸载 / 离开 IDLE 唤醒）
      · qwen_tts_service.py（run_tts 前就绪检查 + 唤醒等待）
      · core/gpu_manager/control_api.py（localhost-only 运维面）
      · gateway/adapters/*（Stage 2 已走 facade）
    supervisor 内部逻辑（互锁 / 显存沉降 / SIGTERM-SIGKILL 收敛）**一行未改**。

其它模块禁止（Stage 3.1 后强制）:
    systemctl start/stop TTS ｜ kill TTS PID ｜ 直接操作 8021
    ｜ 自己看 nvidia-smi 决定是否启动 TTS
    ｜ `from gpu_worker_supervisor import get_supervisor` 后自行 start/stop
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

from loguru import logger

from core.events.bus import get_bus, safe_emit
from core.events.protocol import EventType
from core.gpu_manager import supervisor as _sup

# 状态常量转发，避免调用方再 import supervisor
STOPPED = _sup.STOPPED
STARTING = _sup.STARTING
WAKING = _sup.WAKING
RUNNING = _sup.RUNNING
READY = _sup.READY
STOPPING = _sup.STOPPING
FAILED = _sup.FAILED

ASR = "asr"
TTS = "tts"


def _selftest_marker() -> str:
    """本模块是否已具备被其它模块调用的条件（供 doctor 用）。"""
    return "stage2-facade"


class GpuManagerFacade:
    """Core 对外唯一的 GPU/worker 生命周期接口。"""

    def __init__(self, supervisor: Optional["_sup.GpuWorkerSupervisor"] = None) -> None:
        self._sup = supervisor

    # ------------------------------------------------------------ 内部
    def _get(self) -> Optional["_sup.GpuWorkerSupervisor"]:
        s = self._sup or _sup.get_supervisor()
        return s

    # ------------------------------------------------- 只读查询（禁止外部 import supervisor）
    def available(self) -> bool:
        """supervisor 是否已装配。未装配时调用方应**跳过** TTS 生命周期动作。"""
        try:
            return self._get() is not None
        except Exception:  # noqa: BLE001
            return False

    def tts_state(self, default: Optional[str] = None) -> Optional[str]:
        """TTS 当前状态（supervisor 未装配 / 无该 worker -> default）。"""
        s = self._get()
        if s is None:
            return default
        try:
            return s.states.get(TTS, default)
        except Exception:  # noqa: BLE001
            return default

    def tts_probed(self) -> bool:
        """supervisor 是否**真正探测过** tts（避免「未被探测=STOPPED」误判）。"""
        s = self._get()
        if s is None:
            return False
        try:
            return bool(s.last_probe.get(TTS))
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------ TTS 生命周期
    async def ensure_tts_ready(self, *, timeout: Optional[float] = None) -> bool:
        """TTS 就绪即返回 True；否则走已验证的启动收敛路径。

        ⚠️ 不改变 supervisor 内部任何策略（互锁、显存沉降、SIGKILL 兜底全部沿用）。
        """
        s = self._get()
        if s is None:
            logger.warning("CORE/GPU: ensure_tts_ready 无 supervisor（未装配）")
            return False
        sid = _active_session_id()
        try:
            ok = await s.ensure_ready(TTS)
            if ok and timeout is not None:
                ok = await s.wait_ready(TTS, timeout)
            safe_emit(
                EventType.TTS_READY if ok else EventType.TTS_ERROR,
                session_id=sid,
                data={"worker": TTS, "reason": "ensure_tts_ready", "ok": bool(ok)},
            )
            return bool(ok)
        except Exception as e:  # noqa: BLE001 — façade 不把异常抛给语音链路
            logger.warning(f"CORE/GPU: ensure_tts_ready 失败(已吞): {type(e).__name__}: {e}")
            safe_emit(
                EventType.TTS_ERROR,
                session_id=sid,
                data={"worker": TTS, "reason": "ensure_tts_ready", "error": f"{type(e).__name__}: {e}"},
            )
            return False

    async def start_tts(self, *, reason: str = "") -> dict[str, Any]:
        """**TTS 唯一启动入口**（幂等 —— 绝不产生第二个 TTS 实例）。

        幂等性来自两层，**两层都沿用 supervisor 已验证逻辑，本 facade 不重写**：
          1) 本方法先看状态：WAKING/STARTING/RUNNING/READY -> 直接 no-op 返回
          2) supervisor.start() 内部持锁 + 生命周期互锁(STOPPING 先收敛)
             + TTS 专属**显存沉降互锁**（沉降超时则拒绝启动，宁可不启动也不起第二个）

        返回值沿用 supervisor.start() 的结构（ok/noop/state/error/...），
        并附加 elapsed_s 供调用方记录耗时。
        """
        s = self._get()
        if s is None:
            logger.warning(f"CORE/GPU: start_tts 无 supervisor（未装配, reason={reason}）")
            return {"ok": False, "state": None, "error": "no-supervisor"}
        st = self.tts_state()
        if st in (WAKING, STARTING, RUNNING, READY):
            logger.info(f"CORE/GPU: start_tts skipped (state={st}, idempotent, reason={reason})")
            return {"ok": True, "noop": True, "state": st}
        t0 = time.time()
        try:
            r = dict(await s.start(TTS))
        except Exception as e:  # noqa: BLE001 — 绝不让异常打到语音链路
            logger.warning(f"CORE/GPU: start_tts 失败(已吞): {type(e).__name__}: {e}")
            return {"ok": False, "state": self.tts_state(), "error": f"{type(e).__name__}: {e}"}
        r.setdefault("state", self.tts_state())
        r["elapsed_s"] = round(time.time() - t0, 2)
        return r

    async def stop_tts_detail(self, *, reason: str = "") -> dict[str, Any]:
        """**TTS 唯一卸载入口**（详细结果版）。沿用已验证的 SIGTERM→SIGKILL 安全收敛。"""
        s = self._get()
        if s is None:
            return {"ok": False, "state": None, "error": "no-supervisor"}
        sid = _active_session_id()
        try:
            r = dict(await s.stop(TTS))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"CORE/GPU: stop_tts 失败(已吞): {type(e).__name__}: {e}")
            safe_emit(
                EventType.TTS_ERROR,
                session_id=sid,
                data={"worker": TTS, "reason": reason, "error": f"{type(e).__name__}: {e}"},
            )
            return {"ok": False, "state": self.tts_state(), "error": f"{type(e).__name__}: {e}"}
        ok = bool(r.get("ok"))
        r.setdefault("state", self.tts_state())
        safe_emit(
            EventType.TTS_STOPPED if ok else EventType.TTS_ERROR,
            session_id=sid,
            data={"worker": TTS, "ok": ok, "sigkill_used": r.get("sigkill_used"), "reason": reason},
        )
        return r

    async def stop_tts(self) -> bool:
        """`bool` 契约版（Gateway `TTSProvider.stop()` 在用，签名保持不变）。"""
        return bool((await self.stop_tts_detail(reason="stop_tts")).get("ok"))

    async def wait_tts_ready(self, timeout: Optional[float] = None) -> bool:
        """等待 TTS 就绪（委托 supervisor.wait_ready，不重写探测逻辑）。"""
        s = self._get()
        if s is None:
            return False
        try:
            return bool(await s.wait_ready(TTS, timeout))
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------- 通用 worker 入口（运维控制面用）
    async def start_worker(
        self, worker: str, *, reason: str = "", probe_first: bool = False
    ) -> dict[str, Any]:
        """通用启动入口（control_api 用）。⚠️ TTS 请优先用 `start_tts()`。"""
        s = self._get()
        if s is None:
            return {"ok": False, "state": None, "error": "no-supervisor"}
        try:
            if probe_first:
                await s.probe(worker, deep=False)
            r = dict(await s.start(worker))
            r.setdefault("state", self.state_of(worker))
            return r
        except Exception as e:  # noqa: BLE001
            logger.warning(f"CORE/GPU: start_worker({worker}) 失败(已吞): {type(e).__name__}: {e}")
            return {"ok": False, "state": self.state_of(worker), "error": f"{type(e).__name__}: {e}"}

    async def stop_worker(self, worker: str, *, reason: str = "") -> dict[str, Any]:
        """通用停止入口（control_api 用）。⚠️ TTS 请优先用 `stop_tts_detail()`。"""
        if worker == TTS:
            return await self.stop_tts_detail(reason=reason or "stop_worker")
        s = self._get()
        if s is None:
            return {"ok": False, "state": None, "error": "no-supervisor"}
        try:
            r = dict(await s.stop(worker))
            r.setdefault("state", self.state_of(worker))
            return r
        except Exception as e:  # noqa: BLE001
            logger.warning(f"CORE/GPU: stop_worker({worker}) 失败(已吞): {type(e).__name__}: {e}")
            return {"ok": False, "state": self.state_of(worker), "error": f"{type(e).__name__}: {e}"}

    # ------------------------------------------------------------ ASR（只读守护）
    async def ensure_asr_ready(self) -> bool:
        """ASR 就绪检查。

        🚫 **刻意不提供 stop_asr()** —— ASR 必须长期常驻，本重构任何阶段
           都不得因架构调整重启它（重启代价 ~52s，其中 50.5s 在引擎初始化）。
        """
        s = self._get()
        if s is None:
            return False
        try:
            await s.probe(ASR, deep=False)
            return s.states.get(ASR) == READY
        except Exception:  # noqa: BLE001
            return False

    async def wait_asr_ready(self, timeout: Optional[float] = None) -> bool:
        s = self._get()
        if s is None:
            return False
        try:
            return await s.wait_ready(ASR, timeout)
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------ 状态
    def state_of(self, worker: str) -> str:
        s = self._get()
        return s.states.get(worker, STOPPED) if s else STOPPED

    def get_status(self) -> dict[str, Any]:
        s = self._get()
        if s is None:
            return {"available": False}
        try:
            out = dict(s.get_status())
            out["available"] = True
            return out
        except Exception as e:  # noqa: BLE001
            return {"available": False, "error": f"{type(e).__name__}: {e}"}

    def timeline(self, worker: str) -> dict[str, Any]:
        """最近一次启动的阶段耗时（Stage6 的 StartTimeline）。"""
        s = self._get()
        if s is None:
            return {}
        try:
            tl = getattr(s, "last_timeline", {}).get(worker)
            return tl.as_dict() if tl is not None and hasattr(tl, "as_dict") else {}
        except Exception:  # noqa: BLE001
            return {}


_FACADE: Optional[GpuManagerFacade] = None


def get_gpu_manager() -> GpuManagerFacade:
    global _FACADE
    if _FACADE is None:
        _FACADE = GpuManagerFacade()
    return _FACADE


# ---------------------------------------------------------------- 辅助
def _active_session_id() -> Optional[str]:
    try:
        from core.session.registry import get_registry

        return get_registry().active_session_id
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------- TTS 生命周期事件观察器
class TtsLifecycleWatcher:
    """**只读**观察 supervisor 的 TTS 状态迁移 → 发射 tts.* 事件。

    为什么用观察而不是改 supervisor:
        用户要求「EventBus/Gateway 失败不能影响现有语音链路」。
        轮询观察对 supervisor **零侵入**（不新增回调、不改状态机代码路径），
        即使 watcher 整体崩掉也只是一个后台任务消失，语音链路完全无感。

    映射:
        → WAKING / STARTING   => tts.starting
        → READY               => tts.ready
        → STOPPING            => (静默，等 STOPPED)
        → STOPPED             => tts.stopped
        → FAILED              => tts.error
    """

    def __init__(self, interval: float = 0.5, worker: str = TTS) -> None:
        self.interval = interval
        self.worker = worker
        self._task: Optional[asyncio.Task] = None
        self._last: Optional[str] = None
        self._stop = asyncio.Event()

    def _emit_for(self, new: str, old: Optional[str]) -> None:
        sid = _active_session_id()
        data = {"worker": self.worker, "from": old, "to": new}
        if new in (WAKING, STARTING):
            safe_emit(EventType.TTS_STARTING, session_id=sid, data=data)
        elif new == READY:
            safe_emit(EventType.TTS_READY, session_id=sid, data=data)
        elif new == STOPPED:
            safe_emit(EventType.TTS_STOPPED, session_id=sid, data=data)
        elif new == FAILED:
            safe_emit(EventType.TTS_ERROR, session_id=sid, data=data)

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                s = _sup.get_supervisor()
                if s is not None:
                    cur = s.states.get(self.worker)
                    if cur != self._last:
                        logger.info(f"CORE/GPU: {self.worker} 状态迁移 {self._last} -> {cur}")
                        self._emit_for(cur, self._last)
                        self._last = cur
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — watcher 故障不得影响任何东西
                logger.warning(f"CORE/GPU: TtsLifecycleWatcher cycle error (ignored): {e}")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._loop(), name="tts-lifecycle-watcher")
            logger.info("CORE/GPU: TtsLifecycleWatcher started")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
