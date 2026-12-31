"""
Stage-1 voice agent: browser WebRTC mic -> Silero VAD -> Qwen3-ASR Realtime.

No LLM / TTS yet. Transcription (interim + final) is printed to the terminal.

Run (from /opt/voice-agent):
    .venv/bin/python voice_agent.py -t webrtc --host 0.0.0.0 --port 8000

Open http://<nas>:8000/ in a browser, allow the mic, and speak.
"""
from __future__ import annotations

import sys

from loguru import logger

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import (
    EndFrame,
    Frame,
    InterimTranscriptionFrame,
    OutputTransportMessageFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker, ProcessorUnusablePolicy
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.runner.types import RunnerArguments
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.workers.runner import WorkerRunner

from qwen_realtime_stt import QwenRealtimeSTTService

VLLM_REALTIME_URL = "ws://127.0.0.1:8010/v1/realtime"
VLLM_MODEL = "qwen3-asr-rt"


class TranscriptPrinter(FrameProcessor):
    """Print interim/final transcriptions to the terminal."""

    async def process_frame(self, frame: Frame, direction: str):
        await super().process_frame(frame, direction)
        if isinstance(frame, InterimTranscriptionFrame):
            print(f"\r[interim] {frame.text}", end="", flush=True)
        elif isinstance(frame, TranscriptionFrame):
            print(f"\n[final  ] {frame.text}", flush=True)
        await self.push_frame(frame, direction)


class VADLogProcessor(FrameProcessor):
    """Log VAD start/stop to the terminal and mirror it to the browser UI.

    VAD events arrive as VADUserStartedSpeakingFrame / VADUserStoppedSpeakingFrame.
    We print [VAD] START / [VAD] STOP and also forward them to the WebRTC page
    as transport messages so they can be seen live in the UI.
    """

    async def process_frame(self, frame: Frame, direction: str):
        await super().process_frame(frame, direction)
        if isinstance(frame, VADUserStartedSpeakingFrame):
            print("[VAD] START", flush=True)
            logger.debug("VAD START")
            await self.push_frame(
                OutputTransportMessageFrame(message={"type": "vad-log", "event": "START"}),
                FrameDirection.DOWNSTREAM,
            )
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            print("[VAD] STOP", flush=True)
            logger.debug("VAD STOP")
            await self.push_frame(
                OutputTransportMessageFrame(message={"type": "vad-log", "event": "STOP"}),
                FrameDirection.DOWNSTREAM,
            )
        await self.push_frame(frame, direction)


async def run_bot(transport: BaseTransport, runner_args: RunnerArguments):
    logger.info("Starting Stage-1 Qwen3-ASR realtime voice agent (no LLM/TTS)")

    stt = QwenRealtimeSTTService(
        url=VLLM_REALTIME_URL,
        model=VLLM_MODEL,
        sample_rate=16000,
        name="QwenRealtimeSTT",
    )
    vad = VADProcessor(vad_analyzer=SileroVADAnalyzer())
    vad_log = VADLogProcessor(name="VADLog")
    printer = TranscriptPrinter(name="TranscriptPrinter")

    pipeline = Pipeline(
        [
            transport.input(),  # WebRTC mic audio
            vad,                # Silero VAD: emits start/stop speaking frames
            vad_log,            # prints [VAD] START/STOP + mirrors to browser
            stt,                # Qwen3-ASR realtime transcription
            printer,            # terminal output of interim/final text
            transport.output(),  # sends OutputTransportMessageFrame to the page
        ]
    )

    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(
            enable_metrics=False,
            enable_usage_metrics=False,
            audio_in_sample_rate=16000,
        ),
        processor_unusable_policy=ProcessorUnusablePolicy.END,
    )
    runner = WorkerRunner(handle_sigint=runner_args.handle_sigint)
    await runner.add_workers(worker)

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        logger.info("Client connected - listening for speech")

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        logger.info("Client disconnected")
        await runner.cancel()

    await runner.run()


async def bot(runner_args: RunnerArguments):
    """Bot entry point compatible with the Pipecat runner."""
    webrtc_connection: SmallWebRTCConnection = runner_args.webrtc_connection
    transport = SmallWebRTCTransport(
        webrtc_connection=webrtc_connection,
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=False,  # Stage-1: no bot audio yet
        ),
    )
    await run_bot(transport, runner_args)


if __name__ == "__main__":
    from pipecat.runner.run import main

    sys.exit(main())
