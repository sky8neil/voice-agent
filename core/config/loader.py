"""Core · 统一配置读取层（Stage 4）

设计目标（用户 Stage 4 规格）:
  · **统一读取层**，兼容现有 .env
  · 不一次性迁移所有旧配置
  · 配置缺失时保持当前行为，绝不导致生产服务起不来

优先级（**关键**）:
    环境变量(.env)  >  config/voice.yaml  >  内置默认值

    这样做的理由：当前生产的一切开关都写在 .env 里且**已验证稳定**。
    让 .env 优先 = 本层对现有行为**零影响**；voice.yaml 只负责
    「补缺项 + 提供统一视图 + 作为后续迁移的目标形态」。

安全性:
  · 任何异常都被吞掉（解析失败、文件缺失、权限问题）→ 回落默认值
  · **绝不读取/打印密钥**：本层只暴露非敏感项；密钥类 ENV 仅在 .env 里存在
  · 本模块被 import 时**没有任何副作用**（不加载 .env、不改 os.environ）
    显式调用 load_dotenv() 才加载。
"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ------------------------------------------------------------------ 路径定位
_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_YAML = _REPO_ROOT / "config" / "voice.yaml"
DEFAULT_DOTENV = _REPO_ROOT / ".env"


def yaml_path() -> Path:
    """voice.yaml 位置（可用 VOICE_CONFIG 覆盖，便于测试）。"""
    return Path(os.environ.get("VOICE_CONFIG") or DEFAULT_YAML)


def dotenv_path() -> Path:
    return Path(os.environ.get("VOICE_DOTENV") or DEFAULT_DOTENV)


# --------------------------------------------------------------- 内置默认值
# 与当前生产行为一致（.env 缺项时的兜底 —— 保证「缺失即维持现状」）
DEFAULTS: Dict[str, Any] = {
    "version": 1,
    "gateway.host": "0.0.0.0",
    "gateway.port": 8000,
    "gateway.health_path": "/gateway/health",
    "gateway.ws_path": "/gateway/ws",
    "asr.endpoint": "http://127.0.0.1:8010",
    "asr.health_path": "/health",
    "asr.host": "0.0.0.0",
    "asr.port": 8010,
    "asr.proc_pattern": "vllm serve",
    "tts.endpoint": "http://127.0.0.1:8021",
    "tts.health_path": "/health",
    "tts.models_path": "/v1/models",
    "tts.host": "127.0.0.1",
    "tts.port": 8021,
    "tts.proc_pattern": "tts-server --model",
    "kws.endpoint": "http://127.0.0.1:8070",
    "kws.port": 8070,
    "kws.health_path": "/health",
    "kws.systemd_unit": "voice-kws",
    "kws.keyword": "哈喽哈喽",
    "controller.launch_user": "neilxu",
    "controller.workdir": "/opt/voice-agent",
    "controller.proc_pattern": "voice_agent_stage2.py",
    "controller.launch_cmd": (
        "cd /opt/voice-agent && .venv/bin/python -u voice_agent_stage2.py"
        " -t webrtc --host 0.0.0.0 --port 8000"
    ),
    "controller.log": "/mnt/1T/voice-agent.log",
    "state.status_path": "/tmp/voice-agent-kws-status.json",
    "idle.warm_idle_seconds": 60,
    "idle.tts_unload_seconds": 600,
    "logs.core": "/mnt/1T/voice-agent.log",
    "logs.asr": "/mnt/1T/vllm-serve.log",
    "logs.tts": "/opt/voice-agent-data/logs/tts/main-8021.log",
    "logs.launch": "/mnt/1T/gpu-worker-launch.log",
    "logs.kws": "journal:voice-kws",
    # --- FeatherTalk Stage1: Avatar 后端开关（默认 live2d，绝不影响现状）---
    "avatar.backend": "live2d",           # ← AVATAR_BACKEND (live2d | feathertalk)
    # --- FeatherTalk Stage2: profile / worker（只增，不改变上面既有键）---
    "avatar.profile": "",                 # ← AVATAR_PROFILE
    "avatar.data_dir": "/opt/voice-agent-data/avatars",  # ← VOICE_AVATAR_DATA_DIR
    "avatar.feathertalk.endpoint": "http://127.0.0.1:8099",  # ← FEATHERTALK_ENDPOINT
    "avatar.feathertalk.video_port": 8099,                   # ← FEATHERTALK_VIDEO_PORT
    "avatar.feathertalk.device": "auto",                     # ← FEATHERTALK_DEVICE
    "avatar.feathertalk.threads": 2,                         # ← FEATHERTALK_THREADS
    "avatar.feathertalk.fps": 25,                            # ← FEATHERTALK_FPS
    "avatar.feathertalk.queue_max": 256,                     # ← FEATHERTALK_QUEUE_MAX
    "feathertalk.endpoint": "http://127.0.0.1:8099",   # ← FEATHERTALK_ENDPOINT
    "feathertalk.threads": 4,             # ← FEATHERTALK_THREADS (CPU threads)
    # --- 统一推理设备配置（Avatar CPU/GPU 切换唯一配置键）---
    "inference.avatar.device": "cpu",     # ← AVATAR_INFERENCE_DEVICE (cpu | cuda)
    "inference.avatar.gpu_id": 0,         # ← AVATAR_INFERENCE_GPU_ID
    "inference.avatar.fallback": "error",  # ← AVATAR_INFERENCE_FALLBACK (error | cpu)
    # --- Hermes Chat Agent 后端（官方 api_server，仅回环；默认保持原后端）---
    # 注意：HERMES_API_KEY **不**出现在这里/ENV_MAP —— 只在适配器里从环境变量读，
    #       避免 snapshot() 把密钥暴露给 doctor。
    "llm.backend": "original",            # ← LLM_BACKEND (original | hermes)
    "llm.hermes.base_url": "http://127.0.0.1:8642",  # ← HERMES_API_BASE
    "llm.hermes.agent": "chat",           # ← HERMES_API_AGENT
    "llm.hermes.user": "sky",             # ← HERMES_API_USER
    "llm.hermes.timeout": 120,            # ← HERMES_API_TIMEOUT
    "llm.hermes.stream": True,            # ← HERMES_API_STREAM
    "llm.hermes.session_strategy": "per_user",  # ← HERMES_SESSION_STRATEGY
    "llm.hermes.session_map_path": "/mnt/1T/voice-agent-hermes-sessions.json",  # ← HERMES_SESSION_MAP
    # --- GPU 监督器策略（唯一维护点 config/voice.yaml；改完 ≤10s 生效，无需重启）---
    # 默认值 = 当前生产行为，保证缺项/解析失败时行为与改动前完全一致。
    "gpu_supervisor.control_enabled": True,    # ← GPU_SUPERVISOR_CONTROL_ENABLED
    "gpu_supervisor.control_allow": "asr,tts",  # ← GPU_SUPERVISOR_CONTROL_ALLOW
    "gpu_supervisor.auto_recover": True,       # ← GPU_SUPERVISOR_AUTO_RECOVER
    "gpu_supervisor.recover_grace_s": 600,     # ← AUTO_RECOVER_GRACE
    "gpu_supervisor.park": "none",             # ← GPU_SUPERVISOR_PARK（新增：none|asr|tts|all）
}


# ----------------------------------------------------- yaml 键 ←→ .env 变量映射
# 一个 yaml 键可以对应多个候选 ENV（按顺序取第一个存在的），用于平滑兼容旧命名。
ENV_MAP: Dict[str, Tuple[str, ...]] = {
    "gateway.host": ("GATEWAY_HOST",),
    "gateway.port": ("GATEWAY_PORT",),
    "gateway.health_path": ("GATEWAY_HEALTH_PATH",),
    "gateway.ws_path": ("GATEWAY_WS_PATH",),
    "asr.endpoint": ("ASR_ENDPOINT",),
    "asr.health_path": ("ASR_HEALTH_PATH",),
    "asr.host": ("ASR_HOST",),
    "asr.port": ("ASR_PORT",),
    "asr.proc_pattern": ("ASR_PROC_PATTERN",),
    "tts.endpoint": ("TTS_ENDPOINT",),
    "tts.models_path": ("TTS_MODELS_PATH",),
    "tts.health_path": ("TTS_HEALTH_PATH",),
    "tts.host": ("TTS_HOST",),
    "tts.port": ("TTS_PORT",),
    "tts.proc_pattern": ("TTS_PROC_PATTERN",),
    "kws.endpoint": ("KWS_ENDPOINT",),
    "kws.health_path": ("KWS_HEALTH_PATH",),
    "kws.systemd_unit": ("KWS_SYSTEMD_UNIT",),
    "controller.launch_user": ("CONTROLLER_USER",),
    "controller.workdir": ("CONTROLLER_WORKDIR",),
    "controller.proc_pattern": ("CONTROLLER_PROC_PATTERN",),
    "controller.launch_cmd": ("CONTROLLER_LAUNCH_CMD",),
    "controller.log": ("CORE_LOG", "VOICE_AGENT_LOG"),
    "state.status_path": ("VOICE_STATUS_PATH",),
    "idle.warm_idle_seconds": ("KWS_ACTIVE_IDLE_SECONDS", "ACTIVE_IDLE_SECONDS"),
    "idle.tts_unload_seconds": ("KWS_WARM_IDLE_SECONDS", "WARM_IDLE_SECONDS"),
    "logs.core": ("CORE_LOG", "VOICE_AGENT_LOG"),
    "logs.asr": ("ASR_LOG",),
    "logs.tts": ("TTS_LOG",),
    "logs.launch": ("CPU_LAUNCH_LOG",),
    "logs.kws": ("KWS_LOG",),
    "avatar.backend": ("AVATAR_BACKEND",),
    "avatar.profile": ("AVATAR_PROFILE",),
    "avatar.data_dir": ("VOICE_AVATAR_DATA_DIR",),
    "avatar.feathertalk.endpoint": ("FEATHERTALK_ENDPOINT",),
    "avatar.feathertalk.video_port": ("FEATHERTALK_VIDEO_PORT",),
    "avatar.feathertalk.device": ("FEATHERTALK_DEVICE",),
    "avatar.feathertalk.threads": ("FEATHERTALK_THREADS",),
    "avatar.feathertalk.fps": ("FEATHERTALK_FPS",),
    "avatar.feathertalk.queue_max": ("FEATHERTALK_QUEUE_MAX",),
    "feathertalk.endpoint": ("FEATHERTALK_ENDPOINT",),
    "feathertalk.threads": ("FEATHERTALK_THREADS",),
    # --- 统一推理设备配置（仅使用 AVATAR_INFERENCE_*，禁止复用旧 FEATHERTALK_DEVICE）---
    "inference.avatar.device": ("AVATAR_INFERENCE_DEVICE",),
    "inference.avatar.gpu_id": ("AVATAR_INFERENCE_GPU_ID",),
    "inference.avatar.fallback": ("AVATAR_INFERENCE_FALLBACK",),
    # --- Hermes Chat Agent（HERMES_API_KEY 故意不在此处）---
    "llm.backend": ("LLM_BACKEND",),
    "llm.hermes.base_url": ("HERMES_API_BASE",),
    "llm.hermes.agent": ("HERMES_API_AGENT",),
    "llm.hermes.user": ("HERMES_API_USER",),
    "llm.hermes.timeout": ("HERMES_API_TIMEOUT",),
    "llm.hermes.stream": ("HERMES_API_STREAM",),
    "llm.hermes.session_strategy": ("HERMES_SESSION_STRATEGY",),
    "llm.hermes.session_map_path": ("HERMES_SESSION_MAP",),
    # --- GPU 监督器策略（复用既有 ENV 名；park 为新增可选覆盖）---
    "gpu_supervisor.control_enabled": ("GPU_SUPERVISOR_CONTROL_ENABLED",),
    "gpu_supervisor.control_allow": ("GPU_SUPERVISOR_CONTROL_ALLOW",),
    "gpu_supervisor.auto_recover": ("GPU_SUPERVISOR_AUTO_RECOVER",),
    "gpu_supervisor.recover_grace_s": ("AUTO_RECOVER_GRACE",),
    "gpu_supervisor.park": ("GPU_SUPERVISOR_PARK",),
}

# ------------------------------------------------- 从相关 ENV 推导 endpoint
# 旧 .env 只提供 *_READY_URL / *_EVENTS_WS，这里做无损推导，保持兼容。
_DERIVE: Dict[str, Tuple[str, ...]] = {
    "asr.endpoint": ("ASR_READY_URL",),
    "tts.endpoint": ("TTS_READY_URL",),
    "kws.endpoint": ("KWS_EVENTS_WS", "KWS_AUDIO_WS"),
}

_INT_KEYS = {
    "gateway.port", "asr.port", "tts.port", "version",
    "idle.warm_idle_seconds", "idle.tts_unload_seconds",
    "feathertalk.threads",
    "avatar.feathertalk.video_port",
    "avatar.feathertalk.threads",
    "avatar.feathertalk.fps",
    "avatar.feathertalk.queue_max",
    "llm.hermes.timeout",
    "gpu_supervisor.recover_grace_s",
    "inference.avatar.gpu_id",
}

# 需要把 "0/false/no/off" 强制转成 False 的布尔键
_BOOL_KEYS = {
    "llm.hermes.stream",
    "gpu_supervisor.control_enabled",
    "gpu_supervisor.auto_recover",
}

# 需要归一化为 list[str]（去空、去重、保序）的键；兼容 yaml 列表与逗号串
_LIST_KEYS = {
    "gpu_supervisor.control_allow",
}


# ------------------------------------------------------------------ .env 加载
def load_dotenv(path: Optional[Path] = None, *, override: bool = False) -> int:
    """把 .env 读进 os.environ（默认 **不覆盖** 已存在的变量）。

    只做最小解析（KEY=VALUE），支持注释、空行、单双引号。
    **不打印任何值**。返回载入条数。**绝不抛异常**。
    """
    p = Path(path) if path else dotenv_path()
    n = 0
    try:
        if not p.is_file():
            return 0
        for raw in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k = k.strip()
            if k.startswith("export "):
                k = k[7:].strip()
            if not k:
                continue
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            if override or k not in os.environ:
                os.environ[k] = v
                n += 1
    except Exception:  # noqa: BLE001 — 配置问题绝不允许影响调用方
        return n
    return n


# ------------------------------------------------------------------ yaml 读取
# 热重载缓存：以默认路径的 (mtime_ns, size) 失效；未变→直接用缓存，变了→重解析。
# 解析失败 → 返回**上一次成功结果**并记录 _YAML_ERRORS，绝不抛异常。
_YAML_CACHE: Optional[Dict[str, Any]] = None
_YAML_CACHE_STAT: Optional[Tuple[int, int]] = None
_YAML_CACHE_PATH: Optional[str] = None
_YAML_ERRORS: List[str] = []
_YAML_LOCK = threading.Lock()


def _flatten(d: Dict[str, Any], prefix: str = "") -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in (d or {}).items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flatten(v, f"{key}."))
        else:
            out[key] = v
    return out


def _mini_yaml(text: str) -> Dict[str, Any]:
    """PyYAML 不可用时的极简兜底（仅支持本项目用的两层结构）。"""
    root: Dict[str, Any] = {}
    cur: Optional[str] = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line[0].isspace():
            k, _, v = line.partition(":")
            k = k.strip()
            if v.strip():
                root[k] = v.strip().strip("'\"")
                cur = None
            else:
                cur = k
                root.setdefault(cur, {})
            continue
        if cur:
            k, _, v = line.strip().partition(":")
            v = v.strip().strip("'\"")
            root[cur][k.strip()] = v
    return root


def _stat_sig(p: Path) -> Optional[Tuple[int, int]]:
    """(mtime_ns, size)；读不到返回 None。"""
    try:
        st = p.stat()
        return (st.st_mtime_ns, st.st_size)
    except Exception:  # noqa: BLE001
        return None


def _parse_yaml_file(p: Path) -> Tuple[Dict[str, Any], bool]:
    """解析并扁平化单个 yaml 文件。返回 (flat, ok)。

    ok=False 表示「读不到 / 彻底解析失败」，调用方可回落到上一次成功结果。
    任何异常都被吞掉，绝不抛出。
    """
    _YAML_ERRORS.clear()
    try:
        if not p.is_file():
            _YAML_ERRORS.append(f"文件不存在: {p}")
            return {}, False
        text = p.read_text(encoding="utf-8", errors="ignore")
    except Exception as e:  # noqa: BLE001
        _YAML_ERRORS.append(f"读取失败: {type(e).__name__}: {e}")
        return {}, False
    data: Dict[str, Any] = {}
    try:
        import yaml  # type: ignore
    except Exception:  # noqa: BLE001 — 没有 PyYAML 也能活：用内置极简解析器兜底
        yaml = None  # type: ignore
    if yaml is None:
        _YAML_ERRORS.append("PyYAML 不可用，已使用内置解析器")
        data = _mini_yaml(text)
        if not data:
            _YAML_ERRORS.append("内置解析器也得到空结果")
            return {}, False
    else:
        try:
            data = yaml.safe_load(text) or {}
        except Exception as e:  # noqa: BLE001 — 语法错误 → 真失败（回落上一次成功结果）
            _YAML_ERRORS.append(f"PyYAML 解析失败: {type(e).__name__}: {e}")
            return {}, False
    if not isinstance(data, dict):
        _YAML_ERRORS.append(f"顶层不是 mapping（{type(data).__name__}），已忽略")
        return {}, False
    return _flatten_safe(data), True


def load_yaml(path: Optional[Path] = None, *, use_cache: bool = True) -> Dict[str, Any]:
    """读 voice.yaml 并**扁平化**为 'a.b.c' 键。任何异常 → 回落（不抛）。

    缓存语义（R2 热重载）:
      · 默认路径 + use_cache=True：按 (mtime_ns, size) 失效
          - 未变 → 直接返回缓存
          - 变了 / 首次 → 重新解析并更新缓存
          - 解析失败 → 返回**上一次成功结果**并记录 _YAML_ERRORS
      · use_cache=False 或显式传 path：**不读也不写缓存**（保持既有语义）
    """
    global _YAML_CACHE, _YAML_CACHE_STAT, _YAML_CACHE_PATH
    explicit = path is not None
    p = Path(path) if explicit else yaml_path()
    if not (use_cache and not explicit):
        flat, _ok = _parse_yaml_file(p)
        return flat
    with _YAML_LOCK:
        sig = _stat_sig(p)
        if (sig is not None and _YAML_CACHE is not None
                and _YAML_CACHE_STAT == sig and _YAML_CACHE_PATH == str(p)):
            return _YAML_CACHE
        flat, ok = _parse_yaml_file(p)
        if ok:
            _YAML_CACHE = flat
            _YAML_CACHE_STAT = sig
            _YAML_CACHE_PATH = str(p)
            return flat
        # 解析失败：返回上一次成功结果（若有），否则返回本次空结果
        if _YAML_CACHE is not None:
            return _YAML_CACHE
        return flat


def _flatten_safe(d: Any) -> Dict[str, Any]:
    try:
        return _flatten(d if isinstance(d, dict) else {})
    except Exception:  # noqa: BLE001
        return {}


def _parse_list(value: Any) -> List[str]:
    """归一化为 list[str]：去空、去重、保序。兼容 yaml 列表与 "a,b" 字符串。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = str(value).split(",")
    out: List[str] = []
    for x in items:
        s = str(x).strip()
        if s and s not in out:
            out.append(s)
    return out


