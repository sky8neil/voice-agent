"""Provider Adapters（Stage 2）

import 本包即完成所有 Provider 注册（@register 副作用）。
Core 只通过 base.py 的抽象接口使用它们 —— 无 if/elif provider 分支。
"""
from __future__ import annotations

# 基础抽象（必须最先）
from gateway.adapters.base import (  # noqa: F401
    ASRProvider,
    ComponentProvider,
    HealthStatus,
    KWSProvider,
    LLMProvider,
    TTSProvider,
    UIAdapter,
    available,
    get_provider_class,
    register,
)

# 真实实现（import 触发注册）
from gateway.adapters.hermes_llm_adapter import HermesLLMAdapter  # noqa: F401,E402
from gateway.adapters.kws_adapter import VoiceKwsAdapter, translate_native  # noqa: F401,E402
from gateway.adapters.qwen_tts_adapter import QwenTTSAdapter  # noqa: F401,E402
from gateway.adapters.vllm_asr_adapter import VllmASRAdapter  # noqa: F401,E402

__all__ = [
    "ASRProvider",
    "ComponentProvider",
    "HealthStatus",
    "KWSProvider",
    "LLMProvider",
    "TTSProvider",
    "UIAdapter",
    "available",
    "get_provider_class",
    "register",
    "HermesLLMAdapter",
    "QwenTTSAdapter",
    "VllmASRAdapter",
    "VoiceKwsAdapter",
    "translate_native",
]
