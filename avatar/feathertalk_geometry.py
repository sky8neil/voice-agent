"""FeatherTalk 官方几何 / 分块音频协议 —— 纯 numpy + cv2 复刻（SPEC §1.8）。

本文件**不 import** `/opt/feathertalk` 下任何东西，只按官方语义重写，便于将来核对。
来源文件与函数名（只读审计，逐字对齐）：

    /opt/feathertalk/face_utils.py
        FACE_CROP_SIZE / FACE_INNER_SIZE / FACE_BORDER / GEOMETRY_BASE_SIZE
        MASK_RECT / AUDIO_HALF_WINDOW
        read_landmarks(..)            -> 逐行 np.fromstring(line, sep=' ') -> int32 [N,2]
        compute_face_bbox(..)         -> (xmin, ymin, xmax, ymax)
        crop_face(..)                 -> cv2.resize(..., 152) INTER_AREA
        extract_inner(..)             -> 中心 144x144
        mask_mouth(..)                -> 实心黑矩形
        gather_audio_window(..)       -> [2*half_window, ...]，越界补 0
        reshape_audio_feat(..)        -> reshape(-1, 1024)
        hwc_to_chw_tensor(..)         -> [3,H,W] float32 /255
    /opt/feathertalk/inference.py
        FramePicker.next()            -> 阶段 3：说话顺序推进；idle 短窗随机，禁止 0→N→0 折返
        prepare_model_input(..) / paste_prediction(..)  -> 组装与回贴
    /opt/feathertalk/data_utils/feather_hubert/feather_hubert.py
        SAMPLE_RATE / HUBERT_STRIDE / HUBERT_KERNEL
        normalize_waveform(..)        -> (x - mean) / sqrt(var + 1e-7)
        expected_hubert_frames(n)     -> (n - 80) // 320（不足 400 返回 0）
        get_feather_hubert_from_16k_speech(..)  -> 官方分块编码公式

注意：官方 `normalize_waveform` 位于模块之外（`get_feather_hubert_from_16k_speech` 内），
`feather_hubert.onnx` 期望**已归一化**波形，调用方必须自行归一化。
"""
from __future__ import annotations

from collections import OrderedDict
from typing import Optional, Sequence, Tuple

import cv2
import numpy as np

# ---------------------------------------------------------------- 固定协议常量
FACE_CROP_SIZE = 152
FACE_INNER_SIZE = 144
FACE_BORDER = 4
GEOMETRY_BASE_SIZE = 160
MASK_RECT = (5, 5, 150, 145)          # (x, y, w, h) 在 160 基准下涂黑嘴部
AUDIO_HALF_WINDOW = 10                # 20 视频帧 = 40 音频 token
SAMPLE_RATE = 16000
HUBERT_STRIDE = 320
HUBERT_KERNEL = 400

Bbox = Tuple[int, int, int, int]

__all__ = [
    "FACE_CROP_SIZE",
    "FACE_INNER_SIZE",
    "FACE_BORDER",
    "GEOMETRY_BASE_SIZE",
    "MASK_RECT",
    "AUDIO_HALF_WINDOW",
    "SAMPLE_RATE",
    "HUBERT_STRIDE",
    "HUBERT_KERNEL",
    "read_landmarks",
    "compute_face_bbox",
    "crop_face",
    "extract_inner",
    "mask_mouth",
    "gather_audio_window",
    "reshape_audio_feat",
    "normalize_waveform",
    "expected_hubert_frames",
    "hwc_to_chw",
    "paste_prediction",
    "FramePicker",
]


# ---------------------------------------------------------------- 关键点 / 人脸几何
def read_landmarks(lms_path: str) -> np.ndarray:
    """从 .lms 文本逐行读取关键点，返回 int32 ndarray [N, 2]。"""
    pts = []
    with open(lms_path, "r", encoding="utf-8", errors="ignore") as fh:
        for line in fh.read().splitlines():
            line = line.strip()
            if not line:
                continue
            pts.append(np.fromstring(line, sep=" ", dtype=np.float32))
    return np.array(pts, dtype=np.int32)


