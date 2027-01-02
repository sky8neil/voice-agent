#!/usr/bin/env python3
"""Phase 4.3.2 独立 ONNX Runtime Profiling 验收脚本（不进入生产启动路径）。

对 lang 的 model.onnx 与 feather_hubert.onnx 开启 SessionOptions.enable_profiling，
按真实输入形状跑若干帧，解析 ORT profile JSON，统计每个模型在
CUDAExecutionProvider vs CPUExecutionProvider 上的算子数量与耗时占比。

用法（GPU）:
  LD_LIBRARY_PATH=".../nvidia/cudnn/lib:.../nvidia/cublas/lib" CUDA_VISIBLE_DEVICES=0 \
    .venvs/avatar-gpu/bin/python tools/verify_avatar_ort_profile.py --device cuda

用法（CPU 参考）:
  .venv/bin/python tools/verify_avatar_ort_profile.py --device cpu
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402
import onnxruntime as ort  # noqa: E402

DEFAULT_DATA_DIR = os.environ.get("VOICE_AVATAR_DATA_DIR") or "/opt/voice-agent-data/avatars"


def _resolve_lang_paths(avatar: str, data_root: str):
    """不依赖 pyyaml/loguru：直接读取 profile manifest.yaml 的 model/audio_encoder 路径。"""
    profile_dir = os.path.join(data_root, "profiles", avatar)
    manifest_path = os.path.join(profile_dir, "manifest.yaml")
    if not os.path.isfile(manifest_path):
        raise FileNotFoundError(f"manifest not found: {manifest_path}")
    section = None
    section_indent = 0
    found = {}
    with open(manifest_path, encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\r\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(line) - len(line.lstrip(" "))
            if indent == 0 and stripped.endswith(":"):
                section = stripped[:-1].strip()
                section_indent = indent
                continue
            if indent == 0:
                section = None
                continue
            if section in ("model", "audio_encoder") and indent > section_indent:
                if stripped.startswith("path:"):
                    found[section] = stripped.split(":", 1)[1].strip().strip("'\"")
    model_rel = found.get("model")
    audio_rel = found.get("audio_encoder")
    if not model_rel or not audio_rel:
        raise ValueError(f"model/audio_encoder path missing in {manifest_path}")
    return (model_rel if os.path.isabs(model_rel) else os.path.join(profile_dir, model_rel),
            audio_rel if os.path.isabs(audio_rel) else os.path.join(profile_dir, audio_rel))


def _feed_for(session, *, samples: int = 4000):
    rng = np.random.default_rng(1234)
    feeds = {}
    for inp in session.get_inputs():
        shape = []
        for idx, dim in enumerate(inp.shape):
            if isinstance(dim, int) and dim > 0:
                shape.append(dim)
            else:
                shape.append(samples if idx == 1 else 1)
        if inp.name == "waveform":
            shape = [1, samples]
        if inp.type == "tensor(float)":
            feeds[inp.name] = rng.standard_normal(shape).astype(np.float32) * 0.01
        elif inp.type == "tensor(int64)":
            feeds[inp.name] = np.zeros(shape, dtype=np.int64)
        else:
            raise RuntimeError(f"unsupported input type {inp.type} for {inp.name}")
    return feeds


def _profile_model(model_path: str, *, device: str, frames: int, profile_dir: str, tag: str) -> dict:
    opts = ort.SessionOptions()
    opts.enable_profiling = True
    opts.profile_file_prefix = os.path.join(profile_dir, tag)
    opts.intra_op_num_threads = 2
    providers = ["CUDAExecutionProvider"] if device == "cuda" else ["CPUExecutionProvider"]
    sess = ort.InferenceSession(model_path, sess_options=opts, providers=providers)
    actual = list(sess.get_providers())
    if device == "cuda" and (not actual or actual[0] != "CUDAExecutionProvider"):
        raise RuntimeError(f"CUDA requested but session providers={actual!r}")
    if device == "cpu" and (not actual or actual[0] != "CPUExecutionProvider"):
        raise RuntimeError(f"CPU requested but session providers={actual!r}")

    feeds = _feed_for(sess)
    for _ in range(max(1, frames)):
        sess.run(None, feeds)
    profile_path = sess.end_profiling()

    with open(profile_path, encoding="utf-8") as f:
        events = json.load(f)
    counts: Counter = Counter()
    durations_us: Counter = Counter()
    for ev in events:
        args = ev.get("args") or {}
        provider = args.get("provider")
        if ev.get("cat") == "Node" and provider:
            counts[provider] += 1
            try:
                durations_us[provider] += float(ev.get("dur") or 0.0)
            except (TypeError, ValueError):
                pass
    total = sum(counts.values())
    if total <= 0:
        raise RuntimeError(f"no Node events found in profile {profile_path}")
    cuda_n = counts.get("CUDAExecutionProvider", 0)
    cpu_n = counts.get("CPUExecutionProvider", 0)
    cuda_us = durations_us.get("CUDAExecutionProvider", 0.0)
    cpu_us = durations_us.get("CPUExecutionProvider", 0.0)
    total_us = cuda_us + cpu_us
    return {
        "model": os.path.basename(model_path),
        "path": model_path,
        "requested_device": device,
        "session_providers": actual,
        "frames": max(1, frames),
        "total_ops": total,
        "cuda_ops": cuda_n,
        "cpu_ops": cpu_n,
        "cuda_ops_pct": round(100.0 * cuda_n / total, 2),
        "cpu_ops_pct": round(100.0 * cpu_n / total, 2),
        "cuda_duration_us": round(cuda_us, 3),
        "cpu_duration_us": round(cpu_us, 3),
        "cuda_duration_pct": round(100.0 * cuda_us / total_us, 2) if total_us > 0 else 0.0,
        "cpu_duration_pct": round(100.0 * cpu_us / total_us, 2) if total_us > 0 else 0.0,
        "providers_counter": dict(counts),
        "profile_path": profile_path,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Verify Avatar ORT profiling provider split")
    parser.add_argument("--avatar", default="lang")
    parser.add_argument("--data-root", default=DEFAULT_DATA_DIR)
    parser.add_argument("--model-path", default="")
    parser.add_argument("--audio-path", default="")
    parser.add_argument("--device", default="cuda", choices=["cuda", "cpu"])
    parser.add_argument("--frames", type=int, default=5)
    parser.add_argument("--json-out", default="", help="optional path to write JSON summary")
    parser.add_argument("--keep-profiles-dir", default="", help="optional dir to keep raw profile JSON")
    args = parser.parse_args(argv)

    try:
        default_model, default_audio = _resolve_lang_paths(args.avatar, args.data_root)
    except Exception as e:  # noqa: BLE001
        if not (args.model_path and args.audio_path):
            print(f"ERROR: cannot resolve avatar profile {args.avatar!r}: {e}", file=sys.stderr)
            return 2
        default_model, default_audio = "", ""
    model_path = args.model_path or default_model
    audio_path = args.audio_path or default_audio
    for p in (model_path, audio_path):
        if not p or not os.path.isfile(p):
            print(f"ERROR: model not found: {p}", file=sys.stderr)
            return 2

    tmp_dir = None
    if args.keep_profiles_dir:
        profile_dir = args.keep_profiles_dir
        os.makedirs(profile_dir, exist_ok=True)
    else:
        tmp_dir = tempfile.mkdtemp(prefix="avatar-ort-profile-")
        profile_dir = tmp_dir

    try:
        results = [
            _profile_model(model_path, device=args.device, frames=args.frames,
                           profile_dir=profile_dir, tag="video_model"),
            _profile_model(audio_path, device=args.device, frames=args.frames,
                           profile_dir=profile_dir, tag="feather_hubert"),
        ]
        for r in results:
            print(f"== {r['model']} ({r['path']}) ==")
            print(f"  requested_device={r['requested_device']} session_providers={r['session_providers']} frames={r['frames']}")
            print(f"  ops: total={r['total_ops']} CUDA={r['cuda_ops']} ({r['cuda_ops_pct']}%) "
                  f"CPU={r['cpu_ops']} ({r['cpu_ops_pct']}%)")
            print(f"  duration_us: CUDA={r['cuda_duration_us']} ({r['cuda_duration_pct']}%) "
                  f"CPU={r['cpu_duration_us']} ({r['cpu_duration_pct']}%)")
            print(f"  providers_counter={r['providers_counter']}")
        total_ops = sum(r["total_ops"] for r in results)
        cuda_ops = sum(r["cuda_ops"] for r in results)
        cpu_ops = sum(r["cpu_ops"] for r in results)
        print(f"== TOTAL ==")
        print(f"  ops: total={total_ops} CUDA={cuda_ops} ({round(100.0 * cuda_ops / total_ops, 2)}%) "
              f"CPU={cpu_ops} ({round(100.0 * cpu_ops / total_ops, 2)}%)")
        if args.device == "cuda":
            # 核心计算（卷积等）应落在 GPU：至少 70% 算子由 CUDA EP 执行
            if cuda_ops == 0 or cuda_ops / total_ops < 0.7:
                print("ERROR: CUDA operator ratio too low for cuda device", file=sys.stderr)
                return 1
        summary = {"avatar": args.avatar, "device": args.device, "frames": args.frames,
                   "results": results}
        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as f:
                json.dump(summary, f, ensure_ascii=False, indent=2)
        print("PROFILE_VERIFY_OK")
        return 0
    finally:
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
