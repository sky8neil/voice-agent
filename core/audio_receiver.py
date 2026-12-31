"""WebRTC 音频接收器常驻守卫（Stage 5.4）。

问题链（已核实，见 docs/OPERATIONS.md §7 #9）：
  Pipecat `SmallWebRTCTrack._idle_watcher` 在「距上次 recv() 调用 ≥2s」时，会把
  aiortc `RTCRtpReceiver._enabled` 置 False 并丢弃队列旧帧；而 aiortc
  `_handle_rtp_packet()` 对 disabled 的 receiver **直接 return 丢弃 RTP 包**。
  于是长时间静默后说出的第一句话，其**开头若干包在 RTP 层被静默丢掉**，
  要等下一次 recv() 把 receiver 重新打开才能收 —— 表现为「第一次说话只唤醒了链路」。

做法（monkey-patch，不改 site-packages，可用环境变量关闭）：
  1. 音频轨道 idle 阈值设为 ∞ → receiver **常驻**，永不 idle-disable（首选方案）；
  2. 兜底自动恢复：任何路径把它关掉，≤100ms 内重新打开；
  3. 只打状态变化日志，不逐帧刷屏：
     [AUDIO] receiver active / idle / disabled / resumed / first_audio_after_idle gap=..s

回滚：环境变量 AUDIO_RECEIVER_GUARD=0，或删除 voice_agent_stage2.py 中的 install 调用。
"""

from __future__ import annotations

import asyncio
import os
import time

from loguru import logger

_ENABLED = os.getenv("AUDIO_RECEIVER_GUARD", "1").lower() not in ("0", "false", "no", "off")
_IDLE_LOG_S = 2.0   # 与 pipecat 默认 idle 阈值对齐：静默 ≥2s 记一条 idle
_WATCHDOG_S = 0.1   # 兜底检查间隔

_installed = False


def install_audio_receiver_guard() -> bool:
    """安装守卫。返回 True 表示本次生效；重复调用/被环境变量关闭返回 False。"""
    global _installed
    if not _ENABLED:
        logger.info("[AUDIO] receiver guard disabled (AUDIO_RECEIVER_GUARD=0)")
        return False
    if _installed:
        return False
    try:
        from pipecat.transports.smallwebrtc import connection as _conn
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[AUDIO] receiver guard: import failed, skipped: {type(e).__name__}: {e}")
        return False

    track_cls = getattr(_conn, "SmallWebRTCTrack", None)
    if track_cls is None:
        logger.warning("[AUDIO] receiver guard: SmallWebRTCTrack not found, skipped")
        return False

    orig_init = track_cls.__init__
    orig_recv = track_cls.recv
    orig_watcher = getattr(track_cls, "_idle_watcher", None)

    def _is_audio(track) -> bool:
        return getattr(getattr(track, "_track", None), "kind", "") == "audio"

    async def _watchdog(track) -> None:
        """兜底：外部把它 disable → 立刻恢复；顺便输出 idle 日志。不逐帧刷。"""
        try:
            while True:
                await asyncio.sleep(_WATCHDOG_S)
                inner = getattr(track, "_track", None)
                if inner is None or getattr(inner, "readyState", "live") != "live":
                    logger.info("[AUDIO] receiver closed")
                    return
                rcv = getattr(track, "_receiver", None)
                if rcv is not None and not getattr(rcv, "_enabled", True):
                    logger.warning("[AUDIO] receiver disabled (external) → re-enabling")
                    rcv._enabled = True
                    track._guard_resumes = getattr(track, "_guard_resumes", 0) + 1
                    logger.info(f"[AUDIO] receiver resumed (n={track._guard_resumes})")
                last = getattr(track, "_guard_last_frame_ts", 0.0)
                if (last and not getattr(track, "_guard_idle_logged", True)
                        and (time.time() - last) >= _IDLE_LOG_S):
                    track._guard_idle_logged = True
                    logger.info(f"[AUDIO] receiver idle (no audio for {time.time() - last:.1f}s)")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[AUDIO] receiver watchdog stopped: {type(e).__name__}: {e}")

    def _patched_init(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        orig_init(self, *args, **kwargs)
        if not _is_audio(self):
            return
        try:
            self._idle_timeout = float("inf")   # 1) 永不 idle-disable
        except Exception:  # noqa: BLE001
            pass
        self._guard_last_frame_ts = 0.0
        self._guard_idle_logged = True          # 收到第一帧前不打 idle
        self._guard_active_logged = False
        self._guard_resumes = 0
        try:
            self._guard_task = asyncio.create_task(_watchdog(self))
        except RuntimeError:
            self._guard_task = None             # 无事件循环（单测环境）
        logger.info("[AUDIO] receiver guard installed (audio track)")

    async def _patched_recv(self):  # type: ignore[no-untyped-def]
        audio = _is_audio(self)
        rcv = getattr(self, "_receiver", None)
        if audio and rcv is not None and not getattr(rcv, "_enabled", True):
            # 2) 兜底：被关掉了就立刻打开，保证本次 recv 不因 disabled 而收不到包
            rcv._enabled = True
            self._guard_resumes = getattr(self, "_guard_resumes", 0) + 1
            logger.info(f"[AUDIO] receiver resumed (n={self._guard_resumes})")
        if audio and not getattr(self, "_guard_active_logged", False):
            self._guard_active_logged = True
            logger.info("[AUDIO] receiver active")
        frame = await orig_recv(self)
        if frame is not None and audio:
            now = time.time()
            prev = getattr(self, "_guard_last_frame_ts", 0.0)
            if prev and (now - prev) >= _IDLE_LOG_S:
                logger.info(f"[AUDIO] first_audio_after_idle gap={now - prev:.2f}s")
            self._guard_last_frame_ts = now
            self._guard_idle_logged = False
        return frame

    track_cls.__init__ = _patched_init
    track_cls.recv = _patched_recv
    if orig_watcher is not None:
        async def _disabled_watcher(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            return  # 3) 彻底停用库内 idle disable（音频常驻）
        track_cls._idle_watcher = _disabled_watcher

    _installed = True
    logger.info("[AUDIO] WebRTC audio receiver guard installed (receiver stays resident)")
    return True
