"""
WholeResponseTextAggregator — aggregate an entire LLM response into ONE
AggregatedTextFrame so the TTS service synthesizes it as a single request.

Why: pipecat's LLMTextProcessor + TTSService sentence aggregation splits an
assistant reply at every sentence boundary (。！？) and issues one HTTP TTS
request per sentence. Our Qwen3-TTS server costs ~2.5s prefill per request,
so per-sentence requests produce an audible gap + level drop at every
punctuation mark. The TTS server is already streaming (audio chunks flow as
they are generated), so the whole reply in ONE request gives gapless audio.

Frame flow:
    LLMTextFrame (tokens)  ->  buffered
    LLMFullResponseEndFrame -> push AggregatedTextFrame(full_text, TOKEN)
                               (TOKEN bypasses sentence splitting in TTSService)
"""
from __future__ import annotations

from loguru import logger

from pipecat.frames.frames import (
    Frame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.utils.text.base_text_aggregator import Aggregation, AggregationType
from pipecat.frames.frames import AggregatedTextFrame


class WholeResponseTextAggregator(FrameProcessor):
    """Aggregate one full LLM response and emit it as a single TOKEN frame."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._buf: list[str] = []

    async def process_frame(self, frame: Frame, direction: str):
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMFullResponseStartFrame):
            self._buf = []
            await self.push_frame(frame, direction)
        elif isinstance(frame, LLMTextFrame):
            # Buffer only — do NOT forward: LLMTextFrame subclasses TextFrame,
            # and the TTS service would synthesize each token/sentence again
            # (duplicate audio). The single AggregatedTextFrame on End is the
            # only downstream synthesis trigger.
            self._buf.append(frame.text)
        elif isinstance(frame, LLMFullResponseEndFrame):
            text = "".join(self._buf).strip()
            self._buf = []
            if text:
                logger.info(
                    f"[TTS-AGG] whole response ({len(text)} chars) -> single TTS request"
                )
                agg = Aggregation(text=text, type=AggregationType.TOKEN)
                await self.push_frame(
                    AggregatedTextFrame(
                        text=agg.text,
                        aggregated_by=agg.type,
                    ),
                    FrameDirection.DOWNSTREAM,
                )
            await self.push_frame(frame, direction)
        else:
            await self.push_frame(frame, direction)