def compute_face_bbox(landmarks: np.ndarray) -> Bbox:
    """嘴部正方形 bbox：xmin=#1.x, ymin=#52.y, xmax=#31.x, ymax=ymin+(xmax-xmin)。"""
    xmin = int(landmarks[1][0])
    ymin = int(landmarks[52][1])
    xmax = int(landmarks[31][0])
    width = xmax - xmin
    ymax = ymin + width
    return xmin, ymin, xmax, ymax


def crop_face(img: np.ndarray, bbox: Bbox, crop_size: int = FACE_CROP_SIZE) -> np.ndarray:
    """裁 bbox 区域并 resize 到 crop_size 正方形（INTER_AREA）。"""
    xmin, ymin, xmax, ymax = bbox
    region = img[ymin:ymax, xmin:xmax]
    return cv2.resize(region, (crop_size, crop_size), interpolation=cv2.INTER_AREA)


def extract_inner(face_crop: np.ndarray, inner_size: int = FACE_INNER_SIZE) -> np.ndarray:
    """从正方形 crop 取中心 inner_size 区域（border=(152-144)//2=4）。"""
    border = (face_crop.shape[0] - inner_size) // 2
    return face_crop[border:border + inner_size, border:border + inner_size].copy()


def mask_mouth(img: np.ndarray, inner_size: int = FACE_INNER_SIZE) -> np.ndarray:
    """按 144/160 比例把嘴部矩形涂黑（原地修改并返回）。"""
    scale = inner_size / float(GEOMETRY_BASE_SIZE)
    x, y, width, height = MASK_RECT
    rect = (
        round(x * scale),
        round(y * scale),
        round(width * scale),
        round(height * scale),
    )
    return cv2.rectangle(img, rect, (0, 0, 0), -1)


def hwc_to_chw(img_hwc: np.ndarray) -> np.ndarray:
    """[H,W,3] uint8 -> [3,H,W] float32，值域 0..1。"""
    return img_hwc.transpose(2, 0, 1).astype(np.float32) / 255.0


def paste_prediction(
    image: np.ndarray,
    prediction: np.ndarray,
    face_crop: np.ndarray,
    bbox: Bbox,
    original_size: Tuple[int, int],
) -> None:
    """把预测嘴部贴回 inner，再 resize 回 bbox 原始尺寸后写回 image（原地）。"""
    inner_slice = face_crop[
        FACE_BORDER:FACE_BORDER + FACE_INNER_SIZE,
        FACE_BORDER:FACE_BORDER + FACE_INNER_SIZE,
    ]
    inner_slice[:] = prediction
    crop_width, crop_height = original_size
    face_crop = cv2.resize(face_crop, (crop_width, crop_height))
    xmin, ymin, xmax, ymax = bbox
    image[ymin:ymax, xmin:xmax] = face_crop


# ---------------------------------------------------------------- 音频窗口 / 特征
def gather_audio_window(
    features: np.ndarray,
    index: int,
    half_window: int = AUDIO_HALF_WINDOW,
    valid_start: int = 0,
    valid_end: Optional[int] = None,
) -> np.ndarray:
    """取以 index（视频帧索引）为中心、半径 half_window 的音频特征窗口。

    与官方 face_utils.gather_audio_window 同语义：越界部分补 0，返回
    ``[2*half_window, ...]``，dtype 与 features 保持一致。
    features 的布局与离线一致为 ``[T_video, 2, 1024]``（每个视频帧两个 token），
    因此本函数返回 ``[20, 2, 1024]``，再经 reshape_audio_feat -> ``[40, 1024]``。
    """
    if valid_end is None:
        valid_end = features.shape[0]
    if not (0 <= valid_start <= index < valid_end <= features.shape[0]):
        raise ValueError(
            "audio index and valid range must satisfy "
            "0 <= valid_start <= index < valid_end <= len(features)"
        )
    left = index - half_window
    right = index + half_window
    pad_left = max(0, valid_start - left)
    pad_right = max(0, right - valid_end)
    left = max(valid_start, left)
    right = min(valid_end, right)
    auds = np.asarray(features[left:right])
    if pad_left > 0:
        padding = np.zeros((pad_left, *features.shape[1:]), dtype=auds.dtype)
        auds = np.concatenate([padding, auds], axis=0)
    if pad_right > 0:
        padding = np.zeros((pad_right, *features.shape[1:]), dtype=auds.dtype)
        auds = np.concatenate([auds, padding], axis=0)
    return auds


