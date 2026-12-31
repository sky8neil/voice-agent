"""Core · 统一配置（Stage 4）

对外只用::

    from core.config import loader as cfg
    cfg.get("tts.endpoint")
    cfg.url("tts")                      # http://127.0.0.1:8021/health

优先级：环境变量(.env) > config/voice.yaml > 内置默认值。
本包被 import 时无副作用（不加载 .env、不改 os.environ）。
"""
from __future__ import annotations

from core.config import loader  # noqa: F401

__all__ = ["loader"]