def _parse_park(value: Any) -> str:
    """归一化 park 为规范逗号串（保序去重，小写）：none | all | asr | tts | a,b。"""
    if isinstance(value, (list, tuple, set)):
        items = [str(x).strip().lower() for x in value]
    else:
        items = [x.strip().lower() for x in str(value or "").split(",")]
    out: List[str] = []
    for x in items:
        if x and x not in out:
            out.append(x)
    if not out or "none" in out:
        return "none"
    return ",".join(out)


def _coerce(key: str, value: Any) -> Any:
    if key in _INT_KEYS:
        try:
            return int(str(value).strip())
        except Exception:  # noqa: BLE001
            return value
    if key in _BOOL_KEYS:
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() not in ("0", "false", "no", "off", "")
    if key in _LIST_KEYS:
        return _parse_list(value)
    if key == "gpu_supervisor.park":
        return _parse_park(value)
    return value


# ------------------------------------------------------------------ 取值 API
def resolve(key: str, default: Any = None) -> Tuple[Any, str]:
    """返回 (值, 来源)。来源 ∈ {"env", "env-derived", "yaml", "default", "missing"}。"""
    # 1) .env / 环境变量
    for var in ENV_MAP.get(key, ()):
        v = os.environ.get(var)
        if v is not None and v != "":
            return _coerce(key, v), "env"
    # 2) 从相关 ENV 推导（保持旧 .env 兼容）
    for var in _DERIVE.get(key, ()):
        v = os.environ.get(var)
        if v:
            return _coerce(key, _derive_endpoint(v)), "env-derived"
    # 3) voice.yaml
    flat = load_yaml()
    if key in flat and flat[key] not in (None, ""):
        return _coerce(key, flat[key]), "yaml"
    # 4) 内置默认
    if key in DEFAULTS:
        return _coerce(key, DEFAULTS[key]), "default"
    return default, "missing"


