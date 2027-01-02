"""FeatherTalk worker —— 独立进程 / 独立 venv（SPEC §7）。

运行环境（不要在主 venv 里装 ML 依赖）::

    /opt/feathertalk/.venv/bin/python -u avatar/feathertalk_worker.py \
        --host 127.0.0.1 --port 8099 \
        --allowed-data-root /opt/voice-agent-data/avatars \
        [--device cpu] [--threads 2]

依赖白名单：stdlib + numpy + cv2 + scipy.signal.resample_poly + onnxruntime。
**禁止** import：torch / librosa / fastapi / pipecat / core.* / avatar.*。
几何协议来自同目录 `feathertalk_geometry`（脚本方式运行时脚本目录在 sys.path[0]）。

HTTP（ThreadingHTTPServer，仅 loopback；无 CORS *。浏览器不得直连 8099）：
    GET  /livez           进程存活（HTTP 200；与人物是否加载无关）
    GET  /readyz          人物已加载可接音频（未加载 HTTP 503）
    GET  /health          聚合快照。ok/live=进程活；ready=人物已加载。勿用 ok 当 ready
    POST /load            body = registry.bind() 的 profile spec；失败回滚旧 spec
    POST /unload          释放 session / 清音频 / 回 idle
    POST /audio?sr=24000  裸 PCM16LE 单声道；立即 202，只入队
    POST /ctrl/interrupt  清音频 + 冻结 idle 基准帧；返回清掉的字节数
    POST /ctrl/idle       回 idle（保留最近帧）
    GET  /state           计数与耗时（成功访问默认不写 info）
    GET  /mjpeg           multipart/x-mixed-replace JPEG 流（idle 2fps 保活）
    GET  /frame.jpg       单帧快照（调试）
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np

# 脚本方式运行时把本目录加入 sys.path，从而 import 同目录 geometry（不进 avatar 包）
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import cv2  # noqa: E402
import onnxruntime as ort  # noqa: E402
from scipy.signal import resample_poly  # noqa: E402

from feathertalk_geometry import (  # noqa: E402
    AUDIO_HALF_WINDOW,
    FACE_CROP_SIZE,
    FACE_INNER_SIZE,
    HUBERT_KERNEL,
    SAMPLE_RATE,
    FramePicker,
    LRUCache,
    compute_face_bbox,
    crop_face,
    expected_hubert_frames,
    extract_inner,
    gather_audio_window,
    hwc_to_chw,
    mask_mouth,
    normalize_waveform,
    paste_prediction,
    read_landmarks,
    reshape_audio_feat,
)

VERSION = "1.0"
STREAM_FPS_IDLE = 2.0
AUDIO_BUFFER_SECONDS = 60.0


def _log(msg: str) -> None:
    try:
        print(f"[feathertalk-worker] {msg}", flush=True)
    except Exception:  # noqa: BLE001
        pass


class _CudaDeviceError(RuntimeError):
    """CUDA 设备/会话/预热失败（可触发 fallback=cpu；业务数据错误不得使用本异常）。"""


class FeatherTalkWorker:
    """一个 worker 进程 = 一个已加载 profile；threading.Lock 保护全部共享态。"""

    def __init__(self, *, allowed_root: str, device: str = "cpu",
                 threads: int = 2, host: str = "127.0.0.1", port: int = 8099,
                 fallback: str = "error", requested_device: str = "",
                 fallback_reason: str = ""):
        self.allowed_root = os.path.realpath(allowed_root)
        self.device = (device or "cpu").strip().lower()
        self.threads = max(1, int(threads))
        self.host = host
        self.port = int(port)
        self.fallback = (fallback or "error").strip().lower()
        self.requested_device = (requested_device or self.device).strip().lower()
        self._degraded = bool(fallback_reason)
        self._fallback_reason = fallback_reason or None
        self._actual_device = "pending_load"

        self.lock = threading.Lock()
        self.running = True
        self.started_at = time.time()

        # 加载态
        self._ready = False
        self._state = "idle"
        self._loaded_spec: dict | None = None
        self._avatar_id = ""
        self._fps = 25
        self._face_crop = FACE_CROP_SIZE
        self._face_inner = FACE_INNER_SIZE
        self._sample_rate = 24000
        self._frames_per_chunk = 25
        self._chunk_samples = 320 * 25

        self._video_sess: ort.InferenceSession | None = None
        self._audio_sess: ort.InferenceSession | None = None
        self._video_in_image = "input"
        self._video_in_audio = "audio"
        self._video_out = "output"
        self._audio_in = "waveform"
        self._audio_out = "hidden"
        self._video_inputs: list = []
        self._video_outputs: list = []
        self._audio_inputs: list = []
        self._audio_outputs: list = []

        self._img_dir = ""
        self._lms_dir = ""
        self._img_ext = "jpg"
        self._lms_ext = "lms"
        self._frame_count = 0
        self._picker = FramePicker(2)
        self._img_cache = LRUCache(8)
        self._lms_cache = LRUCache(8)

        # 音频 / 生成态
        self._audio = np.zeros(0, dtype=np.float32)
        self._hidden: np.ndarray | None = None
        self._chunks_encoded = 0
        self._tail_encoded = False
        self._utt = 0
        self._last_push = 0.0
        self._video_index = 0
        self._frames_generated = 0
        self._dropped_audio_bytes = 0
        self._last_encode_ms = 0.0
        self._last_infer_ms = 0.0
        self._next_frame_time = time.perf_counter()
        self._first_frame_time = 0.0

        self._latest_jpeg: bytes = b""
        self._idle_jpeg: bytes = b""
        self._seq = 0

        self._thread = threading.Thread(target=self._generation_loop, name="ft-gen", daemon=True)

    # ------------------------------------------------------------------ 启动
    def start(self) -> None:
        self._thread.start()

    # -------------------------------------------------------------- 设备/会话
    def _providers(self) -> list:
        avail = ort.get_available_providers()
        if self.device == "cuda":
            # 严格 CUDA：只请求 CUDAExecutionProvider，不附带 CPU 回退
            return ["CUDAExecutionProvider"]
        want_cuda = (
            self.device == "auto"
            and "CUDAExecutionProvider" in avail
            and os.environ.get("FEATHERTALK_ALLOW_CUDA") == "1"
        )
        if want_cuda and "CUDAExecutionProvider" in avail:
            return ["CUDAExecutionProvider", "CPUExecutionProvider"]
        return ["CPUExecutionProvider"]

    def _device_label(self) -> str:
        actual = getattr(self, "_actual_device", "pending_load")
        if actual and actual != "pending_load":
            return actual
        try:
            return self._providers()[0]
        except Exception:  # noqa: BLE001
            return "CPUExecutionProvider"

    # -------------------------------------------------------------- 路径安全
    def _check_path(self, path: str, *, want_dir: bool = False) -> str:
        if not path:
            raise ValueError("empty path")
        rp = os.path.realpath(os.fspath(path))
        root = self.allowed_root
        if rp != root and not rp.startswith(root + os.sep):
            raise ValueError(f"path outside allowed root: {path}")
        if want_dir:
            if not os.path.isdir(rp):
                raise ValueError(f"not a directory: {path}")
        else:
            if not os.path.isfile(rp):
                raise ValueError(f"not a file: {path}")
        return rp

    # ------------------------------------------------------------------ load
    def _load_failed(self, phase: str, exc: Exception) -> dict:
        with self.lock:
            rolled_back = self._ready and self._loaded_spec is not None
        _log(f"{phase} failed: {type(exc).__name__}: {exc} (rolled_back={rolled_back})")
        return {"ok": False, "error": f"{phase}: {type(exc).__name__}: {exc}",
                "rolled_back": bool(rolled_back)}

    def _assert_cuda_sessions(self, video_sess, audio_sess, *, stage: str) -> None:
        for name, sess in (("video", video_sess), ("audio", audio_sess)):
            try:
                provs = list(sess.get_providers())
            except Exception as e:  # noqa: BLE001
                raise _CudaDeviceError(
                    f"{stage}: {name} get_providers failed: {type(e).__name__}: {e}"
                ) from e
            if not provs or provs[0] != "CUDAExecutionProvider":
                raise _CudaDeviceError(
                    f"{stage}: {name} session silently fell back to {provs!r}"
                )

    def load(self, spec: dict) -> dict:
        degraded_update = None
        reason_update = None

        if self.device == "cuda":
            try:
                prepared = self._prepare(spec)
                # 预热 1 帧（纯推理）；CUDA 模式下失败视为设备失败
                self._prewarm(prepared)
            except (ValueError, FileNotFoundError) as e:
                # 业务数据失败：绝不触发降级，保留旧人物与设备状态
                return self._load_failed("load", e)
            except _CudaDeviceError as e:
                detail = str(e)
                if self.fallback != "cpu":
                    with self.lock:
                        rolled_back = self._ready and self._loaded_spec is not None
                    _log(f"cuda load failed (fallback=error): {detail} "
                         f"(rolled_back={rolled_back})")
                    return {"ok": False, "error": f"cuda load failed: {detail}",
                            "rolled_back": bool(rolled_back)}
                _log(f"cuda load failed ({detail}); fallback=cpu -> retry with CPU sessions")
                try:
                    # 两路会话一起改用 CPU provider 重新 prepare + prewarm 一次
                    prepared = self._prepare(spec, providers=["CPUExecutionProvider"])
                    self._prewarm(prepared)
                except (ValueError, FileNotFoundError) as e2:
                    return self._load_failed("cpu fallback load", e2)
                except Exception as e2:  # noqa: BLE001
                    return self._load_failed("cpu fallback load", e2)
                degraded_update = True
                reason_update = f"cuda_load_failed: {detail}"
            except Exception as e:  # noqa: BLE001
                return self._load_failed("load", e)
        else:
            try:
                prepared = self._prepare(spec)
                self._prewarm(prepared)
            except Exception as e:  # noqa: BLE001
                return self._load_failed("load", e)

        with self.lock:
            self._loaded_spec = spec
            self._ready = True
            self._state = "idle"
            self._avatar_id = str(spec.get("avatar_id") or "")
            self._fps = int(spec.get("fps") or 25)
            self._video_sess = prepared["video_sess"]
            self._audio_sess = prepared["audio_sess"]
            self._actual_device = self._video_sess.get_providers()[0]
            if degraded_update is not None:
                self._degraded = bool(degraded_update)
                self._fallback_reason = reason_update
            elif self.device == "cuda":
                # 后续重新加载 CUDA 成功：清除旧降级标记
                self._degraded = False
                self._fallback_reason = None
            self._video_in_image = prepared["video_in_image"]
            self._video_in_audio = prepared["video_in_audio"]
            self._video_out = prepared["video_out"]
            self._audio_in = prepared["audio_in"]
            self._audio_out = prepared["audio_out"]
            self._img_dir = prepared["img_dir"]
            self._lms_dir = prepared["lms_dir"]
            self._img_ext = prepared["img_ext"]
            self._lms_ext = prepared["lms_ext"]
            self._frame_count = prepared["frame_count"]
            self._face_crop = prepared["face_crop"]
            self._face_inner = prepared["face_inner"]
            self._sample_rate = prepared["sample_rate"]
            self._frames_per_chunk = prepared["frames_per_chunk"]
            self._chunk_samples = 320 * self._frames_per_chunk
            self._picker = FramePicker(self._frame_count)
            self._img_cache = LRUCache(8)
            self._lms_cache = LRUCache(8)
            self._idle_jpeg = prepared["idle_jpeg"]
            self._latest_jpeg = self._idle_jpeg
            self._seq += 1
            self._reset_audio_state_locked()
            actual_device = self._actual_device
            degraded = bool(self._degraded)
            fallback_reason = self._fallback_reason
        _log(f"loaded avatar_id={self._avatar_id} fps={self._fps} "
             f"frames={self._frame_count} device={actual_device}")
        return {"ok": True, "avatar_id": self._avatar_id, "ready": True,
                "device": actual_device, "frames": self._frame_count,
                "actual_device": actual_device, "degraded": degraded,
                "fallback_reason": fallback_reason}

    def _prepare(self, spec: dict, providers: list | None = None) -> dict:
        if not isinstance(spec, dict):
            raise ValueError("spec must be a JSON object")
        model = spec.get("model") or {}
        encoder = spec.get("audio_encoder") or {}
        full_body = spec.get("full_body_img") or {}
        landmarks = spec.get("landmarks") or {}
        resolution = spec.get("resolution") or {}

        # ---- 业务数据校验（任何失败均为 ValueError/FileNotFoundError，绝不降级） ----
        model_path = self._check_path(model.get("path"), want_dir=False)
        audio_path = self._check_path(encoder.get("path"), want_dir=False)
        img_dir = self._check_path(full_body.get("path"), want_dir=True)
        lms_dir = self._check_path(landmarks.get("path"), want_dir=True)

        count = int(full_body.get("count") or 0)
        if count <= 0:
            count = sum(1 for n in os.listdir(img_dir) if n.lower().endswith(".jpg"))
        if count < 2:
            raise ValueError(f"need >=2 resource frames, got {count}")
        # 0 号资源必须存在
        ext = str(full_body.get("ext") or "jpg").lstrip(".")
        lms_ext = str(landmarks.get("ext") or "lms").lstrip(".")
        if not os.path.isfile(os.path.join(img_dir, f"0.{ext}")):
            raise ValueError("missing resource frame 0")

        face_crop = int(resolution.get("face_crop") or FACE_CROP_SIZE)
        face_inner = int(resolution.get("face_inner") or FACE_INNER_SIZE)

        # idle 基准帧 = 资源 0 原图 JPEG
        first = cv2.imread(os.path.join(img_dir, f"0.{ext}"))
        if first is None:
            raise ValueError("resource frame 0 unreadable")
        ok, buf = cv2.imencode(".jpg", first, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if not ok:
            raise ValueError("failed to encode idle frame")
        idle_jpeg = buf.tobytes()

        # ---- 设备/会话创建 ----
        if providers is None:
            providers = self._providers()
        strict_cuda = self.device == "cuda" and list(providers) == ["CUDAExecutionProvider"]
        if strict_cuda:
            try:
                avail = list(ort.get_available_providers())
            except Exception as e:  # noqa: BLE001
                raise _CudaDeviceError(
                    f"CUDA provider query failed: {type(e).__name__}: {e}"
                ) from e
            if "CUDAExecutionProvider" not in avail:
                raise _CudaDeviceError(
                    f"CUDAExecutionProvider unavailable (available={avail!r})"
                )

        sess_opts = ort.SessionOptions()
        sess_opts.intra_op_num_threads = self.threads
        try:
            video_sess = ort.InferenceSession(model_path, sess_options=sess_opts, providers=providers)
            audio_sess = ort.InferenceSession(audio_path, sess_options=sess_opts, providers=providers)
        except Exception as e:  # noqa: BLE001
            if strict_cuda:
                raise _CudaDeviceError(
                    f"session creation failed: {type(e).__name__}: {e}"
                ) from e
            raise

        if strict_cuda:
            # 捕捉无异常的静默回退 CPU
            self._assert_cuda_sessions(video_sess, audio_sess, stage="prepare")

        video_input_names = {i.name for i in video_sess.get_inputs()}
        video_output_names = {o.name for o in video_sess.get_outputs()}
        audio_input_names = {i.name for i in audio_sess.get_inputs()}
        audio_output_names = {o.name for o in audio_sess.get_outputs()}

        inputs = model.get("inputs") or {}
        video_in_image = str(inputs.get("image") or "input")
        video_in_audio = str(inputs.get("audio") or "audio")
        video_out = str(model.get("output") or "output")
        if video_in_image not in video_input_names or video_in_audio not in video_input_names:
            raise ValueError(
                f"model inputs {video_in_image!r}/{video_in_audio!r} not in {sorted(video_input_names)}"
            )
        if video_out not in video_output_names:
            raise ValueError(f"model output {video_out!r} not in {sorted(video_output_names)}")
        audio_in = str(encoder.get("input_name") or "waveform")
        if audio_in not in audio_input_names:
            audio_in = audio_sess.get_inputs()[0].name
        audio_out = str(encoder.get("output_name") or "hidden")
        if audio_out not in audio_output_names:
            audio_out = audio_sess.get_outputs()[0].name

        return {
            "video_sess": video_sess,
            "audio_sess": audio_sess,
            "strict_cuda": strict_cuda,
            "video_in_image": video_in_image,
            "video_in_audio": video_in_audio,
            "video_out": video_out,
            "audio_in": audio_in,
            "audio_out": audio_out,
            "img_dir": img_dir,
            "lms_dir": lms_dir,
            "img_ext": ext,
            "lms_ext": lms_ext,
            "frame_count": count,
            "face_crop": face_crop,
            "face_inner": face_inner,
            "sample_rate": int(encoder.get("sample_rate") or SAMPLE_RATE),
            "frames_per_chunk": int(encoder.get("frames_per_chunk") or 25),
            "idle_jpeg": idle_jpeg,
            "model_path": model_path,
            "audio_path": audio_path,
        }

    def _prewarm(self, prepared: dict) -> None:
        strict_cuda = bool(prepared.get("strict_cuda"))
        size = prepared["face_inner"]
        image = np.zeros((1, 6, size, size), dtype=np.float32)
        audio = np.zeros((1, 40, 1024), dtype=np.float32)
        try:
            prepared["video_sess"].run(
                [prepared["video_out"]],
                {prepared["video_in_image"]: image, prepared["video_in_audio"]: audio},
            )
            prepared["audio_sess"].run(
                [prepared["audio_out"]], {prepared["audio_in"]: np.zeros((1, 4000), np.float32)}
            )
        except Exception as e:  # noqa: BLE001
            if strict_cuda:
                raise _CudaDeviceError(
                    f"prewarm failed: {type(e).__name__}: {e}"
                ) from e
            raise
        if strict_cuda:
            # 预热后复核，确保两路会话仍在 CUDA 上
            self._assert_cuda_sessions(
                prepared["video_sess"], prepared["audio_sess"], stage="prewarm"
            )

    # -------------------------------------------------------------- unload
    def unload(self) -> dict:
        with self.lock:
            self._ready = False
            self._state = "idle"
            self._loaded_spec = None
            self._avatar_id = ""
            self._video_sess = None
            self._audio_sess = None
            self._actual_device = "pending_load"
            self._reset_audio_state_locked()
            self._img_cache.clear()
            self._lms_cache.clear()
            self._latest_jpeg = self._idle_jpeg
            self._seq += 1
        return {"ok": True, "ready": False}

    # ------------------------------------------------------------------ 音频
    def feed(self, pcm: bytes, sample_rate: int = 24000) -> int:
        """同步、非阻塞：解码 + 重采样 + 入缓冲。返回追加的 16k 样本数。"""
        if not pcm:
            return 0
        try:
            x = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        except Exception:  # noqa: BLE001
            return 0
        if x.size == 0:
            return 0
        try:
            if int(sample_rate) != SAMPLE_RATE:
                # 24k -> 16k = up 2 / down 3；其它比例也精确重采样
                x = resample_poly(x, SAMPLE_RATE, int(sample_rate)).astype(np.float32)
        except Exception:  # noqa: BLE001
            return 0

        with self.lock:
            if self._state != "speaking" or self._tail_encoded:
                self._reset_audio_state_locked()
            self._state = "speaking"
            self._last_push = time.time()
            try:
                self._picker.set_speaking(True)
            except Exception:  # noqa: BLE001
                pass
            self._audio = np.concatenate([self._audio, x])
            max_samples = int(SAMPLE_RATE * AUDIO_BUFFER_SECONDS)
            if self._audio.shape[0] > max_samples:
                drop = self._audio.shape[0] - max_samples
                self._dropped_audio_bytes += int(drop * 2)
                self._audio = self._audio[drop:]
                self._chunks_encoded = 0
                self._hidden = None
                self._tail_encoded = False
            return int(x.shape[0])

    def _reset_audio_state_locked(self) -> None:
        self._audio = np.zeros(0, dtype=np.float32)
        self._hidden = None
        self._chunks_encoded = 0
        self._tail_encoded = False
        self._utt += 1
        self._video_index = 0
        self._next_frame_time = time.perf_counter()
        # 不清 picker：新一句从当前 idle 位置接着走，禁止每次从 0 开拍
        try:
            self._picker.set_speaking(False)
        except Exception:  # noqa: BLE001
            pass

    def _append_hidden_locked(self, tokens: np.ndarray) -> None:
        tokens = np.asarray(tokens, dtype=np.float32)
        if self._hidden is None or self._hidden.shape[0] == 0:
            self._hidden = tokens
        else:
            self._hidden = np.concatenate([self._hidden, tokens], axis=0)

    # ---------------------------------------------------------- 编码 / 生成
    def _encode_audio(self, window: np.ndarray, mean: float, std: float) -> np.ndarray:
        x = (window.astype(np.float32) - mean) / std
        out = self._audio_sess.run([self._audio_out], {self._audio_in: x[None, :]})
        return np.asarray(out[0][0], dtype=np.float32)

    def _generation_loop(self) -> None:
        while self.running:
            progressed = False
            try:
                with self.lock:
                    ready = self._ready
                    audio = self._audio
                    chunks = self._chunks_encoded
                    tail_encoded = self._tail_encoded
                    utt = self._utt
                    state = self._state
                    last_push = self._last_push
                    chunk_samples = self._chunk_samples
                    video_index = self._video_index
                if ready and self._video_sess is not None:
                    n = int(audio.shape[0])
                    num_full = n // max(1, chunk_samples)
                    # 1) 分块 hubert（官方公式；整段缓冲 mean/var 归一化）
                    while chunks < num_full:
                        start = chunks * chunk_samples
                        end = start + chunk_samples + 80
                        window = audio[start:end]
                        mean = float(audio[:n].mean())
                        std = float(np.sqrt(audio[:n].var() + 1e-7))
                        t0 = time.perf_counter()
                        tokens = self._encode_audio(window, mean, std)
                        encode_ms = (time.perf_counter() - t0) * 1000.0
                        with self.lock:
                            if self._utt != utt:
                                break
                            self._append_hidden_locked(tokens)
                            self._chunks_encoded = chunks + 1
                            self._last_encode_ms = encode_ms
                        chunks += 1
                        progressed = True

                    # 2) 尾部：语音结束后编码剩余 <chunk 的音频（>=400 才编码）
                    tail_len = n - num_full * chunk_samples
                    idle_gap = (time.time() - last_push) > 0.25
                    if not tail_encoded and state != "speaking" and idle_gap:
                        if tail_len >= HUBERT_KERNEL:
                            window = audio[num_full * chunk_samples:]
                            mean = float(audio[:n].mean())
                            std = float(np.sqrt(audio[:n].var() + 1e-7))
                            t0 = time.perf_counter()
                            tokens = self._encode_audio(window, mean, std)
                            with self.lock:
                                if self._utt == utt:
                                    self._append_hidden_locked(tokens)
                                    self._last_encode_ms = (time.perf_counter() - t0) * 1000.0
                                    self._tail_encoded = True
                            progressed = True
                        else:
                            with self.lock:
                                self._tail_encoded = True

                    # 3) 视频帧：T_done > video_index + AUDIO_HALF_WINDOW
                    with self.lock:
                        hidden = self._hidden
                        video_index = self._video_index
                        fps = self._fps
                    if hidden is not None and hidden.shape[0] >= 2:
                        total_groups = hidden.shape[0] // 2
                        if total_groups > video_index + AUDIO_HALF_WINDOW:
                            groups = hidden[:total_groups * 2].reshape(total_groups, 2, 1024)
                            while total_groups > video_index + AUDIO_HALF_WINDOW:
                                jpeg, infer_ms = self._render_frame(groups, video_index, total_groups)
                                video_index += 1
                                with self.lock:
                                    self._latest_jpeg = jpeg
                                    self._seq += 1
                                    self._video_index = video_index
                                    self._frames_generated += 1
                                    self._last_infer_ms = infer_ms
                                    if self._first_frame_time <= 0:
                                        self._first_frame_time = time.time()
                                progressed = True
                                # fps 节拍：落后超过 2 帧则跳帧对齐
                                if fps > 0:
                                    now = time.perf_counter()
                                    interval = 1.0 / fps
                                    nft = self._next_frame_time
                                    if now < nft:
                                        time.sleep(min(nft - now, 0.2))
                                    nft = self._next_frame_time
                                    if nft < now - 2 * interval:
                                        self._next_frame_time = now + interval
                                    else:
                                        self._next_frame_time = nft + interval
                if not progressed:
                    time.sleep(0.02)
            except Exception as e:  # noqa: BLE001 —— 单帧失败不能杀线程
                _log(f"generation loop error: {type(e).__name__}: {e}")
                time.sleep(0.05)

    def _render_frame(self, groups: np.ndarray, index: int, valid_end: int):
        resource_index = self._picker.next()
        img_path = os.path.join(self._img_dir, f"{resource_index}.{self._img_ext}")
        lms_path = os.path.join(self._lms_dir, f"{resource_index}.{self._lms_ext}")
        image = self._img_cache.get(resource_index, lambda: cv2.imread(img_path)).copy()
        lms = self._lms_cache.get(resource_index, lambda: read_landmarks(lms_path))

        bbox = compute_face_bbox(lms)
        xmin, ymin, xmax, ymax = bbox
        region = image[ymin:ymax, xmin:xmax]
        crop_h, crop_w = region.shape[:2]
        face_crop = crop_face(image, bbox, crop_size=self._face_crop)
        inner = extract_inner(face_crop, inner_size=self._face_inner)
        reference = hwc_to_chw(inner.copy())
        masked = hwc_to_chw(mask_mouth(inner.copy(), inner_size=self._face_inner))
        model_input = np.concatenate([reference, masked], axis=0)[None].astype(np.float32)

        window = gather_audio_window(groups, index, AUDIO_HALF_WINDOW, 0, valid_end)
        audio = reshape_audio_feat(window)[None].astype(np.float32)

        t0 = time.perf_counter()
        out = self._video_sess.run(
            [self._video_out],
            {self._video_in_image: model_input, self._video_in_audio: audio},
        )
        infer_ms = (time.perf_counter() - t0) * 1000.0
        prediction = (np.transpose(out[0][0], (1, 2, 0)) * 255.0).clip(0, 255).astype(np.uint8)
        paste_prediction(image, prediction, face_crop, bbox, (crop_w, crop_h))
        ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if not ok:
            raise RuntimeError("jpeg encode failed")
        return buf.tobytes(), infer_ms

    # -------------------------------------------------------------- 控制
    def interrupt(self) -> int:
        with self.lock:
            cleared = int(self._audio.nbytes)
            self._reset_audio_state_locked()
            self._state = "idle"
            try:
                self._picker.set_speaking(False)
            except Exception:  # noqa: BLE001
                pass
            self._latest_jpeg = self._idle_jpeg
            self._seq += 1
        return cleared

    def idle(self) -> None:
        with self.lock:
            self._state = "idle"
            try:
                self._picker.set_speaking(False)
            except Exception:  # noqa: BLE001
                pass

    # -------------------------------------------------------------- 快照
    def livez(self) -> dict:
        return {"ok": True, "live": True, "service": "feathertalk-worker", "version": VERSION}

    def readyz(self) -> dict:
        with self.lock:
            ready = bool(self._ready)
            return {
                "ok": ready,
                "ready": ready,
                "avatar_id": self._avatar_id,
                "frames": int(self._frame_count),
            }

    def health(self) -> dict:
        """ok/live = 进程活。ready = 人物已加载。禁止把 ok 当成 ready。"""
        with self.lock:
            ready = bool(self._ready)
            frames_gen = int(self._frames_generated)
            return {
                "ok": True,
                "live": True,
                "service": "feathertalk-worker",
                "version": VERSION,
                "ready": ready,
                "device": self._device_label(),
                "requested_device": self.requested_device,
                "actual_device": self._actual_device,
                "degraded": bool(self._degraded),
                "fallback_reason": self._fallback_reason,
                "loaded": {
                    "avatar_id": self._avatar_id,
                    "fps": self._fps,
                    "frames": self._frame_count,
                },
                "queue": {
                    "audio_bytes": int(self._audio.nbytes),
                    "frames_generated_total": frames_gen,
                    "frames": frames_gen,  # deprecated alias of frames_generated_total
                },
                "uptime_s": round(time.time() - self.started_at, 3),
            }

    def state(self) -> dict:
        with self.lock:
            hidden = self._hidden
            total_groups = (hidden.shape[0] // 2) if hidden is not None else 0
            queue_depth = max(0, total_groups - self._video_index)
            elapsed = (time.time() - self._first_frame_time) if self._first_frame_time > 0 else 0.0
            fps_actual = (self._frames_generated / elapsed) if elapsed > 0 else 0.0
            return {
                "ready": bool(self._ready),
                "state": self._state,
                "avatar_id": self._avatar_id,
                "frames_generated": int(self._frames_generated),
                "fps_actual": round(fps_actual, 3),
                "dropped_audio_bytes": int(self._dropped_audio_bytes),
                "last_encode_ms": round(self._last_encode_ms, 3),
                "last_infer_ms": round(self._last_infer_ms, 3),
                "queue_depth": int(queue_depth),
                "picker_index": int(getattr(self._picker, "index", -1)),
                "picker_speaking": bool(getattr(self._picker, "speaking", False)),
            }

    def snapshot_jpeg(self):
        with self.lock:
            return self._latest_jpeg, self._seq, self._ready

    def stop(self) -> None:
        self.running = False


# ====================================================================== HTTP
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"FeatherTalkWorker/{VERSION}"

    @property
    def worker(self) -> FeatherTalkWorker:
        return self.server.worker  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):  # noqa: A003
        # Core 每秒轮询 /state /health，成功访问不写 info
        try:
            path = (self.path or "").split("?", 1)[0]
        except Exception:  # noqa: BLE001
            path = ""
        if path in ("/health", "/state", "/livez", "/readyz"):
            return
        _log(f"{self.address_string()} {fmt % args}")

    # -------------------------------------------------------------- helpers
    def _cors(self) -> None:
        # 阶段1：服务只绑 127.0.0.1，浏览器到不了这里；不再发 CORS *。
        return

    def _send_json(self, code: int, obj: dict) -> None:
        try:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        except Exception:  # noqa: BLE001
            body = b'{"ok":false,"error":"json encode failed"}'
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            self.end_headers()
            self.wfile.write(body)
        except Exception:  # noqa: BLE001
            pass

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:  # noqa: BLE001
            length = 0
        if length <= 0:
            return b""
        try:
            return self.rfile.read(length)
        except Exception:  # noqa: BLE001
            return b""

    # -------------------------------------------------------------- verbs
    def do_OPTIONS(self):  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        w = self.worker
        try:
            if path == "/livez":
                self._send_json(200, w.livez())
            elif path == "/readyz":
                body = w.readyz()
                self._send_json(200 if body.get("ready") else 503, body)
            elif path == "/health":
                self._send_json(200, w.health())
            elif path == "/state":
                self._send_json(200, w.state())
            elif path == "/frame.jpg":
                jpeg, _seq, _ready = w.snapshot_jpeg()
                if not jpeg:
                    self._send_json(503, {"ok": False, "error": "no frame"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpeg)))
                self.send_header("Cache-Control", "no-cache")
                self._cors()
                self.end_headers()
                self.wfile.write(jpeg)
            elif path == "/mjpeg":
                self._stream_mjpeg(w)
            else:
                self._send_json(404, {"ok": False, "error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            self._send_json(200, {"ok": False, "error": f"{type(e).__name__}: {e}"})

    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        w = self.worker
        try:
            if path == "/load":
                try:
                    spec = json.loads(self._read_body() or b"{}")
                except Exception as e:  # noqa: BLE001
                    self._send_json(200, {"ok": False, "error": f"bad json: {e}",
                                          "rolled_back": w._ready})
                    return
                self._send_json(200, w.load(spec))
            elif path == "/unload":
                self._read_body()
                self._send_json(200, w.unload())
            elif path == "/audio":
                qs = parse_qs(parsed.query)
                try:
                    sr = int((qs.get("sr") or ["24000"])[0])
                except Exception:  # noqa: BLE001
                    sr = 24000
                body = self._read_body()
                added = w.feed(body, sr)
                self._send_json(202, {"ok": True, "accepted_bytes": len(body),
                                      "samples_16k": added})
            elif path == "/ctrl/interrupt":
                self._read_body()
                self._send_json(200, {"ok": True, "cleared_bytes": w.interrupt()})
            elif path == "/ctrl/idle":
                self._read_body()
                w.idle()
                self._send_json(200, {"ok": True})
            else:
                self._send_json(404, {"ok": False, "error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            self._send_json(200, {"ok": False, "error": f"{type(e).__name__}: {e}"})

    def _stream_mjpeg(self, w: FeatherTalkWorker) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self._cors()
        self.end_headers()
        last_seq = -1
        last_sent = 0.0
        while w.running:
            jpeg, seq, _ready = w.snapshot_jpeg()
            now = time.time()
            if jpeg and (seq != last_seq or (now - last_sent) >= (1.0 / STREAM_FPS_IDLE)):
                try:
                    self.wfile.write(b"--frame\r\n")
                    self.wfile.write(b"Content-Type: image/jpeg\r\n")
                    self.wfile.write(f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii"))
                    self.wfile.write(jpeg)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
                last_seq = seq
                last_sent = now
            time.sleep(0.02)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, worker: FeatherTalkWorker):
        super().__init__(addr, handler)
        self.worker = worker


# ====================================================================== main
def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="FeatherTalk avatar worker (SPEC §7)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--allowed-data-root", default="/opt/voice-agent-data/avatars")
    parser.add_argument("--device", default="cpu", choices=["auto", "cpu", "cuda"])
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--fallback", default="error", choices=["error", "cpu"])
    parser.add_argument("--requested-device", default="")
    parser.add_argument("--fallback-reason", default="")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    worker = FeatherTalkWorker(
        allowed_root=args.allowed_data_root,
        device=args.device,
        threads=args.threads,
        host=args.host,
        port=args.port,
        fallback=args.fallback,
        requested_device=args.requested_device or args.device,
        fallback_reason=args.fallback_reason,
    )
    worker.start()
    server = _Server((args.host, args.port), _Handler, worker)

    def _shutdown(_signum, _frame):
        worker.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _shutdown)
        except Exception:  # noqa: BLE001
            pass

    _log(f"listening on {args.host}:{args.port} root={worker.allowed_root} "
         f"device={worker._device_label()} threads={worker.threads}")
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        worker.stop()
        try:
            server.server_close()
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
