"""
gpu_worker_supervisor.py — Stage 4A：GPU Worker 控制面（Supervisor + Readiness + 状态上报）

设计依据：/opt/voice-kws/docs/ALWAYS_ON_AUDIO_GATEWAY_DESIGN.md（方案 B）
  · 本阶段【只建立控制面】：状态机 / 探测 / 计时 / 上报
  · **不真正 stop/start GPU worker**（那是 Stage 4B/4C）
    由 `GPU_SUPERVISOR_CONTROL_ENABLED` 控制，Stage 4A 默认 0。

实测得到的真实启动方式（未凭空假设 systemd）：
  ASR  : su - neilxu -c 'bash /home/neilxu/vllm-serve.sh'   (cwd /opt/vllm-pascal)
         vLLM serve :8010, 日志 /mnt/1T/vllm-serve.log, 进程属主 neilxu
         readiness: GET /health==200 ; 真就绪 = WS /v1/realtime 收到 session.created
  TTS  : bash /opt/qwentts-cpp/start-q8.sh                  (cwd /opt/qwentts-cpp)
         tts-server :8021, 日志 /opt/qwentts-cpp/logs/main-8021.log, 进程属主 root
         readiness: GET /health == {"status":"ok"} ; 真就绪 = /health + /v1/models 均 OK
         ★ Stage 3.3: 真就绪探测**不再做真实合成**（旧 POST /v1/audio/speech "好" 会
           偶发 runaway 长生成 -> CUDA OOM -> ggml abort -> SIGABRT，见 §13 取证）。
           现改为纯只读、零生成的三级判定：
             process_alive (_pids) -> port_ready (_port_up) -> health_ready (/health + /v1/models)

安全原则：
  · 任何异常都被吞掉并记入 last_error，**绝不允许**让 voice-controller 崩溃
  · stop() 用"按 pattern 找 PID + SIGTERM→SIGKILL"实现（不使用 shell pkill，避免自匹配）
  · start()/stop() 幂等：已在目标状态时直接 no-op
"""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import signal
import subprocess
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Optional

try:
    from loguru import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger(__name__)  # type: ignore

# ----------------------------------------------------------------- 状态模型
STOPPED = "STOPPED"
STARTING = "STARTING"
RUNNING = "RUNNING"
READY = "READY"
STOPPING = "STOPPING"
FAILED = "FAILED"

WAKING = "WAKING"      # Stage6 4D: 唤醒进行中（仅 TTS 用）

