"""
voice_state_machine.py — 方案3 第二阶段：轻量三态状态机 (ACTIVE / WARM_IDLE / IDLE)

设计约束（本轮）:
  * ASR / TTS / vLLM 始终常驻 —— 本模块 **绝不** 启停或卸载任何模型
  * 只改变 Voice Agent 的**逻辑状态**，并据此决定是否把 ASR 结果派发给 LLM
  * 进程级单例：多个浏览器的 Pipecat 管线共享同一个状态
  * 状态与计时全部可配置（env），不硬编码

状态语义:
  ACTIVE     正常聊天；任何有效用户语音刷新 idle 计时
  WARM_IDLE  ASR/TTS/vLLM 仍常驻；用户直接说话 -> ACTIVE（不需要唤醒词）
  IDLE       逻辑上会话结束；普通语音 **不** 触发 LLM 回复；
             需 "小酒馆"(KWS) 或 PTT(/trigger/wake) 才能回到 ACTIVE

计时:
  ACTIVE    --active_idle_seconds(默认60)-->  WARM_IDLE
  WARM_IDLE --warm_idle_seconds(默认600)-->   IDLE

"有效用户语音" 的唯一权威信号 = ASR 产出的非空 TranscriptionFrame。
（不用 VAD start：噪声也会触发 VAD，会造成状态抖动。）
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from enum import Enum
from typing import Optional

from loguru import logger


class VoiceState(str, Enum):
    ACTIVE = "ACTIVE"
    WARM_IDLE = "WARM_IDLE"
    IDLE = "IDLE"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


# 收到 WAKE 后，允许回放被抑制语音的时间窗（秒）
PENDING_REPLAY_TTL = _env_float("KWS_PENDING_REPLAY_TTL_SECONDS", 5.0)


class VoiceStateMachine:
    """进程级共享状态机。"""

    def __init__(
        self,
        *,
        active_idle_seconds: float = 60.0,
        warm_idle_seconds: float = 600.0,
        tick_seconds: float = 1.0,
        status_path: str = "/tmp/voice-agent-kws-status.json",
    ) -> None:
        self.active_idle_seconds = float(active_idle_seconds)
        self.warm_idle_seconds = float(warm_idle_seconds)
        self.tick_seconds = float(tick_seconds)
        self.status_path = status_path

        self._supervisor = None   # Stage 4A: GPU Worker Supervisor（仅用于状态上报）
        self._gm = None           # Stage 3.1: TTS 生命周期唯一入口（GpuManagerFacade）
        # ---- Stage6 4F-v1: IDLE 自动卸载 TTS ----------------------------------
        # 仅卸载 TTS（1.07s 停 / 1.5-3.6s 起）；ASR 与 KWS 永不自动卸载。
        self._tts_sleep_enabled = os.environ.get(
            "TTS_IDLE_SLEEP", "1").strip().lower() in ("1", "true", "yes", "on")
        self._tts_sleep_task: asyncio.Task | None = None
        self._tts_wake_task: asyncio.Task | None = None
        self.tts_sleep_count = 0
        self.tts_wake_count = 0
        self.tts_last_wake_s: float | None = None
        self._state = VoiceState.ACTIVE
        self._last_activity: float = time.time()
        self._last_wake: Optional[float] = None
        self._wake_source: Optional[str] = None
        self._wake_count = 0
        self._state_changed_at = time.time()

        # IDLE 期间被抑制的最近一条 ASR 结果（用于 WAKE 后回放，避免丢后半句）
        self._pending_text: Optional[str] = None
        self._pending_at: float = 0.0
        self._pending_user_id: str = ""
        self._pending_timestamp: str = ""

        self._ticker_task: Optional[asyncio.Task] = None
        self._events_client = None
        self.started = False

    # ------------------------------------------------------------------ state
    @property
    def state(self) -> VoiceState:
        return self._state

    # ------------------------------------------------- Stage6 4F-v1: TTS 随 IDLE 卸载
    def _facade(self):
        """Stage 3.1: TTS 生命周期**唯一入口**（GpuManagerFacade）。

        状态机不再 import / 调用 supervisor；缺少 supervisor 时返回 None
        （与旧行为一致：跳过 TTS 生命周期动作，不影响三态策略）。
        """
        if self._gm is not None:
            return self._gm
        sup = self._supervisor
        if sup is None:
            return None
        try:
            from core.gpu_manager.facade import GpuManagerFacade

            self._gm = GpuManagerFacade(sup)
            return self._gm
        except Exception as e:  # noqa: BLE001
            logger.warning(f"STAGE6: cannot build GpuManagerFacade: {e} (跳过 TTS 生命周期)")
            return None

    def _spawn(self, coro, tag: str):
        """安全地调度一个后台协程；任何异常都不会影响状态机。"""
        try:
            t = asyncio.create_task(coro)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"STAGE6: cannot spawn {tag}: {e}")
            return None

        def _done(fut):
            try:
                fut.result()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"STAGE6: {tag} failed (ignored): {e}")
        t.add_done_callback(_done)
        return t

    def _on_enter_idle(self, reason: str) -> None:
        """进入 IDLE -> 卸载 TTS（只卸 TTS，ASR/KWS 不动）。"""
        if not self._tts_sleep_enabled:
            logger.info("STAGE6: IDLE 到达，但 TTS_IDLE_SLEEP=0，跳过卸载")
            return
        gm = self._facade()
        if gm is None:
            logger.info("STAGE6: IDLE 到达，但 GpuManagerFacade 不可用（supervisor 未挂接），跳过卸载")
            return
        self.tts_sleep_count += 1
        self._tts_sleep_task = self._spawn(self._do_tts_sleep(reason), "tts_idle_sleep")
        logger.warning(f"STAGE6: IDLE -> 请求卸载 TTS (reason={reason})")

    async def _do_tts_sleep(self, reason: str) -> None:
        gm = self._facade()
        if gm is None:
            return
        r = await gm.stop_tts_detail(reason=f"idle:{reason}")
        logger.warning(f"STAGE6: TTS sleep result: ok={r.get('ok')} "
                       f"state={r.get('state')} waited_s={r.get('waited_s')}")
        try:
            import kws_metrics
            kws_metrics.set_("tts_idle_sleep_count", self.tts_sleep_count)
        except Exception:  # noqa: BLE001
            pass

    def _on_leave_idle(self, reason: str) -> None:
        """离开 IDLE（KWS / PTT / 普通说话）-> 立即唤醒 TTS。幂等。"""
        self._request_tts_wake(reason="leave_idle_" + reason)

    def _request_tts_wake(self, reason: str) -> None:
        if not self._tts_sleep_enabled:
            return
        gm = self._facade()
        if gm is None:
            return
        # 已 READY / 正在启动 -> 直接返回（幂等，绝不起第二个 TTS）
        st = gm.tts_state()
        if st in ("READY", "WAKING", "RUNNING", "STARTING"):
            logger.info(f"STAGE6: TTS wake skipped (state={st}, idempotent)")
            return
        self.tts_wake_count += 1
        self._tts_wake_task = self._spawn(self._do_tts_wake(reason), "tts_wake")
        logger.warning(f"STAGE6: -> 请求唤醒 TTS (reason={reason})")

    async def _do_tts_wake(self, reason: str) -> None:
        gm = self._facade()
        if gm is None:
            return
        t0 = time.time()
        r = await gm.start_tts(reason="leave_idle:" + reason)
        el = round(time.time() - t0, 2)
        self.tts_last_wake_s = el
        logger.warning(f"STAGE6: TTS wake result: ok={r.get('ok')} state={r.get('state')} "
                       f"elapsed={el}s")
        try:
            import kws_metrics
            _gm = self._facade()
            kws_metrics.update({
                "tts_wake_count": self.tts_wake_count,
                "tts_last_wake_s": self.tts_last_wake_s,
                "tts_wake_waking": (_gm.tts_state() if _gm else None),
            })
        except Exception:  # noqa: BLE001
            pass

    def _set_state(self, new: VoiceState, reason: str) -> None:
        if new == self._state:
            return
        old = self._state
        self._state = new
        self._state_changed_at = time.time()
        logger.info(f"VOICE_STATE: {old.value} -> {new.value} reason={reason}")
        # ---- Stage 2: 旁路广播 state.* 事件（失败绝不影响状态机）--------------
        try:
            from core.controller.bootstrap import emit_state_change

            emit_state_change(old.value, new.value, reason)
        except Exception:  # noqa: BLE001
            pass
        # ---- Stage6 4F-v1: IDLE 边界驱动 TTS 生命周期（controller 为唯一发起者）----
        try:
            if new == VoiceState.IDLE and old != VoiceState.IDLE:
                self._on_enter_idle(reason)
            elif old == VoiceState.IDLE and new != VoiceState.IDLE:
                self._on_leave_idle(reason)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"STAGE6: tts lifecycle hook failed (ignored): {e}")

    # ------------------------------------------------------------- transitions
    def note_user_activity(self, source: str = "asr") -> None:
        """有效用户语音。ACTIVE 刷新计时；WARM_IDLE 直接回 ACTIVE；IDLE 不改状态。"""
        now = time.time()
        self._last_activity = now
        if self._state == VoiceState.WARM_IDLE:
            self._set_state(VoiceState.ACTIVE, reason=f"user_speech_{source}")
        elif self._state == VoiceState.IDLE:
            # Stage6: IDLE 下也预热 TTS —— 用户重新说话时立即开始唤醒,
            # 但不改变状态（IDLE 仍需唤醒词/PTT 才会进入 ACTIVE）
            self._request_tts_wake(reason=f"user_speech_in_idle_{source}")

    def handle_wake(self, source: str, keyword: str = "") -> None:
        """KWS 与 PTT 共用同一入口。"""
        now = time.time()
        self._last_wake = now
        self._wake_source = source
        self._wake_count += 1
        logger.info(f"KWS: WAKE received source={source} keyword={keyword} state={self._state.value}")

        if self._state == VoiceState.ACTIVE:
            # 已经是 ACTIVE：只刷新 timeout，不重建任何东西
            self._last_activity = now
            logger.info("VOICE_STATE: ACTIVE (refresh only) reason=wake_already_active")
            return

        # IDLE/WARM_IDLE -> ACTIVE；若刚有被抑制的语句，安排回放（避免丢后半句）
        if self._pending_text and (now - self._pending_at) <= PENDING_REPLAY_TTL:
            logger.info(
                f"KWS: replay pending utterance after wake "
                f"({now - self._pending_at:.2f}s ago, {len(self._pending_text)} chars)"
            )
        else:
            self._pending_text = None
        self._last_activity = now
        self._set_state(VoiceState.ACTIVE, reason=f"wake_{source}")

    def handle_sleep_request(self, source: str = "ptt") -> None:
        """POST /trigger/sleep -> 仅逻辑回到 IDLE，不动任何进程/GPU。"""
        logger.info(f"KWS: SLEEP_REQUEST received source={source}")
        self._pending_text = None
        self._set_state(VoiceState.IDLE, reason=f"sleep_request_{source}")

    def note_explicit_user_input(self, source: str = "text") -> None:
        """浏览器文字输入 = 明确意图，等同唤醒。"""
        if self._state != VoiceState.ACTIVE:
            self._last_activity = time.time()
            self._set_state(VoiceState.ACTIVE, reason=f"explicit_input_{source}")
        else:
            self._last_activity = time.time()

    # ------------------------------------------------------------------ gating
    def allows_llm_dispatch(self) -> bool:
        """ACTIVE 才允许 ASR 结果派发给 LLM。"""
        return self._state == VoiceState.ACTIVE

    def buffer_suppressed(self, text: str, user_id: str, timestamp: str) -> None:
        """IDLE 期间抑制的 ASR 结果，暂存以便 WAKE 后回放。"""
        if not text or not text.strip():
            return
        self._pending_text = text
        self._pending_at = time.time()
        self._pending_user_id = user_id
        self._pending_timestamp = timestamp
        logger.debug(f"VOICE_STATE: suppressed utterance buffered ({len(text)} chars)")

    def pop_pending_replay(self) -> Optional[tuple[str, str, str]]:
        """取出待回放语句 (text, user_id, timestamp)。仅 ACTIVE 时可取。"""
        if self._state != VoiceState.ACTIVE or not self._pending_text:
            return None
        if (time.time() - self._pending_at) > PENDING_REPLAY_TTL:
            self._pending_text = None
            return None
        text, uid, ts = self._pending_text, self._pending_user_id, self._pending_timestamp
        self._pending_text = None
        logger.info(f"KWS: replaying suppressed utterance -> LLM ({len(text)} chars)")
        return text, uid, ts

    # ------------------------------------------------------------------ timers
    async def _ticker(self) -> None:
        ticks = 0
        while True:
            try:
                await asyncio.sleep(self.tick_seconds)
                ticks += 1
                now = time.time()
                idle = now - self._last_activity
                if self._state == VoiceState.ACTIVE and idle >= self.active_idle_seconds:
                    self._set_state(
                        VoiceState.WARM_IDLE,
                        reason=f"user_idle_{int(self.active_idle_seconds)}s",
                    )
                elif self._state == VoiceState.WARM_IDLE and idle >= self.warm_idle_seconds:
                    self._set_state(
                        VoiceState.IDLE,
                        reason=f"user_idle_{int(self.warm_idle_seconds)}s",
                    )
                self._write_status()
                # 每 30s 打一条状态汇总 (不打印每帧/PCM)
                if ticks % max(1, int(30 / max(self.tick_seconds, 0.001))) == 0:
                    self._log_status()
            except asyncio.CancelledError:
                return
            except Exception as e:  # noqa: BLE001 — ticker 绝不因单次异常退出
                logger.warning(f"VOICE_STATE: ticker error: {e}")

    def _log_status(self) -> None:
        try:
            import kws_metrics as M
            m = M.snapshot()
        except Exception:  # noqa: BLE001
            m = {}
        logger.info(
            f"VOICE_STATE: state={self._state.value} "
            f"idle={time.time() - self._last_activity:.0f}s "
            f"wakes={self._wake_count} last_wake_src={self._wake_source} "
            f"kws_audio={'up' if m.get('audio_connected') else 'down'} "
            f"kws_events={'up' if m.get('events_connected') else 'down'} "
            f"queue={m.get('audio_queue_size')}/{m.get('audio_queue_max')} "
            f"sent={m.get('audio_frames_sent')} dropped={m.get('audio_frames_dropped')} "
            f"reconnects=a{m.get('audio_reconnect_count')}/e{m.get('events_reconnect_count')} "
            f"| asr={m.get('asr_state')} tts={m.get('tts_state')} "
            f"ctrl={m.get('gpu_supervisor_control_enabled')}"
        )

    def attach_supervisor(self, sup) -> None:
        """Stage 4A: 挂接 GPU Worker Supervisor（仅用于状态上报，不改变状态机行为）。"""
        self._supervisor = sup
        self._gm = None      # Stage 3.1: supervisor 变更 -> 重新绑定 facade
        try:
            sup.publish()
        except Exception:  # noqa: BLE001
            pass

    def _write_status(self) -> None:
        if not self.status_path:
            return
        try:
            import kws_metrics as M
            metrics = M.snapshot()
        except Exception:  # noqa: BLE001
            metrics = {}
        payload = {
            "current_state": self._state.value,
            "current_voice_state": self._state.value,
            "gpu_supervisor": metrics.get("gpu_supervisor"),
            "asr_state": metrics.get("asr_state"),
            "tts_state": metrics.get("tts_state"),
            "asr_ready": metrics.get("asr_ready"),
            "tts_ready": metrics.get("tts_ready"),
            "asr_last_start_ms": metrics.get("asr_last_start_ms"),
            "tts_last_start_ms": metrics.get("tts_last_start_ms"),
            "asr_last_error": metrics.get("asr_last_error"),
            "tts_last_error": metrics.get("tts_last_error"),
            "last_user_activity": self._last_activity,
            "seconds_since_activity": round(time.time() - self._last_activity, 1),
            "last_wake": self._last_wake,
            "wake_source": self._wake_source,
            "wake_count": self._wake_count,
            "active_idle_seconds": self.active_idle_seconds,
            "warm_idle_seconds": self.warm_idle_seconds,
            "pending_replay": bool(self._pending_text),
            "kws_audio_connected": metrics.get("audio_connected"),
            "kws_audio_queue_size": metrics.get("audio_queue_size"),
            "kws_audio_frames_sent": metrics.get("audio_frames_sent"),
            "kws_audio_frames_dropped": metrics.get("audio_frames_dropped"),
            "kws_audio_reconnect_count": metrics.get("audio_reconnect_count"),
            "kws_events_connected": metrics.get("events_connected"),
            "kws_events_received": metrics.get("events_received"),
            "kws_events_reconnect_count": metrics.get("events_reconnect_count"),
            "updated": time.time(),
        }
        try:
            tmp = self.status_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.status_path)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"VOICE_STATE: status write failed: {e}")

    def status_dict(self) -> dict:
        return {
            "current_state": self._state.value,
            "seconds_since_activity": round(time.time() - self._last_activity, 1),
            "last_wake": self._last_wake,
            "wake_source": self._wake_source,
            "wake_count": self._wake_count,
        }

    # ------------------------------------------------------------------ startup
    def ensure_started(self) -> None:
        """在事件循环内调用一次：启动 ticker + KWS 事件订阅客户端。"""
        if self.started:
            return
        self.started = True
        self._ticker_task = asyncio.get_running_loop().create_task(self._ticker())
        logger.info(
            f"VOICE_STATE: state machine started (initial={self._state.value} "
            f"active_idle={self.active_idle_seconds:g}s warm_idle={self.warm_idle_seconds:g}s)"
        )
        from kws_events_client import KwsEventsClient  # 延迟导入避免循环

        url = os.environ.get("KWS_EVENTS_WS", "ws://127.0.0.1:8070/ws/events").strip()
        if url:
            self._events_client = KwsEventsClient(
                url=url,
                on_wake=self.handle_wake,
                on_sleep_request=self.handle_sleep_request,
            )
            asyncio.get_running_loop().create_task(self._events_client.run())

    async def stop(self) -> None:
        if self._ticker_task:
            self._ticker_task.cancel()
        if self._events_client:
            await self._events_client.stop()


# --------------------------------------------------------------------- singleton
_SM: Optional[VoiceStateMachine] = None


def get_state_machine() -> VoiceStateMachine:
    global _SM
    if _SM is None:
        _SM = VoiceStateMachine(
            active_idle_seconds=_env_float("KWS_ACTIVE_IDLE_SECONDS", 60.0),
            warm_idle_seconds=_env_float("KWS_WARM_IDLE_SECONDS", 600.0),
        )
        _SM.ensure_started()
    return _SM
