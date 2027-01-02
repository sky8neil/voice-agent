#!/usr/bin/env python3
"""Phase 4 层 2：FeatherTalk worker 加载期 CUDA 严格校验与安全降级单元测试。

使用 mock/替身模拟 ORT 会话（不加载真实 ONNX 模型、不占用 GPU）：
  1. 会话创建报 ORT/CUDA 异常
  2. 预热失败
  3. 静默回退 CPU（get_providers() 返回 CPUExecutionProvider）
  4. 业务数据错误（ValueError / FileNotFoundError）绝不触发降级
  5. fallback=error 保留旧人物与旧设备状态
  6. fallback=cpu 两路会话一起回退 CPU 并标记 degraded
  7. 后续重新加载 CUDA 成功清除旧的 degraded / fallback_reason

运行： .venv/bin/python -m unittest tests/test_feathertalk_fallback.py -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from avatar import feathertalk_worker as fw  # noqa: E402


class _FakeIO:
    def __init__(self, name: str):
        self.name = name


class _FakeSession:
    """替身 ORT InferenceSession：记录请求的 providers，可模拟静默 CPU 回退与 run 失败。"""

    def __init__(self, providers, *, silent_providers=None, fail_run=False):
        self.requested_providers = list(providers)
        self._providers = list(silent_providers if silent_providers is not None else providers)
        self.fail_run = fail_run
        self.run_calls = 0

    def get_providers(self):
        return list(self._providers)

    def get_inputs(self):
        return [_FakeIO("input"), _FakeIO("audio"), _FakeIO("waveform")]

    def get_outputs(self):
        return [_FakeIO("output"), _FakeIO("hidden")]

    def run(self, output_names, feeds):
        self.run_calls += 1
        if self.fail_run:
            raise RuntimeError("CUDA failure during prewarm")
        return [np.zeros((1, 1, 1, 1), dtype=np.float32)]


class _OrtFactory:
    """可编程的 ort.InferenceSession 替身。"""

    def __init__(self, *, mode="ok", available=None, fail_run_cuda=False):
        self.mode = mode
        self.available = list(available or ["CUDAExecutionProvider", "CPUExecutionProvider"])
        self.fail_run_cuda = fail_run_cuda
        self.calls = []  # list of (path, providers)

    def make(self, path, sess_options=None, providers=None):
        providers = list(providers or [])
        self.calls.append((path, providers))
        cuda_requested = "CUDAExecutionProvider" in providers
        if self.mode == "raise_cuda" and cuda_requested:
            raise RuntimeError("CUDAExecutionProvider initialization failed: simulated")
        if self.mode == "silent_cpu" and cuda_requested:
            return _FakeSession(providers, silent_providers=["CPUExecutionProvider"])
        if self.mode == "prewarm_fail" and cuda_requested:
            return _FakeSession(providers, fail_run=True)
        if self.mode == "prewarm_fail" and self.fail_run_cuda and not cuda_requested:
            return _FakeSession(providers, fail_run=True)
        return _FakeSession(providers)


class FeatherTalkFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ft-fallback-")
        root = Path(self.tmp.name)
        self.data_root = root / "avatars"
        self.profile_dir = self.data_root / "profiles" / "p1"
        img_dir = self.profile_dir / "full_body_img"
        lms_dir = self.profile_dir / "landmarks"
        img_dir.mkdir(parents=True)
        lms_dir.mkdir(parents=True)
        # 两帧纯色图片，满足 >=2 帧与 0 号帧可读
        for i in range(2):
            img = np.zeros((64, 64, 3), dtype=np.uint8)
            img[:, :] = (20 * i, 40, 80)
            cv2.imwrite(str(img_dir / f"{i}.jpg"), img)
            (lms_dir / f"{i}.lms").write_text("0 0\n", encoding="utf-8")
        self.model_path = self.profile_dir / "model.onnx"
        self.audio_path = self.profile_dir / "feather_hubert.onnx"
        self.model_path.write_bytes(b"fake-onnx")
        self.audio_path.write_bytes(b"fake-hubert")

    def tearDown(self):
        self.tmp.cleanup()

    def _spec(self, avatar_id="p1"):
        return {
            "avatar_id": avatar_id,
            "fps": 25,
            "resolution": {"face_crop": 152, "face_inner": 144},
            "model": {
                "path": str(self.model_path),
                "inputs": {"image": "input", "audio": "audio"},
                "output": "output",
            },
            "audio_encoder": {
                "path": str(self.audio_path),
                "sample_rate": 16000,
                "frames_per_chunk": 25,
            },
            "full_body_img": {"path": str(self.profile_dir / "full_body_img"), "count": 2, "ext": "jpg"},
            "landmarks": {"path": str(self.profile_dir / "landmarks"), "count": 2, "ext": "lms"},
        }

    def _worker(self, *, fallback="error", device="cuda"):
        return fw.FeatherTalkWorker(
            allowed_root=str(self.data_root), device=device, threads=1,
            fallback=fallback, requested_device=device,
        )

    def _run_with_factory(self, factory, fn):
        with mock.patch.object(fw.ort, "get_available_providers", side_effect=lambda: list(factory.available)), \
                mock.patch.object(fw.ort, "InferenceSession", side_effect=factory.make):
            return fn()

    # ---- 1. 会话创建失败 ----
    def test_session_creation_failure_fallback_error_preserves_old(self):
        factory = _OrtFactory(mode="ok")
        worker = self._worker(fallback="error")
        self.assertTrue(self._run_with_factory(factory, lambda: worker.load(self._spec("old")))["ok"])
        self.assertEqual(worker.health()["actual_device"], "CUDAExecutionProvider")
        old_sess = worker._video_sess

        factory.mode = "raise_cuda"
        res = self._run_with_factory(factory, lambda: worker.load(self._spec("new")))
        self.assertFalse(res["ok"])
        self.assertIn("session creation failed", res["error"])
        h = worker.health()
        self.assertTrue(h["ready"])
        self.assertEqual(h["loaded"]["avatar_id"], "old")
        self.assertEqual(h["actual_device"], "CUDAExecutionProvider")
        self.assertFalse(h["degraded"])
        self.assertIsNone(h["fallback_reason"])
        self.assertIs(worker._video_sess, old_sess)
        # 仅请求过 CUDAExecutionProvider，从未回退 CPU
        for _path, provs in factory.calls[2:]:
            self.assertEqual(provs, ["CUDAExecutionProvider"])

    def test_session_creation_failure_fallback_cpu_marks_degraded(self):
        factory = _OrtFactory(mode="raise_cuda")
        worker = self._worker(fallback="cpu")
        res = self._run_with_factory(factory, lambda: worker.load(self._spec("new")))
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["actual_device"], "CPUExecutionProvider")
        self.assertTrue(res["degraded"])
        h = worker.health()
        self.assertTrue(h["ready"])
        self.assertEqual(h["actual_device"], "CPUExecutionProvider")
        self.assertTrue(h["degraded"])
        self.assertTrue(h["fallback_reason"].startswith("cuda_load_failed: "))
        self.assertIn("session creation failed", h["fallback_reason"])
        # 首次尝试严格只传 CUDA；回退时两路会话都传 CPU
        self.assertEqual(factory.calls[0][1], ["CUDAExecutionProvider"])
        self.assertEqual(factory.calls[1][1], ["CPUExecutionProvider"])
        self.assertEqual(factory.calls[2][1], ["CPUExecutionProvider"])
        self.assertEqual(len(factory.calls), 3)
        self.assertEqual(worker._video_sess.get_providers(), ["CPUExecutionProvider"])
        self.assertEqual(worker._audio_sess.get_providers(), ["CPUExecutionProvider"])

    # ---- 2. 预热失败 ----
    def test_prewarm_failure_fallback_error_preserves_old(self):
        factory = _OrtFactory(mode="ok")
        worker = self._worker(fallback="error")
        self.assertTrue(self._run_with_factory(factory, lambda: worker.load(self._spec("old")))["ok"])
        old_sess = worker._video_sess

        factory.mode = "prewarm_fail"
        res = self._run_with_factory(factory, lambda: worker.load(self._spec("new")))
        self.assertFalse(res["ok"])
        self.assertIn("prewarm failed", res["error"])
        h = worker.health()
        self.assertEqual(h["loaded"]["avatar_id"], "old")
        self.assertEqual(h["actual_device"], "CUDAExecutionProvider")
        self.assertFalse(h["degraded"])
        self.assertIs(worker._video_sess, old_sess)

    def test_prewarm_failure_fallback_cpu_marks_degraded(self):
        factory = _OrtFactory(mode="prewarm_fail")
        worker = self._worker(fallback="cpu")
        res = self._run_with_factory(factory, lambda: worker.load(self._spec("new")))
        self.assertTrue(res["ok"], res)
        h = worker.health()
        self.assertEqual(h["actual_device"], "CPUExecutionProvider")
        self.assertTrue(h["degraded"])
        self.assertTrue(h["fallback_reason"].startswith("cuda_load_failed: "))
        self.assertIn("prewarm failed", h["fallback_reason"])
        self.assertEqual(factory.calls[0][1], ["CUDAExecutionProvider"])
        self.assertEqual(factory.calls[1][1], ["CUDAExecutionProvider"])
        self.assertEqual(factory.calls[2][1], ["CPUExecutionProvider"])
        self.assertEqual(factory.calls[3][1], ["CPUExecutionProvider"])
        self.assertEqual(worker._video_sess.get_providers(), ["CPUExecutionProvider"])
        self.assertEqual(worker._audio_sess.get_providers(), ["CPUExecutionProvider"])

    # ---- 3. 静默回退 CPU ----
    def test_silent_cpu_fallback_detected_error(self):
        factory = _OrtFactory(mode="silent_cpu")
        worker = self._worker(fallback="error")
        res = self._run_with_factory(factory, lambda: worker.load(self._spec("new")))
        self.assertFalse(res["ok"])
        self.assertIn("silently fell back", res["error"])
        h = worker.health()
        self.assertFalse(h["ready"])
        self.assertEqual(h["actual_device"], "pending_load")
        self.assertFalse(h["degraded"])

    def test_silent_cpu_fallback_detected_cpu(self):
        factory = _OrtFactory(mode="silent_cpu")
        worker = self._worker(fallback="cpu")
        res = self._run_with_factory(factory, lambda: worker.load(self._spec("new")))
        self.assertTrue(res["ok"], res)
        h = worker.health()
        self.assertEqual(h["actual_device"], "CPUExecutionProvider")
        self.assertTrue(h["degraded"])
        self.assertIn("silently fell back", h["fallback_reason"])
        self.assertEqual(worker._video_sess.get_providers(), ["CPUExecutionProvider"])
        self.assertEqual(worker._audio_sess.get_providers(), ["CPUExecutionProvider"])

    # ---- 4. 业务数据错误绝不降级 ----
    def test_business_value_error_never_falls_back(self):
        factory = _OrtFactory(mode="raise_cuda")
        worker = self._worker(fallback="cpu")
        # 先成功加载旧人物（CUDA）
        ok_factory = _OrtFactory(mode="ok")
        self.assertTrue(self._run_with_factory(ok_factory, lambda: worker.load(self._spec("old")))["ok"])
        old_sess = worker._video_sess

        bad_spec = self._spec("bad")
        bad_spec["model"]["path"] = str(self.profile_dir / "missing.onnx")
        res = self._run_with_factory(factory, lambda: worker.load(bad_spec))
        self.assertFalse(res["ok"])
        self.assertEqual(factory.calls, [])  # 未创建任何会话（尤其没有 CPU 回退）
        h = worker.health()
        self.assertTrue(h["ready"])
        self.assertEqual(h["loaded"]["avatar_id"], "old")
        self.assertEqual(h["actual_device"], "CUDAExecutionProvider")
        self.assertFalse(h["degraded"])
        self.assertIsNone(h["fallback_reason"])
        self.assertIs(worker._video_sess, old_sess)

    def test_business_path_escape_value_error_never_falls_back(self):
        factory = _OrtFactory(mode="ok")
        worker = self._worker(fallback="cpu")
        spec = self._spec("bad")
        spec["landmarks"]["path"] = "/etc"
        res = self._run_with_factory(factory, lambda: worker.load(spec))
        self.assertFalse(res["ok"])
        self.assertIn("outside allowed root", res["error"])
        self.assertEqual(factory.calls, [])
        h = worker.health()
        self.assertFalse(h["ready"])
        self.assertEqual(h["actual_device"], "pending_load")
        self.assertFalse(h["degraded"])

    def test_business_file_not_found_error_never_falls_back(self):
        factory = _OrtFactory(mode="ok")
        worker = self._worker(fallback="cpu")
        self.assertTrue(self._run_with_factory(factory, lambda: worker.load(self._spec("old")))["ok"])
        old_sess = worker._video_sess
        factory.calls.clear()

        with mock.patch.object(worker, "_prepare", side_effect=FileNotFoundError("person file missing")):
            res = self._run_with_factory(factory, lambda: worker.load(self._spec("new")))
        self.assertFalse(res["ok"])
        self.assertIn("FileNotFoundError", res["error"])
        self.assertEqual(factory.calls, [])
        h = worker.health()
        self.assertTrue(h["ready"])
        self.assertEqual(h["loaded"]["avatar_id"], "old")
        self.assertEqual(h["actual_device"], "CUDAExecutionProvider")
        self.assertFalse(h["degraded"])
        self.assertIsNone(h["fallback_reason"])
        self.assertIs(worker._video_sess, old_sess)

    # ---- 5. 重新加载 CUDA 成功清除降级状态 ----
    def test_reload_cuda_success_clears_degraded(self):
        factory = _OrtFactory(mode="raise_cuda")
        worker = self._worker(fallback="cpu")
        res1 = self._run_with_factory(factory, lambda: worker.load(self._spec("p1")))
        self.assertTrue(res1["ok"])
        h1 = worker.health()
        self.assertEqual(h1["actual_device"], "CPUExecutionProvider")
        self.assertTrue(h1["degraded"])
        self.assertIsNotNone(h1["fallback_reason"])

        factory.mode = "ok"
        res2 = self._run_with_factory(factory, lambda: worker.load(self._spec("p1")))
        self.assertTrue(res2["ok"], res2)
        self.assertFalse(res2["degraded"])
        self.assertIsNone(res2["fallback_reason"])
        h2 = worker.health()
        self.assertEqual(h2["actual_device"], "CUDAExecutionProvider")
        self.assertFalse(h2["degraded"])
        self.assertIsNone(h2["fallback_reason"])
        self.assertEqual(worker._video_sess.get_providers(), ["CUDAExecutionProvider"])
        self.assertEqual(worker._audio_sess.get_providers(), ["CUDAExecutionProvider"])

    # ---- 6. CUDA provider 不可用 ----
    def test_cuda_provider_unavailable_fallback_error(self):
        factory = _OrtFactory(mode="ok", available=["CPUExecutionProvider"])
        worker = self._worker(fallback="error")
        res = self._run_with_factory(factory, lambda: worker.load(self._spec("p1")))
        self.assertFalse(res["ok"])
        self.assertIn("CUDAExecutionProvider unavailable", res["error"])
        self.assertEqual(factory.calls, [])
        h = worker.health()
        self.assertFalse(h["ready"])
        self.assertEqual(h["actual_device"], "pending_load")
        self.assertFalse(h["degraded"])

    def test_cuda_provider_unavailable_fallback_cpu(self):
        factory = _OrtFactory(mode="ok", available=["CPUExecutionProvider"])
        worker = self._worker(fallback="cpu")
        res = self._run_with_factory(factory, lambda: worker.load(self._spec("p1")))
        self.assertTrue(res["ok"], res)
        h = worker.health()
        self.assertEqual(h["actual_device"], "CPUExecutionProvider")
        self.assertTrue(h["degraded"])
        self.assertIn("CUDAExecutionProvider unavailable", h["fallback_reason"])
        self.assertEqual(factory.calls[0][1], ["CPUExecutionProvider"])
        self.assertEqual(factory.calls[1][1], ["CPUExecutionProvider"])

    # ---- 7. 普通 CPU 模式仍正常 ----
    def test_cpu_device_normal_load(self):
        factory = _OrtFactory(mode="ok")
        worker = self._worker(fallback="error", device="cpu")
        res = self._run_with_factory(factory, lambda: worker.load(self._spec("p1")))
        self.assertTrue(res["ok"], res)
        h = worker.health()
        self.assertEqual(h["requested_device"], "cpu")
        self.assertEqual(h["actual_device"], "CPUExecutionProvider")
        self.assertFalse(h["degraded"])
        self.assertIsNone(h["fallback_reason"])
        self.assertEqual(factory.calls[0][1], ["CPUExecutionProvider"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
