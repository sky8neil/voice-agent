"""Provider Adapter 统一接口（Stage 2）— ASR / TTS / LLM / KWS / UI 抽象。

设计目标（用户 2026-09-11）:
    以后即使更换 Qwen ASR / Whisper / 其他 TTS / 云 TTS，
    Core 也**不需要修改业务逻辑** —— 只换 Adapter。

禁止形状（Core 里不得出现）:
    if provider == "qwen":
        ...
    elif provider == "xxx":
        ...

因此所有分支都收敛到「注册表 + 工厂」，Core 只认抽象基类。
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


@dataclass
class HealthStatus:
    """统一健康检查结果。"""

    ok: bool
    component: str
    detail: str = ""
    latency_ms: Optional[float] = None
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"ok": self.ok, "component": self.component, "detail": self.detail}
        if self.latency_ms is not None:
            d["latency_ms"] = round(self.latency_ms, 1)
        if self.extra:
            d["extra"] = self.extra
        return d


class ComponentProvider(abc.ABC):
    """所有 Provider 的公共父类。"""

    #: 注册表用的短名（例："vllm" / "qwen" / "hermes"）
    name: str = "abstract"

    @abc.abstractmethod
    async def health(self) -> HealthStatus:
        """健康检查。**必须自己吞掉异常**并返回 ok=False，不得上抛。"""


class ASRProvider(ComponentProvider):
    """语音识别抽象。

    非流式一次性转写。
        await asr.transcribe(pcm16_bytes, sample_rate=16000) -> "你好"
    """

    @abc.abstractmethod
    async def transcribe(
        self,
        audio: bytes,
        *,
        sample_rate: int = 16000,
        language: Optional[str] = None,
    ) -> str:
        ...

    async def close(self) -> None:  # 可选
        pass


class TTSProvider(ComponentProvider):
    """语音合成抽象。

    ⚠️ 生命周期（start/stop）在本抽象中**只做声明**：
       真实实现委托给 Core 的 gpu_manager，Adapter 不得自己 kill/起进程。
    """

    @abc.abstractmethod
    async def synthesize(
        self,
        text: str,
        *,
        voice: Optional[str] = None,
        sample_rate: int = 24000,
    ) -> bytes:
        """返回 PCM16 字节（s16le 单声道）。"""

    async def start(self) -> bool:
        """请求就绪（默认委托 Core GPU Manager）。"""
        from core.gpu_manager.facade import get_gpu_manager

        return await get_gpu_manager().ensure_tts_ready()

    async def stop(self) -> bool:
        from core.gpu_manager.facade import get_gpu_manager

        return await get_gpu_manager().stop_tts()


class LLMProvider(ComponentProvider):
    """对话模型抽象。"""

    @abc.abstractmethod
    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        stream: bool = False,
        **kwargs: Any,
    ) -> Any:
        ...


class KWSProvider(ComponentProvider):
    """唤醒词抽象（当前 voice-kws 为独立服务，Adapter 负责事件转换）。"""

    @abc.abstractmethod
    async def listen(self, on_event: Callable[[dict[str, Any]], Any]) -> None:
        """订阅唤醒事件，回调收到**统一 envelope**。"""


class UIAdapter(ComponentProvider):
    """客户端接入抽象（Gateway 侧）。"""

    kind: str = "generic"


# ------------------------------------------------------------------ 注册表
_REGISTRY: dict[str, dict[str, type]] = {
    "asr": {},
    "tts": {},
    "llm": {},
    "kws": {},
    "ui": {},
}


def register(kind: str, name: str) -> Callable[[type], type]:
    """装饰器：@register("tts", "qwen")。"""

    def deco(cls: type) -> type:
        _REGISTRY.setdefault(kind, {})[name] = cls
        return cls

    return deco


def get_provider_class(kind: str, name: str) -> Optional[type]:
    return _REGISTRY.get(kind, {}).get(name)


def available(kind: Optional[str] = None) -> dict[str, list[str]]:
    if kind:
        return {kind: sorted(_REGISTRY.get(kind, {}))}
    return {k: sorted(v) for k, v in _REGISTRY.items()}


# --------------------------------------------------------------- HTTP 探针
async def _http_probe(url: str, timeout: float = 3.0) -> tuple[bool, str]:
    """轻量 GET 探针。**永不抛异常** —— 失败即 (False, 原因)。

    不用 aiohttp（避免与主服务的 ClientSession 生命周期纠缠），
    走线程池 urllib，对事件/Gateway 侧完全无副作用。
    """
    import asyncio
    import urllib.error
    import urllib.request

    def _blocking() -> tuple[bool, str]:
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read(512).decode("utf-8", "replace")
                return resp.status == 200, f"HTTP {resp.status} {body[:120]}"
        except urllib.error.HTTPError as e:
            return False, f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            return False, f"{type(e).__name__}: {e}"

    try:
        return await asyncio.get_running_loop().run_in_executor(None, _blocking)
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