def _derive_endpoint(url: str) -> str:
    """http://127.0.0.1:8010/health -> http://127.0.0.1:8010"""
    u = str(url).strip()
    for ws in ("ws://", "wss://"):
        if u.startswith(ws):
            u = "http://" + u[len(ws):]
            break
    try:
        from urllib.parse import urlsplit

        s = urlsplit(u)
        if s.scheme and s.netloc:
            return f"{s.scheme}://{s.netloc}"
    except Exception:  # noqa: BLE001
        pass
    return u


def get(key: str, default: Any = None) -> Any:
    """取单个配置值（env > yaml > 默认）。"""
    return resolve(key, default)[0]


def get_int(key: str, default: int = 0) -> int:
    try:
        return int(get(key, default))
    except Exception:  # noqa: BLE001
        return default


def url(service: str, path_key: str = "health_path") -> str:
    """拼出某服务的完整 URL，例如 url('tts') -> http://127.0.0.1:8021/health"""
    base = str(get(f"{service}.endpoint", "")).rstrip("/")
    p = str(get(f"{service}.{path_key}", "") or "")
    if not p:
        return base
    return base + (p if p.startswith("/") else "/" + p)


def snapshot() -> Dict[str, Any]:
    """全量有效配置 + 来源（供 doctor 展示；**不含任何密钥**）。"""
    out: Dict[str, Any] = {}
    for k in sorted(set(DEFAULTS) | set(ENV_MAP) | set(load_yaml())):
        v, src = resolve(k)
        if v is None and src == "missing":
            continue
        out[k] = {"value": v, "source": src}
    return out


def health_report() -> Dict[str, Any]:
    """配置层自检：文件是否可读、有无解析错误、与 .env 是否一致。"""
    p = yaml_path()
    flat = load_yaml(use_cache=False)
    errs = list(_YAML_ERRORS)
    if p.is_file() and not flat:
        errs.append("voice.yaml 存在但解析出 0 个键（语法错误？）")
    return {
        "yaml_path": str(p),
        "yaml_exists": p.is_file(),
        "yaml_keys": len(flat),
        "dotenv_path": str(dotenv_path()),
        "dotenv_exists": dotenv_path().is_file(),
        "keys_total": len(snapshot()),
        "errors": errs,
    }