def reshape_audio_feat(audio_feat: np.ndarray) -> np.ndarray:
    """把 20 个视频帧特征 [20, 2, 1024] 摊平为 [40, 1024]（与官方 raw_hubert 一致）。"""
    if audio_feat.ndim == 3 and audio_feat.shape[-2:] == (2, 1024):
        return np.ascontiguousarray(audio_feat.reshape(-1, 1024))
    return np.ascontiguousarray(audio_feat.reshape(-1, 1024))


def normalize_waveform(speech: np.ndarray, eps: float = 1e-7) -> np.ndarray:
    """官方归一化：(x - mean) / sqrt(var + 1e-7)。"""
    speech = np.asarray(speech, dtype=np.float32)
    return (speech - speech.mean()) / np.sqrt(speech.var() + eps)


def expected_hubert_frames(num_samples: int) -> int:
    """官方帧数公式：n < HUBERT_KERNEL -> 0，否则 (n - 80) // 320。"""
    if num_samples < HUBERT_KERNEL:
        return 0
    return (num_samples - (HUBERT_KERNEL - HUBERT_STRIDE)) // HUBERT_STRIDE


class FramePicker:
    """阶段 3 抽帧：说话按音频时钟顺序推进；idle 在短窗内随机切，禁止 0→N→0 折返。

    旧官方 ping-pong 会让 8s 素材变成 ~16s 机械往返。lang 有 6842 帧，
    顺序走完再 wrap， visibly 不再来回甩头。
    """

    def __init__(self, frame_count: int, *, seed: int = 1, idle_window: int = 64):
        if frame_count < 2:
            raise ValueError("at least two resource frames are required")
        self.frame_count = int(frame_count)
        self.index = 0
        self.step = 1
        self.speaking = False
        self._rng = _Rng(seed)
        self.idle_window = max(8, min(int(idle_window), self.frame_count))
        self._idle_origin = 0

    def set_speaking(self, on: bool) -> None:
        was = self.speaking
        self.speaking = bool(on)
        if self.speaking and not was:
            # 新一句不要每次都从第 0 帧开始：从当前 idle 位置接着走
            self.step = 1
        if (not self.speaking) and was:
            self._idle_origin = self.index

    def next(self) -> int:
        n = self.frame_count
        if self.speaking:
            self.index = (self.index + 1) % n
            return self.index
        # idle：在 origin ± window/2 里慢速随机游走，碰到边界折回窗口而不是整段素材
        half = self.idle_window // 2
        lo = max(0, self._idle_origin - half)
        hi = min(n - 1, self._idle_origin + half)
        if hi <= lo:
            lo, hi = 0, n - 1
        nxt = self.index + self.step
        if nxt >= hi:
            self.step = -1
            nxt = hi
        elif nxt <= lo:
            self.step = 1
            nxt = lo
        # 偶发小跳，避免完全匀速，但可复现
        if (self._rng.next() % 17) == 0 and (hi - lo) > 4:
            nxt = lo + (self._rng.next() % (hi - lo + 1))
            self.step = 1 if nxt < hi else -1
        self.index = nxt
        return self.index


class _Rng:
    """可复现 LCG，不依赖 random 全局状态。"""

    def __init__(self, seed: int):
        self.s = int(seed) & 0xFFFFFFFF

    def next(self) -> int:
        self.s = (1664525 * self.s + 1013904223) & 0xFFFFFFFF
        return self.s


class LRUCache:
    """极简 LRU（用于 full_body_img / landmarks 懒加载缓存）。"""

    def __init__(self, capacity: int = 8):
        self.capacity = max(1, int(capacity))
        self._data: "OrderedDict[object, object]" = OrderedDict()

    def get(self, key, loader):
        if key in self._data:
            self._data.move_to_end(key)
            return self._data[key]
        value = loader()
        self._data[key] = value
        if len(self._data) > self.capacity:
            self._data.popitem(last=False)
        return value

    def clear(self) -> None:
        self._data.clear()

    def __contains__(self, key) -> bool:
        return key in self._data
