"""
Stage-2 voice agent: WebRTC mic -> Silero VAD -> Qwen3-ASR Realtime -> LLM.

Adds an OpenAI-compatible streaming LLM to the Stage-1 pipeline:
  - The ASR final TranscriptionFrame is sent to the LLM as the user message.
  - LLM tokens are streamed and printed to the terminal in real time.
  - Multi-turn context is kept in a shared LLMContext (2nd utterance can
    reference the 1st).
  - No TTS / no bot audio output (Stage-2 scope).

Timing markers printed per turn:
  [t0] ASR final        - transcription finalized
  [t1] LLM request      - request dispatched to the LLM
  [t2] LLM first token  - first streamed token arrived
  [t3] LLM done         - response completed

LLM provider is configured through /opt/voice-agent/.env:
    LLM_BASE_URL=...   LLM_API_KEY=...   LLM_MODEL=...   LLM_SYSTEM_PROMPT=...

Run (from /opt/voice-agent):
    .venv/bin/python voice_agent_stage2.py -t webrtc --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid

from dotenv import load_dotenv
from loguru import logger

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import (
    EndFrame,
    Frame,
    InterimTranscriptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMMessagesAppendFrame,
    LLMTextFrame,
    OutputTransportMessageFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker, ProcessorUnusablePolicy
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.runner.types import RunnerArguments
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.workers.runner import WorkerRunner
from openai import AsyncOpenAI

from qwen_realtime_stt import QwenRealtimeSTTService
from qwen_tts_service import Qwen3TTSService
from whole_response_aggregator import WholeResponseTextAggregator

# --- Stage 4A: GPU Worker Supervisor (控制面) ---
# 任何导入/构造失败都不允许影响主链路
try:
    from gpu_worker_supervisor import get_supervisor
except Exception as _e:  # noqa: BLE001
    get_supervisor = None  # type: ignore
    _GPU_SUP_IMPORT_ERR = str(_e)
else:
    _GPU_SUP_IMPORT_ERR = None

# --- 方案3 Stage2: KWS 音频 tap + 状态机 + 状态门 (均为旁路, 不改变原链路) ---
from kws_audio_tap import KwsAudioTap
from voice_state_gate import VoiceStateGate
from voice_state_machine import get_state_machine
from core.controller.processors.user_turn import build_user_turn_processor  # Stage 5.2
# Stage 5.4: WebRTC 音频接收器常驻守卫（禁止 idle-disable 丢首段音频；AUDIO_RECEIVER_GUARD=0 可关）
from core.audio_receiver import install_audio_receiver_guard

install_audio_receiver_guard()

VLLM_REALTIME_URL = "ws://127.0.0.1:8010/v1/realtime"
VLLM_MODEL = "qwen3-asr-rt"

# TTS (local Qwen3-TTS streaming server)
TTS_BASE_URL = os.environ.get("TTS_BASE_URL", "http://127.0.0.1:8021").strip()
TTS_BACKEND = os.environ.get("TTS_BACKEND", "qwentts").strip()  # qwentts(量化,默认) | faster(未量化)
TTS_SPEAKER = os.environ.get("TTS_SPEAKER", "Serena").strip()
TTS_LANGUAGE = os.environ.get("TTS_LANGUAGE", "chinese").strip()
TTS_ENABLED = os.environ.get("TTS_ENABLED", "1").strip().lower() in ("1", "true", "yes")

# ---- 方案3 Stage2: KWS 集成配置 (全部可配置, 默认可一键关闭) ----
#   KWS_ENABLED=0 时 audio tap 完全不启动, 恢复原始行为
KWS_ENABLED = os.environ.get("KWS_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")
KWS_AUDIO_WS = os.environ.get("KWS_AUDIO_WS", "ws://127.0.0.1:8070/ws/audio").strip()
KWS_EVENTS_WS = os.environ.get("KWS_EVENTS_WS", "ws://127.0.0.1:8070/ws/events").strip()
KWS_QUEUE_MAX = int(os.environ.get("KWS_QUEUE_MAX", "64"))
KWS_SAMPLE_RATE = int(os.environ.get("KWS_SAMPLE_RATE", "16000"))
# 状态机 timeout 由 voice_state_machine 读取同名 env:
#   KWS_ACTIVE_IDLE_SECONDS (默认 60)  ACTIVE   -> WARM_IDLE
#   KWS_WARM_IDLE_SECONDS  (默认 600)  WARM_IDLE -> IDLE

# Load LLM config from /opt/voice-agent/.env
_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
load_dotenv(_ENV_PATH, override=True)

# ---- Primary LLM provider (opencode-go, qwen3.7-plus) ----
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "").strip()
LLM_API_KEY = os.environ.get("LLM_API_KEY", "").strip()
LLM_MODEL_NAME = os.environ.get("LLM_MODEL", "").strip()

# ---- Fallback LLM provider (commandcode, Qwen3.7-Plus) ----
LLM_FALLBACK_BASE_URL = os.environ.get("LLM_FALLBACK_BASE_URL", "").strip()
LLM_FALLBACK_API_KEY = os.environ.get("LLM_FALLBACK_API_KEY", "").strip()
LLM_FALLBACK_MODEL = os.environ.get("LLM_FALLBACK_MODEL", "").strip()

# First-token / connect timeout before triggering fallback (seconds)
LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "10"))

# Disable thinking/reasoning mode for qwen models (1/true/yes = disabled)
LLM_DISABLE_THINKING = os.environ.get(
    "LLM_DISABLE_THINKING", "true"
).strip().lower() in ("1", "true", "yes", "on")

LLM_SYSTEM_PROMPT = os.environ.get("LLM_SYSTEM_PROMPT", "").strip()

if not (LLM_BASE_URL and LLM_API_KEY and LLM_MODEL_NAME):
    logger.error(
        "Primary LLM not configured: set LLM_BASE_URL / LLM_API_KEY / LLM_MODEL in "
        f"{_ENV_PATH} (see .env.example)"
    )
    sys.exit(1)


class _Provider:
    """One OpenAI-compatible provider endpoint."""

    def __init__(self, label: str, base_url: str, api_key: str, model: str,
                 extra_headers: dict | None = None,
                 disable_thinking: bool = True):
        self.label = label
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.extra_headers = extra_headers or {}
        self.disable_thinking = disable_thinking
        self.client = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=LLM_TIMEOUT)

    def _request_kwargs(self) -> dict:
        """Extra kwargs for chat.completions.create, incl. thinking switch."""
        kwargs: dict = {}
        if self.disable_thinking:
            # qwen3.x family: skip the long reasoning preamble for voice chat
            kwargs["extra_body"] = {
                "enable_thinking": False,
                "chat_template_kwargs": {"enable_thinking": False},
            }
        return kwargs

    async def stream(self, messages: list[dict]):
        """Yield (delta_text, reasoning_text) chunks from the provider."""
        req = dict(
            model=self.model,
            messages=messages,
            stream=True,
            extra_headers=self.extra_headers,
            max_tokens=512,
        )
        req.update(self._request_kwargs())
        stream = await self.client.chat.completions.create(**req)
        async for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            text = getattr(delta, "content", None) or ""
            reasoning = getattr(delta, "reasoning_content", None) or ""
            if text or reasoning:
                yield text, reasoning


class TranscriptPrinter(FrameProcessor):
    """Print interim/final ASR transcriptions to the terminal."""

    async def process_frame(self, frame: Frame, direction: str):
        await super().process_frame(frame, direction)
        if isinstance(frame, InterimTranscriptionFrame):
            print(f"\r[asr interim] {frame.text}", end="", flush=True)
        elif isinstance(frame, TranscriptionFrame):
            print(f"\n[asr final  ] {frame.text}", flush=True)
        await self.push_frame(frame, direction)


class VADLogProcessor(FrameProcessor):
    """Log VAD start/stop to the terminal and mirror it to the browser UI."""

    async def process_frame(self, frame: Frame, direction: str):
        await super().process_frame(frame, direction)
        if isinstance(frame, VADUserStartedSpeakingFrame):
            print("[VAD] START", flush=True)
            await self.push_frame(
                OutputTransportMessageFrame(message={"type": "vad-log", "event": "START"}),
                FrameDirection.DOWNSTREAM,
            )
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            print("[VAD] STOP", flush=True)
            await self.push_frame(
                OutputTransportMessageFrame(message={"type": "vad-log", "event": "STOP"}),
                FrameDirection.DOWNSTREAM,
            )
        await self.push_frame(frame, direction)


class TurnCounter:
    """Shared mutable turn counter between UserTurnBridge and LLMResponsePrinter."""

    def __init__(self):
        self.value = 0


class UserTurnBridge(FrameProcessor):
    """Turn user input into LLM user messages (multi-turn).

    Two input paths converge here:
      - TranscriptionFrame (ASR final) from the voice pipeline
      - LLMMessagesAppendFrame (text chat from the browser UI)
    Both append to the shared context and dispatch LLMContextFrame downstream.
    """

    def __init__(self, context: LLMContext, counter: TurnCounter, **kwargs):
        super().__init__(**kwargs)
        self._context = context
        self._counter = counter

    async def process_frame(self, frame: Frame, direction: str):
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame):
            self._counter.value += 1
            turn = self._counter.value
            text = frame.text
            ts_asr = time.time()
            print(f"[turn {turn}] t0 ASR final  : {text}")
            print(f"[turn {turn}]    ASR ts      = {ts_asr:.3f}", flush=True)

            self._context.add_message({"role": "user", "content": text})
            ts_req = time.time()
            print(f"[turn {turn}] t1 LLM req    = {ts_req:.3f}", flush=True)
            await self.push_frame(
                LLMContextFrame(context=self._context),
                FrameDirection.DOWNSTREAM,
            )
        elif isinstance(frame, LLMMessagesAppendFrame):
            self._counter.value += 1
            turn = self._counter.value
            for msg in frame.messages:
                role = msg.get("role", "user")
                content = msg.get("content", "")
                if isinstance(content, list):
                    content = " ".join(
                        c.get("text", "") for c in content
                        if isinstance(c, dict) and c.get("type") == "text"
                    )
                print(f"[turn {turn}] t0 text input : [{role}] {content}")
                ts_asr = time.time()
                print(f"[turn {turn}]    ASR ts      = {ts_asr:.3f}", flush=True)
                self._context.add_message({"role": role, "content": content})
            ts_req = time.time()
            print(f"[turn {turn}] t1 LLM req    = {ts_req:.3f}", flush=True)
            await self.push_frame(
                LLMContextFrame(context=self._context),
                FrameDirection.DOWNSTREAM,
            )
        await self.push_frame(frame, direction)


class LLMResponsePrinter(FrameProcessor):
    """Stream LLM tokens to the terminal, record first-token/done times.

    Also writes the completed assistant reply back into the shared context so
    subsequent user turns have full conversation history, and mirrors the text
    to the browser UI as an RTVI bot-llm-text message.
    """

    def __init__(self, context: LLMContext, counter: TurnCounter, **kwargs):
        super().__init__(**kwargs)
        self._context = context
        self._counter = counter
        self._assistant_text = ""
        self._first_token_time: float | None = None

    def _print_timing(self, label: str, ts: float):
        turn = self._counter.value
        print(f"\n[turn {turn}] {label} = {ts:.3f}", flush=True)

    async def _send_bot_message(self, msg_type: str, text: str | None = None):
        """Send an RTVI bot-llm-* message to the browser UI."""
        message: dict = {"label": "rtvi-ai", "type": msg_type}
        if text is not None:
            message["data"] = {"text": text}
        import loguru

        loguru.logger.info(f"[BOT-MSG] sending {msg_type} text={text!r:.60}")
        await self.push_frame(
            OutputTransportMessageFrame(message=message),
            FrameDirection.DOWNSTREAM,
        )

    async def process_frame(self, frame: Frame, direction: str):
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMFullResponseStartFrame):
            self._assistant_text = ""
            self._first_token_time = None
            print(f"\n[assistant] ", end="", flush=True)
            await self._send_bot_message("bot-llm-started")
        elif isinstance(frame, LLMTextFrame):
            if self._first_token_time is None:
                self._first_token_time = time.time()
                self._print_timing("t2 first tok ", self._first_token_time)
            print(frame.text, end="", flush=True)
            self._assistant_text += frame.text
            # live-stream tokens to the UI as well
            await self._send_bot_message("bot-llm-text", frame.text)
        elif isinstance(frame, LLMFullResponseEndFrame):
            ts_done = time.time()
            self._print_timing("t3 LLM done  ", ts_done)
            await self._send_bot_message("bot-llm-stopped")
            # Persist assistant reply for multi-turn context
            if self._assistant_text.strip():
                self._context.add_message(
                    {"role": "assistant", "content": self._assistant_text.strip()}
                )
            self._assistant_text = ""
            self._first_token_time = None
        await self.push_frame(frame, direction)


class FallbackLLMProcessor(FrameProcessor):
    """Streaming LLM with provider fallback.

    Consumes LLMContextFrame; requests the primary provider (opencode-go) and,
    on timeout (> LLM_TIMEOUT s) or error, falls back to the secondary provider
    (commandcode). Streams text as LLMTextFrame between
    LLMFullResponseStartFrame / LLMFullResponseEndFrame. Reasoning content is
    suppressed (not streamed to the user).
    """

    def __init__(self, primary: _Provider, fallback: _Provider | None,
                 counter: TurnCounter, **kwargs):
        super().__init__(**kwargs)
        self._primary = primary
        self._fallback = fallback
        self._counter = counter

    def _messages_from_context(self, context: LLMContext) -> list[dict]:
        return [dict(m) for m in context.messages]

    async def _open_stream(self, provider: _Provider, messages: list[dict]):
        """Open a streaming request and return the first text chunk (or None).

        Raises provider errors immediately; the caller applies the first-token
        timeout gate around this call.
        """
        stream = await provider.client.chat.completions.create(
            model=provider.model,
            messages=messages,
            stream=True,
            extra_headers=provider.extra_headers,
            max_tokens=512,
            **provider._request_kwargs(),
        )
        async for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            text = getattr(delta, "content", None) or ""
            if text:
                return stream, text
        return stream, None

    async def _drain_stream(self, stream, first_text: str):
        """Push the first token and keep streaming until completion."""
        if first_text:
            await self.push_frame(LLMTextFrame(text=first_text), FrameDirection.DOWNSTREAM)
        async for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            text = getattr(delta, "content", None) or ""
            if text:
                await self.push_frame(LLMTextFrame(text=text), FrameDirection.DOWNSTREAM)

    async def _complete_from(self, provider: _Provider, messages: list[dict]) -> bool:
        """Full completion from one provider with first-token timeout.

        Returns True if a response was produced (fully streamed or timed out
        mid-stream after the first token), False if fallback should be tried.
        """
        # Stage 1: connect + first token must arrive within LLM_TIMEOUT seconds.
        try:
            stream, first_text = await asyncio.wait_for(
                self._open_stream(provider, messages), timeout=LLM_TIMEOUT
            )
        except asyncio.TimeoutError:
            logger.warning(f"{provider.label}: no first token within "
                           f"{LLM_TIMEOUT}s -> fallback")
            return False
        except Exception as e:
            logger.warning(f"{provider.label}: request failed: "
                           f"{type(e).__name__}: {e} -> fallback")
            return False

        if first_text is None:
            logger.warning(f"{provider.label}: empty response -> fallback")
            return False

        # Stage 2: first token arrived - stream the rest without timeout.
        try:
            await self._drain_stream(stream, first_text)
        except Exception as e:
            logger.warning(f"{provider.label}: stream interrupted: {e}")
        return True

    async def process_frame(self, frame: Frame, direction: str):
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame):
            turn = self._counter.value
            messages = self._messages_from_context(frame.context)
            await self.push_frame(LLMFullResponseStartFrame(), FrameDirection.DOWNSTREAM)
            ok = await self._complete_from(self._primary, messages)
            if not ok:
                if self._fallback is None:
                    logger.error(f"[turn {turn}] no fallback configured; giving up")
                else:
                    logger.info(f"[turn {turn}] using fallback {self._fallback.label}")
                    await self._complete_from(self._fallback, messages)
            await self.push_frame(LLMFullResponseEndFrame(), FrameDirection.DOWNSTREAM)
        else:
            await self.push_frame(frame, direction)


def build_llm_processor(primary=None, fallback=None, counter=None):
    """按 llm.backend 选择 LLM 处理器；hermes 初始化失败 → 自动回退原型。

    - backend == "hermes"：构造 HermesChatAgentClient + HermesSessionMap
      + HermesChatAgentProcessor；任何异常都记 error 并返回原 FallbackLLMProcessor
      （服务必须能起来）。
    - backend == "original"（或其它值）：返回原 FallbackLLMProcessor（行为零变化）。
    - 启动日志打印当前后端，**不打印密钥**。
    """
    backend = "original"
    try:
        from core.config import loader as _cfg

        backend = str(_cfg.get("llm.backend", "original") or "original").strip().lower()
    except Exception as e:  # noqa: BLE001 — 配置层问题绝不阻断启动
        logger.warning(f"LLM: 读取 llm.backend 失败，按 original 处理: {type(e).__name__}: {e}")
        backend = "original"

    if backend == "hermes":
        try:
            from core.config import loader as _cfg
            from gateway.adapters.hermes_chat_agent import HermesChatAgentClient
            from core.controller.processors.hermes_agent import HermesChatAgentProcessor
            from core.session.hermes_session_map import HermesSessionMap

            api_key = os.environ.get("HERMES_API_KEY", "").strip()
            if not api_key:
                raise RuntimeError("HERMES_API_KEY 未设置")

            stream = bool(_cfg.get("llm.hermes.stream", True))
            session_strategy = _cfg.get("llm.hermes.session_strategy", "per_user")
            session_map_path = _cfg.get("llm.hermes.session_map_path")
            base_url = _cfg.get("llm.hermes.base_url", "http://127.0.0.1:8642")
            agent = _cfg.get("llm.hermes.agent", "chat")
            user = _cfg.get("llm.hermes.user", "sky")

            client = HermesChatAgentClient(
                base_url=base_url,
                api_key=api_key,
                agent=agent,
                user=user,
                timeout=float(_cfg.get("llm.hermes.timeout", 120)),
            )
            session_map = HermesSessionMap(
                session_map_path,
                strategy=session_strategy,
                identity=user,
            )
            logger.info(
                f"LLM backend = hermes | base={base_url} agent={agent} "
                f"stream={stream} session_strategy={session_strategy} "
                f"session_map={session_map_path}"
            )
            return HermesChatAgentProcessor(
                client, session_map, stream=stream, name="HermesChatAgent"
            )
        except Exception as e:  # noqa: BLE001 — 初始化失败必须回退，服务要能起来
            logger.error(
                f"LLM backend=hermes 初始化失败，回退 original: "
                f"{type(e).__name__}: {e}"
            )

    logger.info(f"LLM backend = {backend}")
    return FallbackLLMProcessor(primary, fallback, counter, name="FallbackLLM")


def _stage2_observers() -> list:
    """Stage 2: 返回事件观察器列表（非侵入旁路）。

    独立成函数是为了让生产文件只出现**一行**调用，
    且失败时静默降级为空列表 —— 事件功能可以没有，语音链路必须有。
    """
    try:
        from core.controller.bootstrap import core_observers

        return core_observers()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"STAGE2: observers 不可用(降级为空): {type(e).__name__}: {e}")
        return []


async def run_bot(transport: BaseTransport, runner_args: RunnerArguments):
    logger.info(
        f"Starting Stage-2 voice agent | LLM: {LLM_MODEL_NAME} @ {LLM_BASE_URL}"
    )

    # --- ASR (unchanged from Stage 1) ---
    stt = QwenRealtimeSTTService(
        url=VLLM_REALTIME_URL,
        model=VLLM_MODEL,
        sample_rate=16000,
        name="QwenRealtimeSTT",
    )
    vad = VADProcessor(vad_analyzer=SileroVADAnalyzer())
    vad_log = VADLogProcessor(name="VADLog")
    printer = TranscriptPrinter(name="TranscriptPrinter")

    # --- Multi-turn conversation context ---
    context = LLMContext()
    if LLM_SYSTEM_PROMPT:
        context.set_messages(  # type: ignore[arg-type]
            [{"role": "system", "content": LLM_SYSTEM_PROMPT}]
        )
    counter = TurnCounter()

    # --- LLM providers (configured via .env; primary opencode-go, fallback commandcode) ---
    primary = _Provider(
        label="opencode-go",
        base_url=LLM_BASE_URL,
        api_key=LLM_API_KEY,
        model=LLM_MODEL_NAME,
        # opencode Zen/Go requires a session id per conversation
        extra_headers={"x-opencode-session": str(uuid.uuid4())},
        disable_thinking=LLM_DISABLE_THINKING,
    )
    fallback = None
    if LLM_FALLBACK_BASE_URL and LLM_FALLBACK_API_KEY and LLM_FALLBACK_MODEL:
        fallback = _Provider(
            label="commandcode",
            base_url=LLM_FALLBACK_BASE_URL,
            api_key=LLM_FALLBACK_API_KEY,
            model=LLM_FALLBACK_MODEL,
            disable_thinking=LLM_DISABLE_THINKING,
        )
    if fallback is None:
        logger.warning("No fallback LLM configured (set LLM_FALLBACK_* in .env)")

    # --- Bridges ---
    user_bridge = UserTurnBridge(context, counter, name="UserTurnBridge")
    llm_processor = build_llm_processor(primary, fallback, counter)
    llm_printer = LLMResponsePrinter(context, counter, name="LLMPrinter")

    # --- TTS (Stage-3: assistant voice out) ---
    tts_service = None
    if TTS_ENABLED:
        tts_service = Qwen3TTSService(
            base_url=TTS_BASE_URL,
            speaker=TTS_SPEAKER,
            language=TTS_LANGUAGE,
            backend=TTS_BACKEND,
            name="Qwen3TTS",
        )
        logger.info(f"TTS enabled: {TTS_BASE_URL} speaker={TTS_SPEAKER} backend={TTS_BACKEND}")
    else:
        logger.info("TTS disabled (TTS_ENABLED != 1)")

    # --- 方案3 Stage2: KWS 音频 tap (只读复制) + 状态机 + 状态门 ---
    sm = get_state_machine()          # 进程级单例: 启动 ticker + /ws/events 订阅

    # --- Stage 4A: GPU Worker Supervisor（控制面，只读；不启停任何 GPU worker）---
    try:
        if get_supervisor is not None:
            sup = get_supervisor()
            if sup is not None:
                if not sup.adopted:
                    await sup.adopt()          # 接管已在运行的 ASR/TTS（深探测）
                await sup.start_monitor()      # 周期 readiness 探测 + 状态上报
                sm.attach_supervisor(sup)      # 状态机周期日志里附带 GPU worker 状态
                logger.info(f"GPU_SUPERVISOR: attached {sup.get_status()}")
            else:
                logger.info("GPU_SUPERVISOR: not configured (disabled)")
        else:
            logger.warning(f"GPU_SUPERVISOR: import failed, skipped: {_GPU_SUP_IMPORT_ERR}")
    except Exception as _e:  # noqa: BLE001
        logger.warning(f"GPU_SUPERVISOR: attach failed (ignored): {type(_e).__name__}: {_e}")

    kws_tap = KwsAudioTap(
        url=KWS_AUDIO_WS,
        enabled=KWS_ENABLED,
        queue_max=KWS_QUEUE_MAX,
        sample_rate=KWS_SAMPLE_RATE,
        channels=1,
        sample_format="pcm_s16le",
    )
    state_gate = VoiceStateGate(sm=sm, name="VoiceStateGate")
    # Stage 5.2: Pipecat 官方 turn-taking → 原生 InterruptionFrame（失败自动降级为 None）
    user_turn = build_user_turn_processor()
    logger.info(
        f"KWS integration: enabled={KWS_ENABLED} audio={KWS_AUDIO_WS} "
        f"events={KWS_EVENTS_WS} queue_max={KWS_QUEUE_MAX} state={sm.state.value}"
    )

    pipeline_components = [
        transport.input(),   # WebRTC mic audio
        kws_tap,             # 只读复制一份 PCM 给 voice-kws (非阻塞; 失败不影响主链路)
        vad,                 # Silero VAD
        vad_log,             # [VAD] START/STOP logs
        stt,                 # Qwen3-ASR realtime
        printer,             # [asr interim/final] logs
        *([user_turn] if user_turn is not None else []),  # Stage 5.2 官方插话链路
        state_gate,          # 状态门: IDLE 时不把 ASR 结果派发给 LLM
        user_bridge,         # TranscriptionFrame -> LLM user message
        llm_processor,       # streaming LLM with fallback
        llm_printer,         # stream tokens + timing + context write-back
    ]
    if tts_service is not None:
        # Whole response -> ONE AggregatedTextFrame -> TTS single request
        # (avoids per-sentence TTS requests that cause gaps at punctuation)
        pipeline_components += [
            WholeResponseTextAggregator(name="WholeRespAgg"),
            tts_service,
        ]
    # --- Avatar 音频 tap：只转发 TTS 音频/打断/停止（非阻塞；失败仅 warn，不插）---
    try:
        from core.controller.processors.avatar_tap import build_avatar_tap

        _avatar_tap = build_avatar_tap()
        if _avatar_tap is not None:
            pipeline_components.append(_avatar_tap)
    except Exception as _e:  # noqa: BLE001
        logger.warning(f"AVATAR_TAP: insert failed (ignored): {type(_e).__name__}: {_e}")
    pipeline_components.append(transport.output())  # audio out + vad-log messages

    pipeline = Pipeline(pipeline_components)

    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(
            enable_metrics=False,
            enable_usage_metrics=False,
            audio_in_sample_rate=16000,
        ),
        processor_unusable_policy=ProcessorUnusablePolicy.END,
        # --- Stage 2: 事件旁路观察（非侵入）----------------------------------
        # 使用 Pipecat 1.8.1 官方 observer API：不新增/修改任何处理器，
        # 不改变 pipeline 结构与帧时序。observer 内部异常全部吞掉，
        # 失败时 core_observers() 返回 []，pipeline 照常建立。
        observers=_stage2_observers(),
    )
    runner = WorkerRunner(handle_sigint=runner_args.handle_sigint)
    await runner.add_workers(worker)

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        logger.info("Client connected - listening for speech")
        try:  # Stage 2: 广播 session 事件（失败不影响语音）
            from core.controller.bootstrap import emit_session_event

            emit_session_event("connected", client)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"STAGE2: emit connected ignored: {type(e).__name__}: {e}")

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        logger.info("Client disconnected")
        try:  # Stage 2: 先广播再 cancel，保证事件能发出去
            from core.controller.bootstrap import emit_session_event

            emit_session_event("disconnected", client)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"STAGE2: emit disconnected ignored: {type(e).__name__}: {e}")
        await runner.cancel()

    await runner.run()


async def bot(runner_args: RunnerArguments):
    """Bot entry point compatible with the Pipecat runner."""
    webrtc_connection: SmallWebRTCConnection = runner_args.webrtc_connection
    transport = SmallWebRTCTransport(
        webrtc_connection=webrtc_connection,
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,  # Stage-3: bot audio out via Qwen3-TTS
            audio_out_sample_rate=24000,  # matches Qwen3-TTS output
        ),
    )
    await run_bot(transport, runner_args)


if __name__ == "__main__":
    from pipecat.runner.run import app, main

    # --- Stage4A-prep A: GPU supervisor 进程级常驻（零连接也持续监控）-------------
    # 使用 pipecat.runner.run **显式导出** 的 app 扩展点（其 docstring 明确支持
    # "Import this to add custom routes from other packages before calling main()"），
    # 因此**不需要修改 Pipecat 包**。
    # Starlette 的 _DefaultLifespan 会被 pipecat 的 _add_lifespan_to_app 组合保留，
    # 所以这里注册的 startup handler 会在 uvicorn 启动时被调用。
    # run_bot 内的挂接仍保留作为兜底（幂等，不重复创建监控任务）。
    try:
        from contextlib import asynccontextmanager

        async def _boot_gpu_supervisor() -> None:
            try:
                sup = get_supervisor()
                if sup is None:
                    logger.info("GPU_SUPERVISOR: not configured at startup")
                    return
                await sup.adopt()
                await sup.start_monitor()
                get_state_machine().attach_supervisor(sup)
                logger.info(
                    "GPU_SUPERVISOR: process-level monitor started "
                    "(no client connection needed)"
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    f"GPU_SUPERVISOR: startup attach failed (ignored): "
                    f"{type(e).__name__}: {e}"
                )

        # FastAPI 0.141 已移除 add_event_handler/on_event，只能用 lifespan。
        # 采用与 pipecat 自身 _add_lifespan_to_app 相同的**组合**方式：
        # 先把已有 lifespan（此时是 Starlette 的 _DefaultLifespan）包一层，
        # pipecat 稍后还会再与我们的组合（它检测到已有 lifespan 会继续嵌套）。
        _existing_lifespan = app.router.lifespan_context

        @asynccontextmanager
        async def _lifespan_with_supervisor(app_obj):
            await _boot_gpu_supervisor()          # 进程启动即执行（零连接）
            # --- Stage 2: EventBus / TTS 观察器 / 只读 Gateway（失败仅记日志）---
            try:
                from core.controller.bootstrap import boot_stage2

                await boot_stage2(app_obj)
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    f"STAGE2: boot_stage2 failed (ignored, 语音不受影响): "
                    f"{type(e).__name__}: {e}"
                )
            async with _existing_lifespan(app_obj):
                yield

        app.router.lifespan_context = _lifespan_with_supervisor
        logger.info("GPU_SUPERVISOR: registered process-level startup hook (lifespan)")
    except Exception as e:  # noqa: BLE001
        logger.warning(
            f"GPU_SUPERVISOR: cannot register startup hook (fallback to run_bot): {e}"
        )

    # --- Stage4B: localhost-only 控制入口 ------------------------------------
    # 由 controller **自己**提供 stop/start，避免跨进程与 auto_recover 互相拆台。
    # 默认关闭；逐请求校验客户端必须是 loopback。不开放公网。
    try:
        from gpu_worker_control import build_router

        _ctrl_router = build_router(get_supervisor)
        if _ctrl_router is not None:
            app.include_router(_ctrl_router)
            logger.info("GPU_CONTROL: control API enabled (loopback only)")
        else:
            logger.info("GPU_CONTROL: control API not enabled")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"GPU_CONTROL: cannot register control API (ignored): {e}")

    # --- Avatar 控制面：loopback-only；失败仅 warn，不影响 Core 启动 ---
    try:
        from avatar.api import build_avatar_router
        from avatar.manager import get_avatar_renderer

        _avatar_router = build_avatar_router(get_avatar_renderer)
        if _avatar_router is not None:
            app.include_router(_avatar_router)
            logger.info("AVATAR_API: enabled (loopback only)")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"AVATAR_API: cannot register (ignored): {e}")

    sys.exit(main())
