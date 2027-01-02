#!/usr/bin/env python3
"""
test_kws_core.py — sherpa-onnx KWS 核心链路测试 (CPU only)

要点 (来自官方 python-api-examples/keyword-spotter.py):
  * 音频必须以 float32 送入, 归一化到 [-1, 1]  (用 int16 直接送会静默失败 -> 零检出)
  * 音频末尾必须补 ~0.66s 静音 tail padding, 否则末尾 token 无法触发
  * 高灵敏解码: is_ready -> decode_stream -> get_result -> reset_stream

用法:
  test_kws_core.py --model-dir DIR --keywords FILE --wav a.wav [--wav b.wav] [--chunk 8|16]
"""
import argparse
import array
import os
import sys
import time
import wave

import numpy as np
import sherpa_onnx

TAIL_PADDING_SEC = 0.66


def read_wave(path):
    """返回 float32 [-1,1] 的 1-D numpy 数组与采样率"""
    with wave.open(path, "rb") as f:
        assert f.getnchannels() == 1, f"{path}: not mono ({f.getnchannels()} ch)"
        assert f.getsampwidth() == 2, f"{path}: not 16-bit ({f.getsampwidth()*8} bit)"
        sr = f.getframerate()
        raw = f.readframes(f.getnframes())
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    return a, sr


def build_spotter(model_dir, keywords, chunk, num_threads, score, threshold):
    p = lambda n: os.path.join(model_dir, n)
    kw = dict(
        tokens=p("tokens.txt"),
        encoder=p(f"encoder-epoch-13-avg-2-chunk-{chunk}-left-64.int8.onnx"),
        decoder=p(f"decoder-epoch-13-avg-2-chunk-{chunk}-left-64.onnx"),
        joiner=p(f"joiner-epoch-13-avg-2-chunk-{chunk}-left-64.int8.onnx"),
        num_threads=num_threads,
        keywords_file=keywords,
        provider="cpu",           # 强制 CPU, 不用 CUDA
        keywords_score=score,
        keywords_threshold=threshold,
    )
    return sherpa_onnx.KeywordSpotter(**kw), kw


def run_wav(spotter, wav_path):
    samples, sr = read_wave(wav_path)
    tail = np.zeros(int(TAIL_PADDING_SEC * sr), dtype=np.float32)
    stream = spotter.create_stream()
    stream.accept_waveform(sr, samples)
    stream.accept_waveform(sr, tail)
    stream.input_finished()
    results = []
    t0 = time.perf_counter()
    while spotter.is_ready(stream):
        spotter.decode_stream(stream)
        r = spotter.get_result(stream)
        if r:
            results.append(r)
            spotter.reset_stream(stream)
    proc = time.perf_counter() - t0
    dur = len(samples) / sr
    return results, dur, proc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model-dir", required=True)
    ap.add_argument("--keywords", required=True)
    ap.add_argument("--wav", action="append", default=[])
    ap.add_argument("--chunk", type=int, default=8, choices=[8, 16])
    ap.add_argument("--threads", type=int, default=1)
    ap.add_argument("--score", type=float, default=1.0)
    ap.add_argument("--threshold", type=float, default=0.25)
    args = ap.parse_args()

    print(f"sherpa_onnx version : {sherpa_onnx.__version__}")
    print(f"model dir           : {args.model_dir}")
    print(f"keywords file       : {args.keywords}")
    print(f"chunk_size          : {args.chunk}   (latency ~{args.chunk*20}ms)")
    print(f"encoder/joiner      : INT8    decoder: FP32    provider: cpu    threads: {args.threads}")
    print(f"score/threshold     : {args.score} / {args.threshold}")
    t0 = time.perf_counter()
    spotter, _ = build_spotter(args.model_dir, args.keywords, args.chunk,
                               args.threads, args.score, args.threshold)
    print(f"model load time     : {time.perf_counter()-t0:.3f}s")
    print(f"keywords            : {open(args.keywords, encoding='utf-8').read().strip()!r}")
    print("-" * 76)

    total = 0
    for w in args.wav:
        res, dur, proc = run_wav(spotter, w)
        total += len(res)
        rtf = proc / dur if dur else 0
        print(f"{os.path.basename(w):<14} dur={dur:6.2f}s proc={proc:6.3f}s RTF={rtf:5.3f} "
              f"detected={res if res else 'NONE'}")
    print("-" * 76)
    print(f"TOTAL DETECTIONS    : {total}")
    print("RESULT:", "PASS" if total > 0 else "FAIL(no keyword detected)")
    return 0 if total > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