_ALL_STATES = (STOPPED, STARTING, WAKING, RUNNING, READY, STOPPING, FAILED)


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _envf(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _envi(name: str, default: int) -> int:
    try:
        return int(float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _envb(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


# ------------------------------------------------ 策略键（统一配置层收口点）
# 运行期由 refresh_policy() 从 core.config.loader 重新解析（env > yaml > 默认）。
POLICY_KEYS = (
    "control_enabled",
    "control_allow",
    "auto_recover",
    "recover_grace_s",
    "park",
)
_POLICY_CFG = {k: f"gpu_supervisor.{k}" for k in POLICY_KEYS}


def _policy_resolve(key: str, fallback: Any) -> Any:
    """从统一配置层取值；任何异常都回落 fallback（绝不抛）。"""
    try:
        from core.config import loader

        return loader.resolve(_POLICY_CFG[key], fallback)[0]
    except Exception:  # noqa: BLE001
        return fallback


def _as_bool(value: Any) -> bool:
    """R5 策略 API 用：严格布尔归一化；非法 raise ValueError。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
    raise ValueError(f"expected boolean, got {value!r}")


def _as_name_list(value: Any) -> List[str]:
    """R5 策略 API 用：归一化为 list[str]（去空、去重、保序）；非法 raise ValueError。"""
    if isinstance(value, (list, tuple, set)):
        items = list(value)
    elif isinstance(value, str):
        items = value.split(",")
    else:
        raise ValueError(f"expected list or comma string, got {value!r}")
    out: List[str] = []
    for x in items:
        s = str(x).strip()
        if s and s not in out:
            out.append(s)
    return out


# ----------------------------------------------------------------- 计时
@dataclass
class StartTimeline:
    """T0–T5 冷启动阶段计时（本阶段只做埋点；真实冷启动数据待 Stage 4B/4C）"""

    t0: float = 0.0          # 收到 start 请求
    t1: Optional[float] = None   # process spawned（进程出现）
    t2: Optional[float] = None   # port listening
    t3: Optional[float] = None   # API/WS 可连接
    t4: Optional[float] = None   # service ready（服务级就绪）
    t5: Optional[float] = None   # first real request ready（真就绪）
    note: str = ""

    def mark(self, stage: int) -> float:
        now = time.monotonic()
        if stage == 0:
            self.t0 = now
        else:
            setattr(self, f"t{stage}", now)
        return now

    def _d(self, a: Optional[float], b: Optional[float]) -> Optional[float]:
        if a is None or b is None:
            return None
        return round((b - a) * 1000, 1)

    def as_dict(self) -> Dict[str, Any]:
        ref = self.t0 or time.monotonic()
        def rel(x: Optional[float]) -> Optional[float]:
            return None if x is None else round((x - ref) * 1000, 1)
        return {
            "T0_start_ms": 0.0,
            "T1_spawned_ms": rel(self.t1),
            "T2_port_ms": rel(self.t2),
            "T3_api_ms": rel(self.t3),
            "T4_ready_ms": rel(self.t4),
            "T5_first_request_ms": rel(self.t5),
            "T1_T2_ms": self._d(self.t1, self.t2),
            "T2_T3_ms": self._d(self.t2, self.t3),
            "T3_T4_ms": self._d(self.t3, self.t4),
            "T4_T5_ms": self._d(self.t4, self.t5),
            "total_ms": rel(self.t5 or self.t4 or self.t3 or self.t2 or self.t1),
            "note": self.note,
        }


CPU_LAUNCH_LOG = os.environ.get("CPU_LAUNCH_LOG",
                                 "/mnt/1T/gpu-worker-launch.log")

# ----------------------------------------------------------------- Worker
@dataclass
class WorkerSpec:
    key: str                      # "asr" / "tts"
    label: str
    proc_pattern: str             # pgrep -f 用（必须是能唯一识别的子串）
    port: int
    host: str
    health_url: str
    launch_cmd: str               # 真实启动命令（来自配置，不散落在代码里）
    log_path: str
    start_timeout_s: float
    ws_url: str = ""              # ASR: 真就绪用 WS
    deep_probe: str = "http"      # "ws" | "health_ready" | ("tts_speech" 已禁用)
    health_must_contain: str = ""
    # Stage 3.3: health_ready 模式的零生成附加校验（"等价无生成健康检查"）
    models_url: str = ""            # 例: http://127.0.0.1:8021/v1/models
    expected_model: str = ""        # 期望出现在 data[].id 中的模型 id（空=只要求非空清单）
    expected_user: str = ""
    launch_cwd: str = ""            # 启动命令的工作目录（空=继承）
    stop_timeout_s: float = 0.0     # 该 worker 的停止超时（0=用全局）
    sigterm_grace_s: float = 0.0    # SIGTERM 等待时间（0=用 stop_timeout_s）
    sigkill_once: bool = False      # 是否允许**单次** SIGKILL 兜底
    settle_before_start: bool = False  # Stage6.2: 启动前是否需要 GPU 显存沉降


# ----------------------------------------------------------------- Supervisor
class GpuWorkerSupervisor:
    """统一管理 ASR / TTS 两个 GPU worker 的控制面（Stage 4A 不真卸）。"""

    def __init__(self, specs: List[WorkerSpec], *, control_enabled: bool,
                 readiness_interval: float, readiness_timeout: float,
                 deep_probe_interval: float = 120.0,
                 control_allow: Optional[List[str]] = None,
                 stop_timeout_s: float = 60.0,
                 auto_recover: bool = False,
                 recover_grace_s: Optional[float] = None,
                 park: Optional[str] = None) -> None:
        self.specs = {s.key: s for s in specs}
        self.control_enabled = control_enabled
        # D: 分 worker 白名单。空集合 = 任何 worker 都不允许真正 stop/start。
        #    例: ["tts"] -> Stage 4B 只放行 TTS, ASR 仍受保护 (4C 才放行)
        self.control_allow = set(control_allow or [])
        self.stop_timeout_s = stop_timeout_s
        self.auto_recover = auto_recover
        # 人为停止标记(时间戳)。宽限期内 auto_recover 不得自动拉起,
        # 否则'停止'会被自动恢复撤销 -> 自我拆台(Stage4B 实测到的缺陷)
        self._intentional_stop: Dict[str, float] = {k: 0.0 for k in self.specs}
        self.recover_grace_s = (float(recover_grace_s) if recover_grace_s is not None
                                else float(_env("AUTO_RECOVER_GRACE", "600")))
        # R4: 停放开关（维护模式）。none | all | asr | tts | 逗号分隔。
        #     构造参数仅为兼容既有测试/启动初值；运行期以 refresh_policy() 为准。
        self.park: str = self._normalize_park(park) if park is not None else "none"
        # R3: 策略来源/上次解析快照（用于「仅当配置文件真正变化时才覆盖」，
        #     从而让 R5 的内存态 API 切换不会被每个 tick 的刷新撤销）
        self._policy_source: Dict[str, str] = {}
        self._last_config: Optional[Dict[str, Any]] = None
        # P0: 启动可观测性
        self.launch_pid: Dict[str, Optional[int]] = {k: None for k in self.specs}
        self.launch_log = self._pick_writable_log(
            os.environ.get("CPU_LAUNCH_LOG", "/mnt/1T/gpu-worker-launch.log"))
        self.launch_count: Dict[str, int] = {k: 0 for k in self.specs}
        # Stage5 任务2: 停止是"软"语义 —— 超时不等于失败
        self._stop_started: Dict[str, float] = {k: 0.0 for k in self.specs}
        self.soft_stopping: Dict[str, bool] = {k: False for k in self.specs}
        self.escalate_sigkill = _envb("STOP_ESCALATE_SIGKILL", False)
        self.sigkill_wait_s = float(_env("STOP_SIGKILL_WAIT_S", "20"))
        # Stage6.2: 启动前显存沉降互锁（可配，不写死 sleep）
        self.settle_max_wait_s = float(_env("TTS_SETTLE_MAX_WAIT_S", "5"))
        self.settle_interval_s = float(_env("TTS_SETTLE_SAMPLE_INTERVAL_S", "0.6"))
        self.settle_stable_samples = int(_env("TTS_SETTLE_STABLE_SAMPLES", "2"))
        self.settle_delta_mib = float(_env("TTS_SETTLE_DELTA_MIB", "64"))
        self.settle_gpu_name = _env("TTS_SETTLE_GPU_NAME", "tts-server")
        self.settle_count: Dict[str, int] = {k: 0 for k in self.specs}
        self.settle_timeout_count: Dict[str, int] = {k: 0 for k in self.specs}
        self.last_settle: Dict[str, Any] = {k: None for k in self.specs}
        self.sigkill_used: Dict[str, int] = {k: 0 for k in self.specs}
        self.dstate_holds: Dict[str, int] = {k: 0 for k in self.specs}
        self.readiness_interval = max(2.0, readiness_interval)
        self.readiness_timeout = max(1.0, readiness_timeout)
        self.deep_probe_interval = max(30.0, deep_probe_interval)
        self.states: Dict[str, str] = {k: STOPPED for k in self.specs}
        # worker 级错误/计时
        self.last_error: Dict[str, Optional[str]] = {k: None for k in self.specs}
        self.last_start_ms: Dict[str, Optional[float]] = {k: None for k in self.specs}
        self.last_start_timeline: Dict[str, Dict[str, Any]] = {k: {} for k in self.specs}
        self.last_ready_at: Dict[str, Optional[float]] = {k: None for k in self.specs}
        self.last_probe: Dict[str, Dict[str, Any]] = {k: {} for k in self.specs}
        self.adopted = False
        self._monitor_task: Optional[asyncio.Task] = None
        self._last_deep: Dict[str, float] = {k: 0.0 for k in self.specs}
        self._lock = asyncio.Lock()
        self._cb: List[Callable[[str, str, str], None]] = []

    # ---------------- 基础工具（全部容错）
    @staticmethod
    def _pids(pattern: str) -> List[int]:
        """按 pattern 找 PID（排除自己/pgrep/grep，避免自匹配）。"""
        try:
            out = subprocess.run(["pgrep", "-f", pattern], capture_output=True,
                                 text=True, timeout=5).stdout
        except Exception:
            return []
        me = os.getpid()
        skip = ("pgrep", "grep", "gpu_worker_supervisor")
        pids = []
        for tok in out.split():
            try:
                p = int(tok)
            except ValueError:
                continue
            if p == me:
                continue
            try:
                cmd = open(f"/proc/{p}/cmdline", "rb").read().replace(b"\0", b" ").decode(
                    "utf-8", "ignore")
            except Exception:
                continue
            if any(s in cmd for s in skip):
                continue
            pids.append(p)
        return pids

    @staticmethod
    def _port_up(host: str, port: int, timeout: float = 1.5) -> bool:
        import socket
        h = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        try:
            with socket.create_connection((h, port), timeout=timeout):
                return True
        except Exception:
            return False

    @staticmethod
    def _http_ok(url: str, timeout: float, must_contain: str = "") -> Dict[str, Any]:
        import urllib.request
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                body = r.read(4096).decode("utf-8", "ignore")
                code = r.status
            ok = (code == 200) and (must_contain in body if must_contain else True)
            return {"ok": ok, "code": code, "body": body[:200],
                    "ms": round((time.monotonic() - t0) * 1000, 1)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "code": None, "body": str(e)[:200],
                    "ms": round((time.monotonic() - t0) * 1000, 1)}

    @staticmethod
    def _models_ready(url: str, timeout: float, expect_id: str = "") -> Dict[str, Any]:
        """Stage 3.3: GET /v1/models —— 只读、**零生成**。

        证明 HTTP API 栈（与 /v1/audio/speech 同一 uvicorn app）确已起来、
        且模型已完成加载并注册（tts-server 是先加载模型、后监听端口）。
        绝不触发任何音频生成。
        """
        import urllib.request
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                body = r.read(65536).decode("utf-8", "ignore")
                code = r.status
            d = json.loads(body)
            ids = [m.get("id") for m in (d.get("data") or [])
                   if isinstance(m, dict) and m.get("id")]
            ok = (code == 200) and bool(ids) and (expect_id in ids if expect_id else True)
            return {"ok": ok, "code": code, "models": ids[:5],
                    "ms": round((time.monotonic() - t0) * 1000, 1)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200],
                    "ms": round((time.monotonic() - t0) * 1000, 1)}

    async def _probe_deep(self, spec: WorkerSpec, timeout: float) -> Dict[str, Any]:
        """真就绪探测（T5 级）：确认"真的能提供服务"，但 **TTS 不得生成音频**。"""
        t0 = time.monotonic()
        try:
            if spec.deep_probe == "ws":
                # ASR: 建立 WS 并等待 session.created
                import websockets
                async with websockets.connect(spec.ws_url, open_timeout=timeout,
                                              close_timeout=2, max_size=None) as ws:
                    raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                    d = json.loads(raw)
                    ok = d.get("type") == "session.created"
                    return {"ok": ok, "type": d.get("type"),
                            "ms": round((time.monotonic() - t0) * 1000, 1)}
            if spec.deep_probe == "health_ready":
                # TTS: 纯只读健康检查（零生成）
                #  T4: GET /health 必须 200 且含约定串（默认 "ok"）
                h = await asyncio.to_thread(self._http_ok, spec.health_url,
                                            timeout, spec.health_must_contain)
                if not h.get("ok"):
                    return {"ok": False, "mode": "health_ready", "stage": "http",
                            "generated_audio": False, "http": h,
                            "ms": round((time.monotonic() - t0) * 1000, 1)}
                #  T5: GET /v1/models 证明 API 栈 + 模型注册就绪（可选但推荐）
                m: Dict[str, Any] = {}
                if spec.models_url:
                    m = await asyncio.to_thread(self._models_ready, spec.models_url,
                                                timeout, spec.expected_model)
                    if not m.get("ok"):
                        return {"ok": False, "mode": "health_ready", "stage": "models",
                                "generated_audio": False, "http": h, "models": m,
                                "ms": round((time.monotonic() - t0) * 1000, 1)}
                return {"ok": True, "mode": "health_ready", "stage": "health_ready",
                        "generated_audio": False, "http": h, "models": m,
                        "ms": round((time.monotonic() - t0) * 1000, 1)}
            if spec.deep_probe == "tts_speech":
                # Stage 3.3: 真实合成探针已**硬禁用**（曾导致 CUDA OOM -> ggml abort）。
                #  绝不在此生成音频；等价降级为 health_ready，并记录一条告警。
                logger.warning("GPU_SUPERVISOR: deep_probe='tts_speech' 已禁用"
                               "（真实合成探针），自动降级为 health_ready")
                return await self._probe_deep(
                    replace(spec, deep_probe="health_ready"), timeout)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200],
                    "ms": round((time.monotonic() - t0) * 1000, 1)}
        return {"ok": False, "error": "unknown deep_probe", "ms": 0}

    # ---------------- 状态
    def get_status(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"control_enabled": self.control_enabled,
                               "control_allow": sorted(self.control_allow),
                               "auto_recover": self.auto_recover,
                               "recover_grace_s": self.recover_grace_s,
                               "park": self.park,
                               "launch_pid": dict(self.launch_pid),
                               "launch_log": self.launch_log,
                               "launch_count": dict(self.launch_count),
                               "soft_stopping": dict(self.soft_stopping),
                               "waking": {k: (v == WAKING)
                                          for k, v in self.states.items()},
                               "escalate_sigkill": self.escalate_sigkill,
                               "sigkill_used": dict(self.sigkill_used),
                               "dstate_holds": dict(self.dstate_holds),
                               "settle_count": dict(self.settle_count),
                               "settle_timeout_count": dict(self.settle_timeout_count),
                               "last_settle": self.last_settle,
                               "stop_started_at": {k: (v or None)
                                                   for k, v in self._stop_started.items()},
                               "intentional_stop_at": {k: v or None
                                                       for k, v in self._intentional_stop.items()},
                               "adopted": self.adopted,
                               "readiness_interval_s": self.readiness_interval}
        for k in self.specs:
            out[f"{k}_state"] = self.states.get(k, STOPPED)
            out[f"{k}_ready"] = self.states.get(k) == READY
            out[f"{k}_last_start_ms"] = self.last_start_ms.get(k)
            out[f"{k}_last_error"] = self.last_error.get(k)
            out[f"{k}_last_probe"] = self.last_probe.get(k)
            out[f"{k}_timeline"] = self.last_start_timeline.get(k)
        return out

    def _set_state(self, key: str, new: str, reason: str = "") -> None:
        if new not in _ALL_STATES:
            return
        # Stage6 4D: WAKING 是"唤醒进行中"的独占状态 —— 只有 start() 的收敛路径
        # 能把它变成 READY/FAILED；周期 probe / monitor / auto_recover 不得改写。
        try:
            # Stage6.1: STOPPING 同样是"进行中"的独占状态 —— 周期 probe 不得把它
            # 改写成 STARTING/RUNNING（实测这会造成 stop 与 start 竞态 -> 重复实例）。
            # 只有 stop()/start() 的收敛路径能改它。
            if self.states.get(key) == STOPPING and new not in (
                    STOPPED, STOPPING, FAILED, WAKING):
                logger.debug(f"GPU_SUPERVISOR: {key} state kept STOPPING "
                             f"(ignored {new} from {reason})")
                return
            if self.states.get(key) == WAKING and new not in (READY, FAILED, WAKING):
                logger.debug(f"GPU_SUPERVISOR: {key} state kept WAKING "
                             f"(ignored {new} from {reason})")
                return
        except Exception:  # noqa: BLE001
            pass
        old = self.states.get(key, STOPPED)
        if old == new:
            return
        self.states[key] = new
        if new == READY:
            self.last_ready_at[key] = time.time()
        logger.info(f"GPU_SUPERVISOR: {key} {old} -> {new}" + (f" reason={reason}" if reason else ""))
        for cb in list(self._cb):
            try:
                cb(key, old, new)
            except Exception:
                pass

    # ---------------- 探测（只读，永远安全）
    async def probe(self, key: str, deep: bool = False) -> Dict[str, Any]:
        spec = self.specs.get(key)
        if spec is None:
            return {"ok": False, "error": "unknown worker"}
        res: Dict[str, Any] = {"probed_at": time.time()}
        try:
            pids = self._pids(spec.proc_pattern)
            res["pids"] = pids
            # Stage 3.3: 三级显式分离（Level 1 进程 / Level 2 端口 / Level 3 健康）
            res["process_alive"] = res["proc"] = bool(pids)
            if not pids:
                res.update(ok=False, stage="no_process")
                self.last_probe[key] = res
                self._set_state(key, STOPPED, "no process")
                return res
            # T2 级
            res["port"] = self._port_up(spec.host, spec.port, self.readiness_timeout)
            res["port_ready"] = res["port"]
            if not res["port"]:
                res.update(ok=False, stage="no_port")
                self.last_probe[key] = res
                self._set_state(key, STARTING, "process up, port not listening")
                return res
            # T3/T4 级
            h = await asyncio.to_thread(self._http_ok, spec.health_url,
                                        self.readiness_timeout, spec.health_must_contain)
            res["http"] = res["health_ready"] = h
            if not h.get("ok"):
                res.update(ok=False, stage="http_not_ok")
                self.last_probe[key] = res
                self.last_error[key] = f"health {h.get('code')} {h.get('body','')[:80]}"
                self._set_state(key, RUNNING, "port up, health not ok")
                return res
            # T5 级（按需 / 限频）
            if deep:
                d = await self._probe_deep(spec, self.readiness_timeout)
                res["deep"] = d
                self._last_deep[key] = time.monotonic()
                if not d.get("ok"):
                    res.update(ok=False, stage="deep_not_ok")
                    self.last_probe[key] = res
                    self.last_error[key] = f"deep probe failed: {d}"
                    self._set_state(key, RUNNING, "health ok, deep probe failed")
                    return res
            res.update(ok=True, stage="ready")
            self.last_error[key] = None
            self.last_probe[key] = res
            self._set_state(key, READY, "probe ok")
            return res
        except Exception as e:  # noqa: BLE001
            res.update(ok=False, error=f"{type(e).__name__}: {e}")
            self.last_probe[key] = res
            self.last_error[key] = res["error"]
            self._set_state(key, FAILED, "probe exception")
            return res

    async def probe_all(self, deep: bool = False) -> Dict[str, Any]:
        out = {}
        for k in self.specs:
            try:
                out[k] = await self.probe(k, deep=deep)
            except Exception as e:  # noqa: BLE001
                out[k] = {"ok": False, "error": str(e)}
        return out

    async def adopt(self) -> Dict[str, Any]:
        """接管已在运行的外部 worker（Stage 4A 的主路径：不启动任何东西）。

        A2: 幂等 —— 进程级启动与 run_bot 兜底会各调一次，重复调用只重新探测。
        """
        logger.info("GPU_SUPERVISOR: adopting existing workers (read-only probe)")
        r = await self.probe_all(deep=True)
        self.adopted = True
        tl = StartTimeline(note="adopt(worker 已在运行) — 非冷启动")
        tl.mark(0)
        for k, v in r.items():
            c = StartTimeline(note="adopt-existing")
            c.mark(0)
            if v.get("proc"):
                c.mark(1)
            if v.get("port"):
                c.mark(2)
            if (v.get("http") or {}).get("ok"):
                c.mark(3)
                c.mark(4)
            if (v.get("deep") or {}).get("ok"):
                c.mark(5)
            self.last_start_timeline[k] = c.as_dict()
        logger.info("GPU_SUPERVISOR: " + json.dumps(self.get_status(), ensure_ascii=False)[:600])
        return r

    def _control_allowed(self, key: str) -> bool:
        """D: 只有 control_enabled 且 key 在白名单内才允许真正启停。"""
        return bool(self.control_enabled and key in self.control_allow)

    # ---------------- R3/R4: 策略热刷新 + park（停放）
    @staticmethod
    def _normalize_park(value: Any) -> str:
        """归一化 park：none | all | asr | tts | a,b（保序去重、小写）。"""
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

    def _parked_set(self) -> set:
        """当前被 park 的 worker 名集合（park=all 表示全部）。"""
        p = self._normalize_park(self.park)
        if p == "none":
            return set()
        if p == "all":
            return set(self.specs)
        return {t for t in p.split(",") if t in self.specs}

    def is_parked(self, key: str) -> bool:
        """R4: 该 worker 是否处于停放状态（未知 worker 返回 False）。"""
        try:
            if key not in self.specs:
                return False
            if self._normalize_park(self.park) == "all":
                return True
            return key in self._parked_set()
        except Exception:  # noqa: BLE001
            return False

    def refresh_policy(self, *, initial: bool = False) -> bool:
        """R3: 从统一配置层重解析策略并写回实例字段。

        语义（同时满足「文件热生效」与「R5 内存态 API 切换不被刷新撤销」）:
          · 仅当配置解析值**相对上一次解析发生变化**时才覆盖字段；
          · 配置未变的字段保留当前运行值（可能是 API 热切换写入的）。
        异常绝不上抛：失败保留旧值 + WARNING。返回值=是否有字段被刷新。
        """
        try:
            from core.config import loader
        except Exception as e:  # noqa: BLE001
            logger.warning(f"GPU_SUPERVISOR: policy refresh 无配置层"
                           f"（保留旧值）: {type(e).__name__}: {e}")
            return False
        try:
            resolved: Dict[str, Any] = {}
            sources: Dict[str, str] = {}
            v, s = loader.resolve(_POLICY_CFG["control_enabled"], self.control_enabled)
            resolved["control_enabled"] = bool(v)
            sources["control_enabled"] = s
            v, s = loader.resolve(_POLICY_CFG["control_allow"], sorted(self.control_allow))
            resolved["control_allow"] = loader._parse_list(v)  # type: ignore[attr-defined]
            sources["control_allow"] = s
            v, s = loader.resolve(_POLICY_CFG["auto_recover"], self.auto_recover)
            resolved["auto_recover"] = bool(v)
            sources["auto_recover"] = s
            v, s = loader.resolve(_POLICY_CFG["recover_grace_s"], self.recover_grace_s)
            try:
                resolved["recover_grace_s"] = float(v)
            except (TypeError, ValueError):
                resolved["recover_grace_s"] = self.recover_grace_s
            sources["recover_grace_s"] = s
            v, s = loader.resolve(_POLICY_CFG["park"], self.park)
            resolved["park"] = self._normalize_park(v)
            sources["park"] = s
        except Exception as e:  # noqa: BLE001 — 刷新动作绝不能让循环抛异常
            logger.warning(f"GPU_SUPERVISOR: policy refresh failed"
                           f"（保留旧值）: {type(e).__name__}: {e}")
            return False

        first = self._last_config is None
        last = self._last_config or {}
        changed: List[str] = [k for k in POLICY_KEYS
                              if first or last.get(k) != resolved[k]]
        for k in changed:
            if k == "control_allow":
                self.control_allow = set(resolved[k])
            else:
                setattr(self, k, resolved[k])
            self._policy_source[k] = sources[k]
        self._last_config = resolved
        if changed:
            logger.info(
                "GPU_SUPERVISOR: policy refreshed"
                + ("(initial)" if initial else "")
                + f" -> control_enabled={self.control_enabled}"
                f"({self._policy_source.get('control_enabled')})"
                f" control_allow={sorted(self.control_allow)}"
                f"({self._policy_source.get('control_allow')})"
                f" auto_recover={self.auto_recover}"
                f"({self._policy_source.get('auto_recover')})"
                f" recover_grace_s={self.recover_grace_s:g}"
                f"({self._policy_source.get('recover_grace_s')})"
                f" park={self.park}({self._policy_source.get('park')})")
        return bool(changed)

    def normalize_policy(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        """R5: 校验并归一化策略更新；非法则 raise ValueError（**不改变任何状态**）。"""
        if not isinstance(updates, dict) or not updates:
            raise ValueError("policy update must be a non-empty object")
        out: Dict[str, Any] = {}
        for k, v in updates.items():
            if k not in POLICY_KEYS:
                raise ValueError(f"unknown policy key: {k}")
            if k in ("control_enabled", "auto_recover"):
                out[k] = _as_bool(v)
            elif k == "control_allow":
                names = _as_name_list(v)
                if not names:
                    raise ValueError("control_allow must not be empty")
                unknown = [n for n in names if n not in self.specs]
                if unknown:
                    raise ValueError(f"unknown control_allow worker: {unknown}")
                out[k] = names
            elif k == "recover_grace_s":
                try:
                    f = float(v)
                except (TypeError, ValueError):
                    raise ValueError(f"recover_grace_s must be a number: {v!r}")
                if f < 0:
                    raise ValueError("recover_grace_s must be >= 0")
                out[k] = f
            elif k == "park":
                p = self._normalize_park(v)
                unknown = [t for t in p.split(",")
                           if t not in ("none", "all") and t not in self.specs]
                if unknown:
                    raise ValueError(f"unknown park target: {unknown}")
                out[k] = p
        return out

    def apply_policy(self, updates: Dict[str, Any], *, source: str = "api") -> Dict[str, Any]:
        """R5: 内存态热生效（不写文件、不重启）。非法输入抛 ValueError 且不改状态。"""
        norm = self.normalize_policy(updates)  # 校验先行；失败不产生任何副作用
        for k, v in norm.items():
            if k == "control_allow":
                self.control_allow = set(v)
            else:
                setattr(self, k, v)
            self._policy_source[k] = source
        # 注意：**不**更新 self._last_config（那是「上一次配置解析值」的基线）。
        # 这样配置文件未变时，refresh_policy 不会撤销本次内存态切换；
        # 只有配置文件里对应键真正变化时才会以新配置值为准。
        logger.info(f"GPU_SUPERVISOR: policy applied via {source}: "
                    f"{norm} -> park={self.park}")
        return self.policy_snapshot()

    def policy_snapshot(self) -> Dict[str, Any]:
        """R5: 策略 + 来源（GET /policy 用）。"""
        return {
            "policy": {
                "control_enabled": bool(self.control_enabled),
                "control_allow": sorted(self.control_allow),
                "auto_recover": bool(self.auto_recover),
                "recover_grace_s": float(self.recover_grace_s),
                "park": self.park,
            },
            "source": dict(self._policy_source),
        }

    # ---------------- 控制（Stage 4A 默认禁用；幂等语义仍真实生效）
    async def start(self, key: str) -> Dict[str, Any]:
        spec = self.specs.get(key)
        if spec is None:
            return {"ok": False, "error": "unknown worker"}
        async with self._lock:
            st = self.states.get(key, STOPPED)
            # R4: park（维护模式）拦截**所有** start 入口（状态机唤醒 / facade / 控制 API）
            if self.is_parked(key):
                msg = f"start refused: parked (park={self.park})"
                logger.warning(f"GPU_SUPERVISOR: {key} {msg}")
                return {"ok": False, "error": "parked", "guard": "parked", "state": st}
            # 幂等：已在运行/就绪/启动中 -> no-op
            if st in (STARTING, WAKING, RUNNING, READY):
                msg = f"already {st}, start() no-op (idempotent)"
                logger.info(f"GPU_SUPERVISOR: {key} {msg}")
                return {"ok": True, "noop": True, "state": st, "detail": msg}
            if not self._control_allowed(key):
                msg = (f"control not allowed (enabled={self.control_enabled}, "
                       f"allow={sorted(self.control_allow)})")
                logger.warning(f"GPU_SUPERVISOR: {key} start refused: {msg}")
                return {"ok": False, "noop": True, "state": st, "detail": msg}

            # ============ Stage6.2 生命周期互锁（必须在 spawn 之前）============
            # (a) STOPPING 时禁止 start：先等 stop 收敛，超时则拒绝（可重试）
            if st == STOPPING:
                conv = await self._wait_stop_converge(key, spec)
                if not conv.get("converged"):
                    msg = (f"start refused: stop still in progress after "
                           f"{conv.get('waited')}s (state=STOPPING)")
                    logger.warning(f"GPU_SUPERVISOR: {key} {msg}")
                    self.last_error[key] = msg
                    return {"ok": False, "retryable": True, "state": STOPPING,
                            "error": "stop-in-progress", "detail": msg}
                st = self.states.get(key, STOPPED)

            # (b) TTS：启动前显存沉降互锁（旧实例彻底干净 + GPU free 连续稳定）
            if spec.settle_before_start:
                sres = await self._wait_settled(key, spec)
                self.last_settle[key] = sres
                self.settle_count[key] += 1
                if not sres.get("settled"):
                    # 超时 -> **绝不启动第二个 TTS**；保持可重试；会话走纯文本降级
                    self.settle_timeout_count[key] += 1
                    msg = (f"gpu settle timeout after {sres.get('waited_s')}s "
                           f"(last={sres.get('detail')}) -> NOT starting")
                    logger.error(f"GPU_SUPERVISOR: {key} {msg}")
                    self.last_error[key] = msg
                    self._set_state(key, STOPPED, "settle timeout, not started")
                    return {"ok": False, "retryable": True, "state": self.states.get(key),
                            "error": "gpu-settle-timeout", "settle": sres, "detail": msg}
                logger.info(f"GPU_SUPERVISOR: {key} settle OK in "
                            f"{sres.get('waited_s')}s ({sres.get('samples')} samples) "
                            f"free={(sres.get('detail') or {}).get('free_mib')}MiB")

            # 显式 start -> 清除"人为停止"标记(用户改主意了)
            self._intentional_stop[key] = 0.0
            # 真启动（Stage 4B/4C 才会走到这里）
            tl = StartTimeline()
            tl.mark(0)
            # Stage6 4D: start 立即进入 WAKING, readiness 成功后才 READY
            self._set_state(key, WAKING, "wake requested")
            self.launch_count[key] += 1
            try:
                # 每次启动前重检可写性：避免一次瞬时失败导致永久退化为 /dev/null
                self.launch_log = self._pick_writable_log(
                    os.environ.get("CPU_LAUNCH_LOG", "/mnt/1T/gpu-worker-launch.log"))
                lf = open(self.launch_log, "ab", buffering=0)
                lf.write(
                    (f"\n===== [{time.strftime('%F %T')}] launch #{self.launch_count[key]} "
                     f"worker={key} cwd={spec.launch_cwd or '.'} =====\n"
                     f"cmd: {spec.launch_cmd}\n").encode()
                )
                proc = subprocess.Popen(
                    ["bash", "-lc", spec.launch_cmd],
                    cwd=spec.launch_cwd or None,
                    stdout=lf, stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                self.launch_pid[key] = proc.pid
                lf.write(f"launcher pid={proc.pid}\n".encode())
                logger.info(f"GPU_SUPERVISOR: {key} launched pid={proc.pid} "
                            f"cwd={spec.launch_cwd or '.'} log={self.launch_log}")
            except Exception as e:  # noqa: BLE001
                self.last_error[key] = str(e)
                self._set_state(key, FAILED, "spawn failed")
                logger.error(f"GPU_SUPERVISOR: {key} spawn failed: {e}")
                return {"ok": False, "state": FAILED, "error": str(e)}

            # P0: 1.5s 后检查 launcher 是否已退出 -> 立刻给出可读错误, 不用等满 180s
            await asyncio.sleep(1.5)
            try:
                rc = proc.poll()
                if rc is not None:
                    tail = self._launch_log_tail()
                    msg = (f"launcher exited immediately rc={rc}; "
                           f"cmd={spec.launch_cmd!r}; log_tail={tail}")
                    self.last_error[key] = msg
                    logger.error(f"GPU_SUPERVISOR: {key} {msg}")
                    self._set_state(key, FAILED, f"launcher exited rc={rc}")
                    return {"ok": False, "state": FAILED, "error": msg,
                            "launch_pid": proc.pid, "launch_log": self.launch_log}
            except Exception:  # noqa: BLE001
                pass
            ok = await self._wait_ready(key, spec.start_timeout_s, tl)
            self.last_start_ms[key] = tl.as_dict().get("total_ms")
            self.last_start_timeline[key] = tl.as_dict()
            # B: 逐阶段打印(T0-T5 + 增量) —— 未来冷启动统计直接可读
            d = tl.as_dict()
            logger.info(
                f"GPU_SUPERVISOR: {key} cold-start timeline "
                f"T1={d['T1_spawned_ms']}ms T2={d['T2_port_ms']}ms "
                f"T3={d['T3_api_ms']}ms T4={d['T4_ready_ms']}ms "
                f"T5={d['T5_first_request_ms']}ms "
                f"| deltas T1-T2={d['T1_T2_ms']} T2-T3={d['T2_T3_ms']} "
                f"T3-T4={d['T3_T4_ms']} T4-T5={d['T4_T5_ms']} "
                f"total={d['total_ms']}ms ok={ok}"
            )
            return {"ok": ok, "state": self.states.get(key), "timeline": d}

    @staticmethod
    def _pick_writable_log(path: str) -> str:
        """P0: 保证 launch 日志路径对当前用户可写。

        背景: 该文件曾被 root 创建, 而 controller 以 neilxu 运行 ->
              open(path,'ab') 抛 Errno 13, 导致 spawn 直接失败(且当时无任何日志)。
        现在: 不可写就自动回退到 /tmp, 并把回退事实打出来。
        """
        for p in (path, "/mnt/1T/gpu-worker-launch.log"):
            try:
                d = os.path.dirname(p) or "/tmp"
                if not os.path.isdir(d):
                    continue
                with open(p, "ab"):
                    pass
                if p != path:
                    logger.warning(f"GPU_SUPERVISOR: launch log {path} not writable "
                                   f"-> fallback {p}")
                return p
            except Exception:  # noqa: BLE001
                continue
        logger.error("GPU_SUPERVISOR: no writable launch log path; "
                     "launch output will be lost")
        return os.devnull

    @staticmethod
    def _proc_state(pid: int) -> str:
        """读 /proc/<pid>/stat 的状态字符（D=不可中断睡眠）。失败返回 "?"。"""
        try:
            with open(f"/proc/{pid}/stat", "r") as f:
                data = f.read()
            return data.rsplit(")", 1)[1].split()[0]
        except Exception:  # noqa: BLE001
            return "?"

    def _dstate_pids(self, pids: list) -> list:
        out = []
        for p in pids:
            st = self._proc_state(p)
            if st == "D":
                out.append({"pid": p, "state": st,
                            "wchan": self._wchan(p)})
        return out

    @staticmethod
    def _wchan(pid: int) -> str:
        try:
            with open(f"/proc/{pid}/wchan", "r") as f:
                return f.read().strip()[:40]
        except Exception:  # noqa: BLE001
            return "?"

    def _live_pids(self, pattern: str) -> list:
        """匹配 pattern 的**真正存活** PID —— 排除僵尸(Z, 已终止仅待回收)。"""
        out = []
        for p in self._pids(pattern):
            try:
                with open(f"/proc/{p}/stat") as f:
                    stt = f.read().rsplit(")", 1)[1].split()[0]
            except Exception:  # noqa: BLE001
                continue
            if stt == "Z":
                continue
            out.append(p)
        return out

    @staticmethod
    def _gpu_free_mib() -> int:
        try:
            o = subprocess.run(
                ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5).stdout.strip().splitlines()[0]
            return int(float(o))
        except Exception:  # noqa: BLE001
            return -1

    @staticmethod
    def _gpu_procs_matching(needle: str) -> list:
        """GPU 上 process_name 含 needle 的计算进程 PID 列表。"""
        try:
            o = subprocess.run(
                ["nvidia-smi", "--query-compute-apps=pid,process_name",
                 "--format=csv,noheader"], capture_output=True, text=True,
                timeout=5).stdout
        except Exception:  # noqa: BLE001
            return []
        out = []
        for ln in o.splitlines():
            if needle.lower() in ln.lower():
                try:
                    out.append(int(ln.split(",")[0].strip()))
                except Exception:  # noqa: BLE001
                    pass
        return out

    @staticmethod
    def _port_open(port: int) -> bool:
        """真连一下端口（比 ss 解析更可靠）。"""
        import socket
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.5):
                return True
        except Exception:  # noqa: BLE001
            return False

    def _launch_log_tail(self, n: int = 12) -> str:
        """读启动日志末尾若干行（排障用，绝不影响主流程）。"""
        try:
            with open(self.launch_log, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()[-n:]
            return " | ".join(x.strip()[:120] for x in lines if x.strip())[-500:]
        except Exception as e:  # noqa: BLE001
            return f"<no log: {e}>"

    async def _wait_stop_converge(self, key: str, spec) -> Dict[str, Any]:
        """STOPPING 时禁止 start：先等 stop 收敛（有界），超时则拒绝（可重试）。"""
        t0 = time.monotonic()
        max_wait = self.settle_max_wait_s
        while time.monotonic() - t0 < max_wait:
            if self.states.get(key) != STOPPING:
                return {"converged": True, "waited": round(time.monotonic() - t0, 2)}
            await asyncio.sleep(0.4)
        if self.states.get(key) != STOPPING:
            return {"converged": True, "waited": round(time.monotonic() - t0, 2)}
        return {"converged": False, "waited": round(time.monotonic() - t0, 2),
                "state": self.states.get(key)}

    async def _wait_settled(self, key: str, spec) -> Dict[str, Any]:
        """Stage6.2 互锁：确认旧实例彻底干净 + GPU 显存沉降，才允许 spawn。

        判据（每次采样）：
          1. 无**存活**进程（僵尸视为已终止）
          2. 端口已关闭
          3. GPU 上无该服务的计算进程
          4. GPU free 与上一次采样变化 <= settle_delta_mib
        需**连续** settle_stable_samples 次全部满足才算沉降完成。
        有界：超过 settle_max_wait_s 即返回 settled=False（**不启动**）。
        """
        t0 = time.monotonic()
        prev_free = None
        stable = 0
        samples = []
        while time.monotonic() - t0 < self.settle_max_wait_s:
            pids = self._live_pids(spec.proc_pattern)
            port = self._port_open(spec.port)
            gpu_pids = self._gpu_procs_matching(self.settle_gpu_name)
            free = self._gpu_free_mib()
            rec = {"t": round(time.monotonic() - t0, 2), "live_pids": len(pids),
                   "port_open": port, "gpu_procs": len(gpu_pids), "free_mib": free}
            samples.append(rec)
            clean = (not pids) and (not port) and (not gpu_pids)
            if clean and prev_free is not None and free >= 0 and prev_free >= 0 \
                    and abs(free - prev_free) <= self.settle_delta_mib:
                stable += 1
                if stable >= self.settle_stable_samples:
                    return {"settled": True, "waited_s": round(time.monotonic() - t0, 2),
                            "samples": len(samples), "detail": rec}
            else:
                stable = 0
            prev_free = free
            await asyncio.sleep(self.settle_interval_s)
        return {"settled": False, "waited_s": round(time.monotonic() - t0, 2),
                "samples": len(samples), "detail": samples[-1] if samples else None,
                "history": samples[-4:]}

    def _settle_stopping(self, key: str, r: Dict[str, Any]) -> None:
        """Stage5 任务2: STOPPING(软) 的 worker 一旦进程消失 -> 自动转 STOPPED。"""
        try:
            if self.soft_stopping.get(key) and self.states.get(key) == STOPPING:
                if not r.get("proc"):
                    logger.info(f"GPU_SUPERVISOR: {key} STOPPING -> STOPPED "
                                f"(process exited after soft stop)")
                    self.soft_stopping[key] = False
                    self._intentional_stop[key] = time.time()
                    self._set_state(key, STOPPED, "process exited after soft stop")
        except Exception:  # noqa: BLE001
            pass

    async def _wait_ready(self, key: str, timeout: float, tl: StartTimeline) -> bool:
        spec = self.specs[key]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            r = await self.probe(key, deep=False)
            if r.get("proc") and tl.t1 is None:
                tl.mark(1)
            if r.get("port") and tl.t2 is None:
                tl.mark(2)
            if r.get("stage") == "ready":
                if tl.t3 is None:
                    tl.mark(3)
                    tl.mark(4)
                d = await self._probe_deep(spec, self.readiness_timeout)
                if d.get("ok"):
                    tl.mark(5)
                    return True
            if self.states.get(key) == FAILED:
                return False
            await asyncio.sleep(1.0)
        self.last_error[key] = (f"start timeout after {timeout}s; "
                                f"launch_pid={self.launch_pid.get(key)}; "
                                f"log_tail={self._launch_log_tail()}")
        self._set_state(key, FAILED, "start timeout")
        return False

    async def stop(self, key: str, *, bypass_peer_guard: bool = False,
                   bypass_control: bool = False) -> Dict[str, Any]:
        spec = self.specs.get(key)
        if spec is None:
            return {"ok": False, "error": "unknown worker"}
        async with self._lock:
            st = self.states.get(key, STOPPED)
            # 幂等：已停止/失败 -> no-op
            if st in (STOPPED, FAILED):
                msg = f"already {st}, stop() no-op (idempotent)"
                logger.info(f"GPU_SUPERVISOR: {key} {msg}")
                return {"ok": True, "noop": True, "state": st, "detail": msg}
            if not bypass_control and not self._control_allowed(key):
                msg = (f"control not allowed (enabled={self.control_enabled}, "
                       f"allow={sorted(self.control_allow)})")
                logger.warning(f"GPU_SUPERVISOR: {key} stop refused: {msg}")
                return {"ok": False, "noop": True, "state": st, "detail": msg}

            # E: 前置护栏 —— 停止前必须确认"对端 worker 是 READY",
            #    绝不允许把两个 GPU worker 同时停掉(会彻底无法服务)
            #    ★ R4: 仅 park 的内部维护路径可 bypass；常规 stop 路径约束不变。
            if not bypass_peer_guard:
                peers = [k for k in self.specs if k != key]
                for pk in peers:
                    await self.probe(pk, deep=False)
                    if self.states.get(pk) != READY:
                        msg = (f"refusing to stop {key}: peer '{pk}' is "
                               f"{self.states.get(pk)}, not READY")
                        logger.error(f"GPU_SUPERVISOR: {msg}")
                        self.last_error[key] = msg
                        return {"ok": False, "state": st, "error": msg,
                                "guard": "peer_not_ready"}

            # ★ 关键: 在杀进程之前就打"人为停止"标记,
            #   否则 auto_recover 会在 1s 内把进程重新拉起, stop 永远失败
            self._intentional_stop[key] = time.time()
            to = spec.stop_timeout_s or self.stop_timeout_s
            self._stop_started[key] = time.time()
            self.soft_stopping[key] = False
            self._set_state(key, STOPPING, "stop requested")
            pids = self._pids(spec.proc_pattern)
            logger.warning(f"GPU_SUPERVISOR: {key} SIGTERM -> {pids} "
                           f"(wait up to {to:.0f}s, escalate_sigkill={self.escalate_sigkill})")
            for p in pids:
                try:
                    os.kill(p, signal.SIGTERM)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"GPU_SUPERVISOR: {key} SIGTERM {p} failed: {e}")
            # ---- 阶段1: SIGTERM 等待正常退出（TTS 12s / ASR 120s）----
            grace = spec.sigterm_grace_s or to
            logger.warning(f"GPU_SUPERVISOR: {key} SIGTERM sent; waiting {grace:.0f}s "
                           f"for graceful exit (single-SIGKILL fallback="
                           f"{'on' if spec.sigkill_once else 'off'})")
            waited = 0.0
            while waited < grace:
                await asyncio.sleep(0.5)
                waited += 0.5
                if not self._pids(spec.proc_pattern):
                    break

            # ---- 阶段2: 单次受控兜底 ----
            left_after_term = self._pids(spec.proc_pattern)
            if left_after_term and spec.sigkill_once:
                ds = self._dstate_pids(left_after_term)
                if ds:
                    # D 状态: 杀不掉, 保持 STOPPING, 只记录（不反复杀）
                    self.dstate_holds[key] += 1
                    logger.warning(f"GPU_SUPERVISOR: {key} SIGTERM 后仍存活且含 D 状态 "
                                   f"进程 {ds} -> 保持 STOPPING, 不发 SIGKILL")
                else:
                    logger.warning(f"GPU_SUPERVISOR: {key} SIGTERM 后 {grace:.0f}s 仍存活 "
                                   f"(state={[self._proc_state(p) for p in left_after_term]}, "
                                   f"wchan={[self._wchan(p) for p in left_after_term]}) "
                                   f"-> **单次** SIGKILL 兜底")
                    self.sigkill_used[key] += 1
                    for p in left_after_term:
                        try:
                            os.kill(p, signal.SIGKILL)
                        except Exception as e:  # noqa: BLE001
                            logger.warning(f"GPU_SUPERVISOR: {key} SIGKILL {p} failed: {e}")
                    kw = 0.0
                    while kw < self.sigkill_wait_s:
                        await asyncio.sleep(0.5)
                        kw += 0.5
                        waited += 0.5
                        if not self._pids(spec.proc_pattern):
                            break
                    logger.warning(f"GPU_SUPERVISOR: {key} SIGKILL 后 {kw:.0f}s: "
                                   f"存活={self._pids(spec.proc_pattern) or '无'}")
            # ---- 阶段3: 校验 PID + 端口（+显存）----
            left = self._pids(spec.proc_pattern)
            port_up = self._port_open(spec.port)
            if left or port_up:
                if not left and port_up:
                    logger.warning(f"GPU_SUPERVISOR: {key} 进程已无但端口 {spec.port} "
                                   f"仍可连 -> 视为未完全释放")
            else:
                logger.warning(f"GPU_SUPERVISOR: {key} 停止确认 OK "
                               f"(pid 已清, 端口 {spec.port} 已释放, waited={waited:.1f}s)")
            if left or port_up:
                # Stage5 任务2: 超时 **不置 FAILED** -> 保持 STOPPING(软), 由 probe 继续观测;
                # 进程随后自行退出时 _settle_stopping 会自动转 STOPPED
                msg = (f"stop not complete after {waited:.0f}s; pid(s) {left} alive; port{spec.port}_open={port_up}; "
                       f"kept STOPPING (soft, no repeated SIGKILL)")
                logger.warning(f"GPU_SUPERVISOR: {key} {msg}")
                self.last_error[key] = msg
                self.soft_stopping[key] = True
                self._set_state(key, STOPPING, "stop timeout (soft)")
                return {"ok": False, "soft": True, "state": STOPPING,
                        "waited_s": round(waited, 1), "pids": left, "detail": msg}
            self._intentional_stop[key] = time.time()
            self.soft_stopping[key] = False
            self._set_state(key, STOPPED, "stopped")
            return {"ok": True, "state": STOPPED, "waited_s": round(waited, 1)}

    async def auto_recover_check(self, key: str) -> None:
        """E: 可选自动恢复 —— worker 意外 STOPPED 且白名单允许时自动拉起。"""
        # R4: park 的 worker 跳过自动恢复（即使 auto_recover=true）
        if self.is_parked(key):
            return
        if not self.auto_recover or not self._control_allowed(key):
            return
        # Stage6 护栏: 人为 stop 后**永久**跳过 auto_recover（直到显式 start 清零）。
        # 原因: IDLE 可能远超 recover_grace_s，用宽限期会把被 IDLE 卸载的 TTS 复活，
        #       破坏 4F-v1 的省显存目标。crash（未经 stop）时 _intentional_stop==0，
        #       仍会被 auto_recover 正常兜底。
        _istop = self._intentional_stop.get(key, 0.0)
        if _istop > 0:
            logger.debug(f"GPU_SUPERVISOR: {key} intentionally stopped "
                         f"({time.time() - _istop:.0f}s ago) -> skip auto-recover")
            return
        st = self.states.get(key)
        if st != STOPPED:
            return
        if not self.last_ready_at.get(key):
            return  # 从未就绪过 -> 不主动拉起(避免误启动)
        logger.warning(f"GPU_SUPERVISOR: {key} unexpectedly STOPPED -> auto-recover start")
        await self.start(key)

    async def ensure_ready(self, key: str) -> bool:
        """就绪即返回 True；否则尝试 start（4A 下 start 会被拒绝但不报错）。"""
        # R4: park 的 worker 一律不唤醒（含已在运行的情形也视为不可用）
        if self.is_parked(key):
            logger.info(f"GPU_SUPERVISOR: {key} ensure_ready -> False (parked, park={self.park})")
            return False
        try:
            await self.probe(key, deep=False)
            if self.states.get(key) == READY:
                return True
            r = await self.start(key)
            return bool(r.get("ok"))
        except Exception as e:  # noqa: BLE001
            self.last_error[key] = str(e)
            return False

    async def wait_ready(self, key: str, timeout: Optional[float] = None) -> bool:
        spec = self.specs.get(key)
        if spec is None:
            return False
        t = timeout if timeout is not None else spec.start_timeout_s
        deadline = time.monotonic() + t
        while time.monotonic() < deadline:
            r = await self.probe(key, deep=False)
            if r.get("stage") == "ready":
                d = await self._probe_deep(spec, self.readiness_timeout)
                if d.get("ok"):
                    return True
            await asyncio.sleep(1.0)
        return False

    # ---------------- R4: park 主动停止（维护动作，绕过 peer 护栏）
    async def _enforce_park(self) -> None:
        """把处于运行态的被 park worker 主动停掉（内部维护路径）。

        · 绕过 peer 护栏与 control 白名单：park 是显式维护动作；
          护栏只约束常规 control 路径（R4 明确要求，且不削弱之）。
        · 异常绝不外抛，避免影响监控循环。
        """
        try:
            parked = self._parked_set()
            if not parked:
                return
            for key in parked:
                st = self.states.get(key, STOPPED)
                if st in (READY, RUNNING, STARTING, WAKING):
                    logger.warning(f"GPU_SUPERVISOR: park={self.park} -> actively stopping "
                                   f"'{key}' (bypass peer guard)")
                    r = await self.stop(key, bypass_peer_guard=True, bypass_control=True)
                    logger.warning(f"GPU_SUPERVISOR: park stop '{key}' -> ok={r.get('ok')} "
                                   f"state={r.get('state')}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"GPU_SUPERVISOR: park enforcement error (ignored): "
                           f"{type(e).__name__}: {e}")

    # ---------------- 后台监控（只读，永不抛异常）
    async def _monitor(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.readiness_interval)
                # R3: 每 tick 先刷新策略（auto_recover_check 之前），实现 ≤10s 热生效
                self.refresh_policy()
                # R4: 被 park 的运行态 worker 主动停止
                await self._enforce_park()
                for k in self.specs:
                    deep = (time.monotonic() - self._last_deep.get(k, 0.0)) > self.deep_probe_interval
                    await self.probe(k, deep=deep)
                    await self.auto_recover_check(k)
                self.publish()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning(f"GPU_SUPERVISOR: monitor cycle error (ignored): {e}")

    async def start_monitor(self) -> None:
        """A2: 幂等 —— 已在运行则不重复创建监控任务。

        启动监控前先做一次策略初始化刷新，使 config/voice.yaml 的值在
        Core 启动后立即生效（无需等待第一个 tick）。
        """
        self.refresh_policy(initial=True)
        if self._monitor_task is None or self._monitor_task.done():
            self._monitor_task = asyncio.get_running_loop().create_task(
                self._monitor(), name="gpu-worker-supervisor-monitor")

    def publish(self) -> None:
        """把状态写入共享指标（供 /tmp/voice-agent-kws-status.json 与日志使用）。"""
        try:
            import kws_metrics
            st = self.get_status()
            # 顶层扁平化，便于外部一眼读取（任务书要求的字段名）
            flat = {
                "gpu_supervisor": st,
                "gpu_supervisor_control_enabled": st.get("control_enabled"),
                "asr_state": st.get("asr_state"),
                "tts_state": st.get("tts_state"),
                "asr_ready": st.get("asr_ready"),
                "tts_ready": st.get("tts_ready"),
                "asr_last_start_ms": st.get("asr_last_start_ms"),
                "tts_last_start_ms": st.get("tts_last_start_ms"),
                "asr_last_error": st.get("asr_last_error"),
                "tts_last_error": st.get("tts_last_error"),
            }
            kws_metrics.update(flat)
        except Exception:
            pass

    async def shutdown(self) -> None:
        t = self._monitor_task
        if t and not t.done():
            t.cancel()


# ----------------------------------------------------------------- 默认配置
def build_default_supervisor() -> Optional[GpuWorkerSupervisor]:
    """按环境变量构造 supervisor；任何异常都返回 None（绝不影响主链路）。"""
    try:
        if not _envb("GPU_SUPERVISOR_ENABLED", True):
            logger.info("GPU_SUPERVISOR: disabled by config")
            return None
        asr = WorkerSpec(
            key="asr", label="qwen-asr(vLLM)",
            proc_pattern=_env("ASR_PROC_PATTERN", "vllm serve"),
            port=_envi("ASR_PORT", 8010), host=_env("ASR_HOST", "0.0.0.0"),
            health_url=_env("ASR_READY_URL", "http://127.0.0.1:8010/health"),
            launch_cmd=_env("ASR_LAUNCH_CMD",
                            "su - neilxu -c 'bash /home/neilxu/vllm-serve.sh'"),
            log_path=_env("ASR_LOG", "/mnt/1T/vllm-serve.log"),
            start_timeout_s=_envf("ASR_START_TIMEOUT", 180.0),
            stop_timeout_s=_envf("ASR_STOP_TIMEOUT", 120.0),
            sigterm_grace_s=_envf("ASR_SIGTERM_GRACE_S", 120.0),
            sigkill_once=_envb("ASR_SIGKILL_ONCE", False),
            ws_url=_env("ASR_WS_URL", "ws://127.0.0.1:8010/v1/realtime"),
            deep_probe="ws",
        )
        tts = WorkerSpec(
            key="tts", label="qwen-tts(qwentts.cpp)",
            proc_pattern=_env("TTS_PROC_PATTERN", "tts-server --model"),
            port=_envi("TTS_PORT", 8021), host=_env("TTS_HOST", "127.0.0.1"),
            health_url=_env("TTS_READY_URL", "http://127.0.0.1:8021/health"),
            launch_cmd=_env("TTS_LAUNCH_CMD", "bash /opt/voice-agent/deploy/tts/start-q8-logged.sh"),
            launch_cwd=_env("TTS_LAUNCH_CWD", "/opt/voice-agent/runtime/tts"),
            log_path=_env("TTS_LOG", "/opt/voice-agent-data/logs/tts/main-8021.log"),
            start_timeout_s=_envf("TTS_START_TIMEOUT", 120.0),
            stop_timeout_s=_envf("TTS_STOP_TIMEOUT", 60.0),
            sigterm_grace_s=_envf("TTS_SIGTERM_GRACE_S", 12.0),
            sigkill_once=_envb("TTS_SIGKILL_ONCE", True),
            settle_before_start=_envb("TTS_SETTLE_BEFORE_START", True),
            health_must_contain=_env("TTS_HEALTH_CONTAINS", "ok"),
            # Stage 3.3: 真就绪 = /health + /v1/models（零生成），不再做真实合成
            deep_probe=_env("TTS_DEEP_PROBE", "health_ready"),
            models_url=_env("TTS_MODELS_URL", "http://127.0.0.1:8021/v1/models"),
            expected_model=_env("TTS_EXPECTED_MODEL",
                                "qwen3-tts-0.6b-customvoice-q8"),
        )
        # R1: 策略值统一从配置层读取（env > config/voice.yaml > 内置默认），
        # 使 voice.yaml 成为唯一维护点；运行期再由 refresh_policy() 续热更新。
        allow = _policy_resolve(
            "control_allow",
            [x.strip() for x in _env("GPU_SUPERVISOR_CONTROL_ALLOW", "").split(",")
             if x.strip()])
        if isinstance(allow, str):
            allow = [x.strip() for x in allow.split(",") if x.strip()]
        elif isinstance(allow, (list, tuple, set)):
            allow = [str(x).strip() for x in allow if str(x).strip()]
        else:
            allow = []
        sup = GpuWorkerSupervisor(
            [asr, tts],
            control_enabled=bool(_policy_resolve(
                "control_enabled", _envb("GPU_SUPERVISOR_CONTROL_ENABLED", False))),
            readiness_interval=_envf("READINESS_INTERVAL", 10.0),
            readiness_timeout=_envf("READINESS_TIMEOUT", 5.0),
            deep_probe_interval=_envf("DEEP_PROBE_INTERVAL", 120.0),
            control_allow=allow,
            stop_timeout_s=_envf("STOP_TIMEOUT", 60.0),
            auto_recover=bool(_policy_resolve(
                "auto_recover", _envb("GPU_SUPERVISOR_AUTO_RECOVER", False))),
            recover_grace_s=float(_policy_resolve(
                "recover_grace_s", _envf("AUTO_RECOVER_GRACE", 600.0))),
            park=str(_policy_resolve("park", "none")),
        )
        # 初始化来源快照（后续 refresh_policy 仅当配置变化时才覆盖字段）
        try:
            sup.refresh_policy(initial=True)
        except Exception:  # noqa: BLE001
            pass
        logger.info(
            f"GPU_SUPERVISOR: configured (control_enabled={sup.control_enabled} "
            f"allow={sorted(sup.control_allow)} auto_recover={sup.auto_recover} "
            f"park={sup.park} interval={sup.readiness_interval}s "
            f"timeout={sup.readiness_timeout}s) workers={list(sup.specs)}")
        return sup
    except Exception as e:  # noqa: BLE001
        logger.warning(f"GPU_SUPERVISOR: build failed (ignored): {e}")
        return None


_singleton: Optional[GpuWorkerSupervisor] = None


def get_supervisor() -> Optional[GpuWorkerSupervisor]:
    """进程级单例；构造失败返回 None，调用方必须容忍 None。"""
    global _singleton
    try:
        if _singleton is None:
            _singleton = build_default_supervisor()
    except Exception:
        return None
    return _singleton
