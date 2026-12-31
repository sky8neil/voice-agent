#!/usr/bin/env python3
"""阶段 4 离线 matte：U2-Net-P (onnxruntime CPU)。只读源 JPG，写 staging，不碰现网 profile。

权重默认 ~/.u2net/u2netp.onnx 或 --model。输入 320x320，输出单通道 0-255 PNG。
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import urllib.request

import cv2
import numpy as np
import onnxruntime as ort

MODEL_URL = "https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2netp.onnx"
DEFAULT_MODEL = os.path.expanduser("~/.u2net/u2netp.onnx")


def ensure_model(path: str) -> str:
    if os.path.isfile(path) and os.path.getsize(path) > 1_000_000:
        return path
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".part"
    print(f"download u2netp -> {path}", flush=True)
    urllib.request.urlretrieve(MODEL_URL, tmp)
    os.replace(tmp, path)
    return path


def list_jpgs(src: str) -> list[str]:
    names = [n for n in os.listdir(src) if n.endswith(".jpg") and n[:-4].isdigit()]
    names.sort(key=lambda n: int(n[:-4]))
    return names


def preprocess(img_bgr: np.ndarray) -> np.ndarray:
    rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
    resized = cv2.resize(rgb, (320, 320), interpolation=cv2.INTER_AREA)
    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
    x = (resized - mean) / std
    return np.transpose(x, (2, 0, 1))[None].astype(np.float32)


def postprocess(pred: np.ndarray, h: int, w: int) -> np.ndarray:
    m = pred.reshape(pred.shape[-2], pred.shape[-1])
    m = (m - m.min()) / (m.max() - m.min() + 1e-8)
    m = cv2.resize(m, (w, h), interpolation=cv2.INTER_LINEAR)
    # 去字幕条 / 顶角 logo 先验（采访构图）；不替代模型，只削烧录元素
    m[int(h * 0.92) :, :] *= 0.15
    m[: int(h * 0.07), :] *= 0.4
    m[: int(h * 0.14), int(w * 0.72) :] *= 0.25
    m[: int(h * 0.16), : int(w * 0.28)] *= 0.35
    return (m * 255.0).clip(0, 255).astype(np.uint8)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--dst", required=True)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--threads", type=int, default=2)
    args = ap.parse_args()
    model = ensure_model(args.model)
    os.makedirs(args.dst, exist_ok=True)
    so = ort.SessionOptions()
    so.intra_op_num_threads = args.threads
    so.inter_op_num_threads = 1
    sess = ort.InferenceSession(model, so, providers=["CPUExecutionProvider"])
    inp = sess.get_inputs()[0].name
    names = list_jpgs(args.src)
    if args.start:
        names = [n for n in names if int(n[:-4]) >= args.start]
    if args.limit:
        names = names[: args.limit]
    t0 = time.time()
    ok = 0
    for name in names:
        img = cv2.imread(os.path.join(args.src, name))
        if img is None:
            print("skip", name, flush=True)
            continue
        h, w = img.shape[:2]
        pred = sess.run(None, {inp: preprocess(img)})[0]
        mask = postprocess(pred, h, w)
        cv2.imwrite(os.path.join(args.dst, f"{name[:-4]}_mask.png"), mask)
        ok += 1
        if ok == 1 or ok % 20 == 0:
            dt = time.time() - t0
            print(f"{ok}/{len(names)} {name} fps={ok/dt if dt else 0:.2f}", flush=True)
    print(f"done {ok}/{len(names)} dst={args.dst}", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
