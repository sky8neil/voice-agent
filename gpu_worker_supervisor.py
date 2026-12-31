"""兼容垫片（Stage 2, 2026-09-11 纯迁移）。

真实实现已迁移至: core.gpu_manager.supervisor
本文件仅保留旧导入路径，避免破坏既有调用方（含 tests/ 与外部脚本）。
迁移为**纯移动**：逻辑逐字节未改。可安全删除（当所有调用方改用新路径后）。
"""
from core.gpu_manager.supervisor import *          # noqa: F401,F403
from core.gpu_manager.supervisor import get_supervisor, build_default_supervisor, WorkerSpec, GpuWorkerSupervisor  # noqa: F401
