"""数字人渲染抽象层（Stage FeatherTalk-1）。

结构与接口（需求 docs/tasks/2026-09-12-feathertalk-requirements.md §2/§13）::

    AvatarRenderer（抽象基类）
    ├── Live2DRenderer      —— 仅包装现有前端 Live2D 行为，不改 Live2D 代码
    └── FeatherTalkRenderer —— 子进程/HTTP 客户端壳（CPU-only，权重缺失即 unavailable）

铁律:
    · 绝不抛异常中断主链路（任何失败 → status=unavailable + 日志降级）
    · AVATAR_BACKEND=live2d 默认；切换只靠配置
"""
from avatar.base import AvatarRenderer, AvatarStatus
from avatar.live2d import Live2DRenderer
from avatar.feathertalk import FeatherTalkRenderer
from avatar.manager import get_avatar_renderer, avatar_snapshot, AVATAR_STATUS_EVENT
from avatar.registry import (
    DEFAULT_DATA_DIR,
    REGISTRY_ENV,
    AvatarProfile,
    AvatarRegistry,
)

__all__ = [
    "AvatarRenderer",
    "AvatarStatus",
    "Live2DRenderer",
    "FeatherTalkRenderer",
    "get_avatar_renderer",
    "avatar_snapshot",
    "AVATAR_STATUS_EVENT",
    "DEFAULT_DATA_DIR",
    "REGISTRY_ENV",
    "AvatarProfile",
    "AvatarRegistry",
]
