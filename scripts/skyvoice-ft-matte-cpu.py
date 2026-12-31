#!/usr/bin/env python3
"""离线 CPU 抠头分割（阶段 4 预备）。只读源 JPG，写到 staging，不碰现网 profile。

用法（NAS）：
  /opt/feathertalk/.venv/bin/python -u /opt/voice-agent/scripts/skyvoice-ft-matte-cpu.py \
      --src /opt/voice-agent-data/avatars/profiles/lang/full_body_img \
      --dst /opt/voice-agent-data/avatars/staging/lang/matte \
      --limit 20

输出每帧：NNNN.jpg（原图拷贝占位，不改现网）+ NNNN_mask.png（单通道 0..255）
当前用 OpenCV 肤色+边缘启发式做第一版 mask，给双流联调；高质量模型后替换 loader。
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import cv2
import numpy as np


def matte_bgr(img: np.ndarray) -> np.ndarray:
    """粗分割：人像 roughly 在画面中下部；去掉字幕条、边角 logo。

    不是最终质量。目标是先有可叠加的 mask 目录，不阻塞阶段 3。
    """
    h, w = img.shape[:2]
    ycrcb = cv2.cvtColor(img, cv2.COLOR_BGR2YCrCb)
    y, cr, cb = cv2.split(ycrcb)
    # 肤色粗范围 + 非极暗
    skin = (cr > 133) & (cr < 173) & (cb > 77) & (cb < 127) & (y > 40)
    skin = skin.astype(np.uint8) * 255
    # 中心偏下的椭圆先验（采访半身）
    prior = np.zeros((h, w), np.uint8)
    cv2.ellipse(prior, (w // 2, int(h * 0.52)), (int(w * 0.28), int(h * 0.42)), 0, 0, 360, 255, -1)
    # 裁掉底部字幕带、顶角 logo/水印
    prior[int(h * 0.90) :, :] = 0
    prior[: int(h * 0.08), :] = 0
    prior[: int(h * 0.16), int(w * 0.70) :] = 0
    prior[: int(h * 0.18), : int(w * 0.32)] = 0
    mixed = cv2.bitwise_and(skin, prior)
    # 用 prior 填身体（西装不是肤色）
    body = prior.copy()
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    # 过曝窗帘/墙：高亮且偏画面两侧的去掉
    bright = gray > 200
    body[bright & (np.arange(w)[None, :] < int(w * 0.18))] = 0
    body[bright & (np.arange(w)[None, :] > int(w * 0.82))] = 0
    mask = cv2.bitwise_or(mixed, body)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7)))
    mask = cv2.GaussianBlur(mask, (21, 21), 0)
    return mask


def list_jpgs(src: str) -> list[str]:
    names = [n for n in os.listdir(src) if n.endswith(".jpg") and n[:-4].isdigit()]
    names.sort(key=lambda n: int(n[:-4]))
    return names


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--dst", required=True)
    ap.add_argument("--limit", type=int, default=0, help="0=all")
    ap.add_argument("--start", type=int, default=0)
    args = ap.parse_args()
    os.makedirs(args.dst, exist_ok=True)
    names = list_jpgs(args.src)
    if args.start:
        names = [n for n in names if int(n[:-4]) >= args.start]
    if args.limit:
        names = names[: args.limit]
    t0 = time.time()
    ok = 0
    for i, name in enumerate(names):
        src_p = os.path.join(args.src, name)
        img = cv2.imread(src_p)
        if img is None:
            print(f"skip unreadable {name}", flush=True)
            continue
        mask = matte_bgr(img)
        stem = name[:-4]
        cv2.imwrite(os.path.join(args.dst, f"{stem}_mask.png"), mask)
        ok += 1
        if ok % 50 == 0 or ok == 1:
            dt = time.time() - t0
            fps = ok / dt if dt else 0
            print(f"{ok}/{len(names)} {name} fps={fps:.2f}", flush=True)
    print(f"done {ok}/{len(names)} dst={args.dst}", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
