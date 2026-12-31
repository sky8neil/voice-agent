"""
QwenRealtimeSTTService — Pipecat STT service for vLLM Qwen3-ASR Realtime API.

Connects to a vLLM server's `/v1/realtime` WebSocket endpoint and implements
the vLLM realtime protocol:

    session.update -> input_audio_buffer.append (PCM16/16kHz/mono/base64)
                      input_audio_buffer.commit (start)
                      input_audio_buffer.commit {final: true} (end)

Incoming server events are mapped to Pipecat frames:
    transcription.delta  -> InterimTranscriptionFrame
    transcription.done   -> TranscriptionFrame

Stage-1 usage: browser WebRTC mic -> Silero VAD -> this STT -> terminal print.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time

import numpy as np
from loguru import logger

from pipecat.frames.frames import (
    Frame,
    InterimTranscriptionFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.services.stt_service import WebsocketSTTService
from pipecat.services.settings import STTSettings
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601

_ASR_LANG_PREAMBLE_RE = re.compile(
    r"^\s*language\s+[A-Za-z\u4e00-\u9fff_-]{2,20}\s*[，,。.:：、]?\s*",
    re.IGNORECASE,
)


def _strip_lang_preamble(text: str) -> str:
    """剥掉 Qwen3-ASR 把「识别到的语言」当正文吐出的前缀（如 'language Chinese'）。

    该前缀单独成段时会变成一个空语义 final，触发无意义的 LLM turn。
    剥掉后若为空，调用方现有的 `if text:` 判断会自动跳过出帧。
    """
    if not text:
        return text
    cleaned = _ASR_LANG_PREAMBLE_RE.sub("", text, count=1).strip()
    if cleaned != text.strip():
        logger.debug(f"asr language preamble stripped: {text[:40]!r} -> {cleaned[:40]!r}")
    return cleaned


try:
    from pipecat.services.websocket_service import WebsocketService
except ImportError:
    WebsocketService = None  # type: ignore

SAMPLE_RATE = 16_000

# ---- 分段状态机状态 (Stage3 竞态修复) --------------------------------------
_SEG_IDLE = "IDLE"                    # 无在途段
_SEG_PENDING = "PENDING"              # VAD 已 START，但上一段 done 未回，音频暂存中
_SEG_RECEIVING = "RECEIVING"          # 段已开（start commit 已发），正在 append
_SEG_AWAITING_DONE = "AWAITING_DONE"  # final commit 已发，等待服务端 done


def _pcm_seconds(data: bytes) -> float:
    """PCM16 mono @16kHz → 时长（秒）。"""
    return len(data) / 2 / SAMPLE_RATE


class QwenRealtimeSTTService(WebsocketSTTService):
    """STT service speaking the vLLM Qwen3-ASR realtime WebSocket protocol."""

    def __init__(
        self,
        *,
        url: str = "ws://127.0.0.1:8010/v1/realtime",
        model: str = "qwen3-asr-rt",
        sample_rate: int = SAMPLE_RATE,
        pre_roll_ms: int | None = None,
        **kwargs,
    ):
        super().__init__(
            sample_rate=sample_rate,
            audio_passthrough=True,
            # Qwen realtime endpoint has no keepalive notion; silence would be
            # transcribed as noise, so disable inherited keepalive entirely.
            keepalive_timeout=None,
            settings=STTSettings(model=model, language=Language.ZH),
            **kwargs,
        )
        self._url = url
        self._model = model
        self._connected = False
        self._receive_task = None
        self._session_ready = asyncio.Event()
        # ---- Stage4C G1/G3: 外层链路自愈（ASR 停机期间会话必须存活）----------
        # 背景: pipecat 自带的重连有次数上限, 无法跨 ASR 冷启动窗口(实测/预期数十秒)。
        # 因此这里加一层"只要没连上就一直重试"的守护任务, 且 setup() 失败不再致命。
        self._link_task: asyncio.Task | None = None
        self._link_shutdown = False
        self._reconnect_attempts = 0
        self._reconnect_max_window = float(
            os.environ.get("ASR_RECONNECT_MAX_WINDOW", "600"))
        self._reconnect_backoff_max = float(
            os.environ.get("ASR_RECONNECT_BACKOFF_MAX", "30"))
        self._reconnect_poll = float(os.environ.get("ASR_RECONNECT_POLL", "2"))
        self._link_up_count = 0
        self._link_down_count = 0

        # ---- 分段状态机 (Stage3 竞态修复) ----------------------------------
        # 实测协议事实（见 docs/ASR_RACE_FIX.md）:
        #   (1) 必须先发 `commit`(start) 服务器才会对该段音频出转写；
        #       完全不发 start commit 时服务器【一个字符都不出】。
        #   (2) 服务器只在收到 `commit {final:true}` 之后才回 delta+done，
        #       并有 ~250-300ms 解码延迟。
        #   (3) **在上一段的 done 返回之前发送新的 start commit，服务器会静默
        #       丢弃新段**（一个字符都不出）。这就是尾句丢失的真正机制：
        #         VAD 对句中短停顿会立刻给出 STOP，紧接着给出 START，
        #         于是新段的 start commit 与上一段的 final commit 几乎同刻发出。
        #
        # 因此唯一正确的客户端做法是【串行化】：同一时刻只允许一个在途段，
        # 上一段 done 未回来之前不开新段，把新段音频暂存，done 到达后立刻补开。
        # 这不是"sleep 掩盖 race"，而是遵守服务器契约的显式状态机。
        import os as _os

        self._seg_state = _SEG_IDLE
        self._seg_seq = 0
        self._pending_pcm = bytearray()     # PENDING 期间暂存的音频
        self._pending_final = False         # PENDING 期间 VAD 已 STOP
        self._pending_since = 0.0           # 进入 PENDING 的时刻
        self._awaiting_seq = 0              # 正在等待 done 的段号
        self._asr_done_count = 0            # 收到的 done 总数（诊断）
        self._final_commit_count = 0        # 已发出的 final commit 总数（诊断）
        self._last_final_text: str | None = None
        self._dup_done_dropped = 0
        self._pending_timeout = (
            float(_os.environ.get("ASR_SEGMENT_DONE_TIMEOUT_MS", "1500")) / 1000.0
        )
        self._pending_max_bytes = int(3.0 * SAMPLE_RATE * 2)  # 最多暂存 3s

        # ---- Pre-roll ring buffer (句首丢失修复) ----
        # VAD 判定 speech_started 需要 ~250-350ms（Silero 512 帧 + start_secs 0.2s +
        # 状态广播延迟），此窗口内到达的音频若直接丢弃会丢掉句首 2-3 字。
        # ring buffer 持续缓存最近 pre_roll_ms 的 PCM；VAD start 触发时把缓存
        # 内容 prepend 发送给 ASR，再继续实时流。
        import os as _os

        if pre_roll_ms is None:
            try:
                pre_roll_ms = int(_os.environ.get("ASR_PRE_ROLL_MS", "600"))
            except ValueError:
                pre_roll_ms = 600
        self._pre_roll_ms = max(0, pre_roll_ms)
        self._ring_max_bytes = (
            self._pre_roll_ms / 1000.0 * SAMPLE_RATE * 2  # PCM16 mono
        )
        self._ring = bytearray()          # 非 utterance 期间缓存的 pre-roll PCM
        self._utterance_pcm = bytearray()  # 当前 utterance 实际发送的完整 PCM（debug 用）

    # ---- WebSocket plumbing (WebsocketSTTService abstract methods) ----

    async def setup(self, setup):
        """Connect to the vLLM realtime endpoint at pipeline startup.

        Stage4C G3：**连接失败不再致命**。
        原实现直接 `await self._connect()`（内部 raise），导致 ASR 停机期间
        新建的浏览器会话会在 setup 阶段直接失败、连不上。
        现在改为：失败只记录 + 启动后台链路守护，pipe 仍可正常建立，
        ASR 恢复后由守护任务自动接回。
        """
        await super().setup(setup)
        try:
            await self._connect()
        except Exception as e:  # noqa: BLE001
            self._connected = False
            logger.warning(
                f"{self} ASR initial connect FAILED (non-fatal, G3): "
                f"{type(e).__name__}: {e} -- background link supervisor will retry"
            )
        self._ensure_link_supervisor()

    async def _connect(self):
        """Establish the vLLM websocket and start the receive loop."""
        await super()._connect()
        await self._connect_websocket()
        if self._websocket and not self._receive_task:
            self._receive_task = self.create_task(
                self._receive_task_handler(self._report_error)
            )

    async def _connect_websocket(self) -> None:
        logger.debug(f"{self} connecting to {self._url}")
        try:
            self._websocket = await self._websocket_connect(self._url)
            self._connected = True
            await self._call_event_handler("on_connected")
            # vLLM sends session.created immediately upon connect; wait for it
            # before sending session.update so ordering is deterministic.
            first = json.loads(await asyncio.wait_for(self._websocket.recv(), timeout=10))
            logger.debug(f"{self} first event: {first.get('type')}")
            if first.get("type") != "session.created":
                logger.warning(f"{self} expected session.created, got {first.get('type')}")
            await self._websocket.send(
                json.dumps(
                    {
                        "type": "session.update",
                        "model": self._model,
                        "modalities": ["text"],
                    }
                )
            )
            logger.info(f"{self} connected, model={self._model}")
        except Exception as e:
            self._connected = False
            raise


    # ---- Stage4C G1: 外层链路自愈 ----------------------------------------
    def _ensure_link_supervisor(self) -> None:
        try:
            if self._link_task is not None and not self._link_task.done():
                return
            self._link_shutdown = False
            self._link_task = self.create_task(
                self._link_supervisor(), name="asr-link-supervisor"
            )
            logger.info(f"{self} link supervisor started "
                        f"(window={self._reconnect_max_window}s "
                        f"backoff_max={self._reconnect_backoff_max}s)")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"{self} cannot start link supervisor: {e}")

    def _backoff(self, attempt: int) -> float:
        return min(2 ** max(0, attempt - 1), self._reconnect_backoff_max)

    async def _link_supervisor(self) -> None:
        """只要未连接就持续重连（指数退避），绝不抛出、绝不影响 pipeline。"""
        started = time.time()
        while not self._link_shutdown:
            try:
                await asyncio.sleep(self._reconnect_poll)
                if self._connected and self._websocket is not None:
                    if self._reconnect_attempts:
                        logger.info(f"{self} ASR link UP after "
                                    f"{self._reconnect_attempts} attempt(s), "
                                    f"{time.time() - started:.1f}s")
                        self._reconnect_attempts = 0
                    started = time.time()
                    continue
                # 未连接 -> 尝试重连
                if (time.time() - started) > self._reconnect_max_window:
                    logger.error(f"{self} ASR link still down after "
                                 f"{self._reconnect_max_window}s, keep retrying anyway "
                                 f"(窗口可配 ASR_RECONNECT_MAX_WINDOW)")
                    started = time.time()
                self._reconnect_attempts += 1
                n = self._reconnect_attempts
                wait = self._backoff(n)
                if n == 1 or n % 5 == 0:
                    logger.warning(f"{self} ASR link DOWN -> reconnect attempt #{n} "
                                   f"(next backoff {wait:.0f}s)")
                # 关掉可能半死的旧 ws
                try:
                    if self._websocket is not None:
                        await self._websocket.close()
                except Exception:  # noqa: BLE001
                    pass
                self._websocket = None
                self._connected = False
                self._link_down_count += 1
                try:
                    await self._connect()
                    logger.info(f"{self} ASR reconnected OK (attempt #{n})")
                    self._link_up_count += 1
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"{self} ASR reconnect #{n} failed: "
                                 f"{type(e).__name__}: {e}")
                    await asyncio.sleep(wait)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning(f"{self} link supervisor loop error (ignored): "
                               f"{type(e).__name__}: {e}")
                await asyncio.sleep(2)

    async def _link_shutdown_now(self) -> None:
        self._link_shutdown = True
        t = self._link_task
        if t is not None and not t.done():
            try:
                await self.cancel_task(t)
            except Exception:  # noqa: BLE001
                pass

    async def cleanup(self):
        await self._link_shutdown_now()
        try:
            await super().cleanup()
        except Exception as e:  # noqa: BLE001
            logger.debug(f"{self} cleanup: {e}")

    async def _disconnect_websocket(self) -> None:
        self._connected = False
        # 重置分段状态：断线后不允许残留"半途"的段（避免死锁）
        self._seg_state = _SEG_IDLE
        self._pending_pcm.clear()
        self._pending_final = False
        self._awaiting_seq = 0
        self._ring.clear()
        self._utterance_pcm.clear()
        if self._websocket is not None:
            try:
                await self._websocket.close()
            except Exception:
                pass
            self._websocket = None
        await self._call_event_handler("on_disconnected")

    async def _receive_messages(self) -> None:
        """Read server messages and translate them to Pipecat frames."""
        assert self._websocket is not None
        async for raw in self._websocket:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            etype = data.get("type")
            if etype == "transcription.delta":
                text = _strip_lang_preamble(data.get("delta", ""))
                if text:
                    await self.push_frame(
                        InterimTranscriptionFrame(
                            text=text,
                            user_id=self._user_id,
                            timestamp=time_now_iso8601(),
                            language=None,
                            result=data,
                        )
                    )
            elif etype == "transcription.done":
                await self._handle_transcription_done(data)
            elif etype == "error":
                logger.error(f"{self} server error: {data}")

    async def _handle_transcription_done(self, data: dict) -> None:
        """处理服务端一段完整转写，并驱动分段状态机前进。

        **不再用 done 去"关闭"段**（这是原 race 的根源），而是：
          AWAITING_DONE -> IDLE，然后若已有 PENDING 内容则立刻补开新段。
        """
        self._asr_done_count += 1
        text = _strip_lang_preamble(data.get("text", ""))

        # 判定是否为"本次期待"的 done：用独立的 _awaiting_seq（有在途 final commit），
        # 而不是看 _seg_state —— 因为 VAD 可能已把状态推进到 PENDING。
        was_awaiting = self._awaiting_seq != 0
        if was_awaiting:
            seg = self._awaiting_seq
            self._awaiting_seq = 0
            if self._seg_state in (_SEG_AWAITING_DONE, _SEG_PENDING):
                self._seg_state = _SEG_IDLE
            logger.debug(
                f"{self} done for segment#{seg} "
                f"(finalized={self._final_commit_count} done={self._asr_done_count})"
            )

        if text:
            # 去重：非本次期待且文本与上次完全相同 -> 忽略（防 LLM 收到重复用户消息）
            if not was_awaiting and text == self._last_final_text:
                self._dup_done_dropped += 1
                logger.warning(
                    f"{self} duplicate transcription.done ignored "
                    f"(state={self._seg_state}, text={text[:20]!r}, "
                    f"dropped={self._dup_done_dropped})"
                )
            else:
                self._last_final_text = text
                await self.push_frame(
                    TranscriptionFrame(
                        text=text,
                        user_id=self._user_id,
                        timestamp=time_now_iso8601(),
                        language=None,
                        result=data,
                    )
                )

        # done 之后若还有被暂存的下一段 -> 立刻补开并把暂存音频补发给 ASR
        if self._seg_state == _SEG_IDLE and (self._pending_pcm or self._pending_final):
            await self._flush_pending_if_any()

    # ---- Audio streaming (STTService abstract method) ----

    async def run_stt(self, audio: bytes):
        """Encode PCM16 audio and append it to the vLLM realtime buffer.

        The utterance-start commit is sent from `process_frame` on
        VADUserStartedSpeakingFrame. Audio arriving BEFORE the VAD confirms
        speech (the ~250-350ms window containing the utterance onset) is
        cached in a ring buffer instead of being dropped; on speech start the
        cached pre-roll is flushed to vLLM first, then live audio streams.
        """
        if self._websocket is None or not self._connected:
            yield None
            return

        # 每次收到音频帧顺便检查 PENDING 是否超时（20ms 一次的轻量轮询，
        # 不引入额外 task/timer；避免 done 永不到达时死锁）
        await self._maybe_expire_pending()

        if self._seg_state == _SEG_RECEIVING:
            await self._append_audio(audio)          # 段已开 -> 正常送 ASR
        elif self._seg_state == _SEG_PENDING:
            # 上一段 done 未回，暂存本段音频（有上限，防无限增长）
            self._pending_pcm += audio
            over = len(self._pending_pcm) - self._pending_max_bytes
            if over > 0:
                del self._pending_pcm[:over]
                logger.warning(f"{self} PENDING buffer overflow, dropped {over} bytes")
        elif self._seg_state == _SEG_AWAITING_DONE:
            # 本段 final commit 已发，等 done；此间不应有新音频被算进本段，
            # 但也绝不能丢 -> 暂存，done 后作为下一段发送
            self._pending_pcm += audio
            over = len(self._pending_pcm) - self._pending_max_bytes
            if over > 0:
                del self._pending_pcm[:over]
        else:
            # IDLE：VAD 尚未确认说话 -> 只缓存 pre-roll（滚动）
            self._ring += audio
            over = len(self._ring) - int(self._ring_max_bytes)
            if over > 0:
                del self._ring[:over]
        yield None

    async def _append_audio(self, audio: bytes) -> None:
        """发送一段 PCM 给 vLLM，并记入 utterance 完整缓冲（debug 用）。"""
        self._utterance_pcm += audio
        try:
            b64 = base64.b64encode(audio).decode("utf-8")
            await self._websocket.send(
                json.dumps({"type": "input_audio_buffer.append", "audio": b64})
            )
        except Exception as e:
            logger.warning(f"{self} send failed: {e}")

    # ---- Turn handling ----

    async def process_frame(self, frame: Frame, direction: str):
        """由 VAD 边界驱动分段状态机。

          VAD START -> IDLE 时开新段；AWAITING_DONE 时进入 PENDING（暂存音频）
          VAD STOP  -> RECEIVING 时发唯一 final commit；PENDING 时记为"待结"
        """
        await super().process_frame(frame, direction)
        if isinstance(frame, VADUserStartedSpeakingFrame):
            await self._on_vad_start()
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            await self._on_vad_stop()

    async def _on_vad_start(self) -> None:
        if self._websocket is None or not self._connected:
            return
        if self._seg_state == _SEG_IDLE:
            await self._open_segment()
        elif self._seg_state == _SEG_AWAITING_DONE:
            # 关键：上一段 done 还没回来，此时若发 start commit 会被服务器
            # 静默丢弃整个新段。因此进入 PENDING，先暂存音频，done 到达后补开。
            self._seg_state = _SEG_PENDING
            self._pending_since = time.monotonic()
            logger.info(
                f"{self} VAD START while awaiting done for segment#{self._awaiting_seq}; "
                f"audio buffered (PENDING)"
            )
        elif self._seg_state == _SEG_PENDING:
            pass  # 已在暂存
        else:  # RECEIVING：VAD 抖动重复 START -> 沿用本段
            logger.debug(f"{self} VAD START while RECEIVING segment#{self._seg_seq}; ignored")

    async def _on_vad_stop(self) -> None:
        if self._seg_state == _SEG_PENDING:
            # 用户已停，但段还没能开起来 -> 一旦开段就立即收尾
            self._pending_final = True
            logger.info(f"{self} VAD STOP while PENDING; will finalize right after open")
        await self._finalize_utterance()

    async def _open_segment(self) -> None:
        """开启新段：发 start commit，并把 pre-roll + 暂存音频按顺序补发。"""
        if self._websocket is None or not self._connected:
            return
        if self._seg_state != _SEG_IDLE:
            return
        self._seg_seq += 1
        try:
            await self._websocket.send(json.dumps({"type": "input_audio_buffer.commit"}))
            self._seg_state = _SEG_RECEIVING
            self._awaiting_seq = self._seg_seq

            preroll = bytes(self._ring)
            self._ring.clear()
            if preroll:
                await self._append_audio(preroll)
                logger.info(
                    f"{self} PRE-ROLL flushed: {_pcm_seconds(preroll)*1000:.0f}ms "
                    f"({len(preroll)} bytes) prepended to utterance"
                )
            logger.info(f"{self} segment#{self._seg_seq} started (start commit sent)")
        except Exception as e:
            self._seg_state = _SEG_IDLE
            logger.warning(f"{self} start commit failed: {e}")

    async def _flush_pending_if_any(self) -> None:
        """done 到达后立刻补开被暂存的段，把暂存音频全部补发给 ASR。"""
        if self._seg_state != _SEG_IDLE or not self._pending_pcm and not self._pending_final:
            return
        await self._open_segment()
        if self._seg_state != _SEG_RECEIVING:
            return
        buf = bytes(self._pending_pcm)
        self._pending_pcm.clear()
        if buf:
            await self._append_audio(buf)
            logger.info(
                f"{self} PENDING buffer flushed to segment#{self._seg_seq}: "
                f"{_pcm_seconds(buf)*1000:.0f}ms ({len(buf)} bytes)"
            )
        if self._pending_final:
            self._pending_final = False
            await self._finalize_utterance()

    async def _maybe_expire_pending(self) -> None:
        """PENDING 超时保护：服务器 done 若迟迟不来，也必须在有界时间内开段，
        否则用户语音会一直堆在暂存里（不死锁，且不靠固定 sleep）。"""
        if self._seg_state != _SEG_PENDING:
            return
        waited = time.monotonic() - self._pending_since
        if waited < self._pending_timeout:
            return
        logger.warning(
            f"{self} PENDING timeout after {waited*1000:.0f}ms "
            f"(no done for segment#{self._awaiting_seq}); opening segment anyway"
        )
        self._seg_state = _SEG_IDLE
        self._awaiting_seq = 0
        await self._flush_pending_if_any()

    async def _finalize_utterance(self) -> None:
        """VAD 说话结束 -> 为当前段发送唯一的 final commit（exactly-once）。

        只在 `_SEG_RECEIVING` 下发送，并且发送后立即转入 AWAITING_DONE，
        因此重复 VAD STOP / 迟到 done / 缺失 done 都不会漏发或多发。
        """
        if self._websocket is None or not self._connected:
            return
        if self._seg_state != _SEG_RECEIVING:
            return  # 无在途段 / 已在等 done -> 不重复提交
        try:
            await self._websocket.send(
                json.dumps({"type": "input_audio_buffer.commit", "final": True})
            )
            self._seg_state = _SEG_AWAITING_DONE
            self._final_commit_count += 1

            # debug：保存本句实际发送给 ASR 的完整 PCM（16k mono PCM16）
            sent = bytes(self._utterance_pcm)
            self._utterance_pcm.clear()
            self._ring.clear()  # 不把句尾带进下一句 pre-roll
            if sent:
                try:
                    import wave as _wave

                    with _wave.open("/tmp/asr_debug.wav", "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(SAMPLE_RATE)
                        wf.writeframes(sent)
                    logger.info(
                        f"{self} DEBUG: /tmp/asr_debug.wav = {_pcm_seconds(sent)*1000:.0f}ms "
                        f"({len(sent)} bytes) actually sent to ASR this utterance"
                    )
                except Exception as e:
                    logger.warning(f"{self} debug wav save failed: {e}")
            logger.info(
                f"{self} segment#{self._seg_seq} final commit sent "
                f"(state=AWAITING_DONE finalized={self._final_commit_count} "
                f"done={self._asr_done_count} pending_buffered={len(self._pending_pcm)})"
            )
        except Exception as e:
            logger.warning(f"{self} final commit failed: {e}")
