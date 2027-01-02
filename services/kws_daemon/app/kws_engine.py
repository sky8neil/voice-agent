"""KWS 引擎 — sherpa-onnx KeywordSpotter 封装

铁律:
  * provider 固定 cpu, 不触碰 CUDA / P4 显存
  * 每个音频连接独立 stream (create_stream), 绝不跨客户端共享
  * 输入必须是 float32 归一化 [-1,1] 的 16kHz 单声道 PCM
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

import numpy as np
import sherpa_onnx

log = logging.getLogger("voice-kws.engine")

INT16_SCALE = 1.0 / 32768.0


class ModelNotLoadable(RuntimeError):
    pass


class KwsEngine:
    def __init__(self, settings) -> None:
        self.s = settings
        self.spotter: sherpa_onnx.KeywordSpotter | None = None
        self.load_seconds: float = 0.0
        self.provider: str = "-"
        self.ort_providers: list[str] = []
        self.precision: str = "encoder=INT8, joiner=INT8, decoder=FP32"
        self.chunk_size: int = 0
        self.model_files: dict[str, str] = {}

    # ------------------------------------------------------------------
    def load(self) -> None:
        s = self.s
        for p, name in ((s.encoder, "encoder"), (s.decoder, "decoder"),
                        (s.joiner, "joiner"), (s.tokens, "tokens"),
                        (s.keywords_file, "keywords_file")):
            if not os.path.exists(p):
                raise ModelNotLoadable(f"{name} 缺失: {p}")

        self.model_files = {
            "encoder": os.path.basename(s.encoder),
            "decoder": os.path.basename(s.decoder),
            "joiner": os.path.basename(s.joiner),
            "tokens": os.path.basename(s.tokens),
            "keywords_file": s.keywords_file,
            "lexicon": os.path.basename(s.lexicon),
        }
        # 从文件名解析 chunk 大小, 便于 /status 上报
        import re
        m = re.search(r"chunk-(\d+)-left-", s.encoder)
        self.chunk_size = int(m.group(1)) if m else 0

        log.info("loading KeywordSpotter: model=%s chunk=%s provider=%s threads=%d",
                 s.model_name, self.chunk_size, s.provider, s.num_threads)
        log.info("  encoder=%s", os.path.basename(s.encoder))
        log.info("  decoder=%s", os.path.basename(s.decoder))
        log.info("  joiner =%s", os.path.basename(s.joiner))
        log.info("  tokens =%s  keywords=%s score=%.2f threshold=%.2f",
                 os.path.basename(s.tokens), os.path.basename(s.keywords_file),
                 s.keywords_score, s.keywords_threshold)

        t0 = time.perf_counter()
        self.spotter = sherpa_onnx.KeywordSpotter(
            tokens=s.tokens,
            encoder=s.encoder,
            decoder=s.decoder,
            joiner=s.joiner,
            num_threads=s.num_threads,
            keywords_file=s.keywords_file,
            keywords_score=s.keywords_score,
            keywords_threshold=s.keywords_threshold,
            provider=s.provider,          # 固定 cpu
        )
        self.load_seconds = time.perf_counter() - t0
        self.provider = s.provider
        log.info("model loaded in %.3fs", self.load_seconds)

    # ------------------------------------------------------------------
    def new_stream(self):
        """每个音频连接一个独立 stream"""
        if self.spotter is None:
            raise ModelNotLoadable("spotter not loaded")
        stream = self.spotter.create_stream()
        log.info("kws stream created")
        return stream

    def feed(self, stream, pcm_bytes: bytes) -> list[str]:
        """送一帧 PCM s16le, 返回本次检测到的关键词列表 (通常为空)"""
        if len(pcm_bytes) % 2 != 0:
            raise ValueError(f"PCM frame length must be even (got {len(pcm_bytes)} bytes)")
        samples = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) * INT16_SCALE
        stream.accept_waveform(self.s.sample_rate, samples)
        return self._drain(stream)

    def flush(self, stream) -> list[str]:
        """输入结束: 补静音 tail padding, 让末尾 token 有机会触发"""
        pad = np.zeros(int(self.s.tail_padding_seconds * self.s.sample_rate), dtype=np.float32)
        stream.accept_waveform(self.s.sample_rate, pad)
        stream.input_finished()
        return self._drain(stream)

    def _drain(self, stream) -> list[str]:
        hits: list[str] = []
        sp = self.spotter
        while sp.is_ready(stream):
            sp.decode_stream(stream)
            r = sp.get_result(stream)
            if r:
                hits.append(r)
                sp.reset_stream(stream)   # 检测到后必须立刻 reset
        return hits

    # ------------------------------------------------------------------
    async def feed_async(self, stream, pcm_bytes: bytes) -> list[str]:
        """在独立线程里解码, 避免阻塞 asyncio 事件循环"""
        return await asyncio.to_thread(self.feed, stream, pcm_bytes)

    async def flush_async(self, stream) -> list[str]:
        return await asyncio.to_thread(self.flush, stream)
