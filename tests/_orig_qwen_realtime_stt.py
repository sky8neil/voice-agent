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

try:
    from pipecat.services.websocket_service import WebsocketService
except ImportError:
    WebsocketService = None  # type: ignore

SAMPLE_RATE = 16_000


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
        self._utterance_started = False  # generation started for current utterance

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
        """Connect to the vLLM realtime endpoint at pipeline startup."""
        await super().setup(setup)
        await self._connect()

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

    async def _disconnect_websocket(self) -> None:
        self._connected = False
        self._utterance_started = False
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
                text = data.get("delta", "")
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
                text = data.get("text", "")
                # full transcript of the finished utterance
                if text:
                    await self.push_frame(
                        TranscriptionFrame(
                            text=text,
                            user_id=self._user_id,
                            timestamp=time_now_iso8601(),
                            language=None,
                            result=data,
                        )
                    )
                # reset for next utterance (commit on next speech start)
                self._utterance_started = False
            elif etype == "error":
                logger.error(f"{self} server error: {data}")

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

        if not self._utterance_started:
            # VAD 尚未确认说话：不发送，只缓存进 ring buffer（滚动保留最近 pre_roll_ms）
            self._ring += audio
            over = len(self._ring) - int(self._ring_max_bytes)
            if over > 0:
                del self._ring[:over]
            yield None
            return

        # 正常 utterance：append 给 vLLM
        await self._append_audio(audio)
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
        """Start/finalize vLLM utterances on VAD boundaries."""
        await super().process_frame(frame, direction)
        if isinstance(frame, VADUserStartedSpeakingFrame):
            # New utterance: ensure a fresh vLLM session segment. vLLM's
            # cumulative decoder re-decodes from the start of the segment, so
            # only speech within the current VAD turn should accumulate.
            self._utterance_started = False
            await self._start_utterance()
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            await self._finalize_utterance()

    async def _start_utterance(self) -> None:
        if self._websocket is None or not self._connected or self._utterance_started:
            return
        try:
            await self._websocket.send(json.dumps({"type": "input_audio_buffer.commit"}))
            self._utterance_started = True

            # Flush pre-roll：VAD 触发前缓存的音频（含句首）先发给 ASR
            preroll = bytes(self._ring)
            self._ring.clear()
            if preroll:
                await self._append_audio(preroll)
                logger.info(
                    f"{self} PRE-ROLL flushed: {_pcm_seconds(preroll)*1000:.0f}ms "
                    f"({len(preroll)} bytes) prepended to utterance"
                )
            else:
                logger.info(f"{self} PRE-ROLL empty (no pre-speech audio cached)")
            logger.info(f"{self} utterance started (commit sent)")
        except Exception as e:
            logger.warning(f"{self} start commit failed: {e}")

    async def _finalize_utterance(self) -> None:
        if self._websocket is None or not self._connected or not self._utterance_started:
            return
        try:
            await self._websocket.send(
                json.dumps({"type": "input_audio_buffer.commit", "final": True})
            )
            self._utterance_started = False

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
            logger.info(f"{self} final commit sent")
        except Exception as e:
            logger.warning(f"{self} final commit failed: {e}")
