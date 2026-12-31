#!/usr/bin/env python3
"""R7 自测：GPU 监督器策略热切换（config/voice.yaml 单点开关 · 免重启）

覆盖任务书 R7：
  1. loader：同进程内改 yaml → load_yaml() 返回新值（不重启）
  2. 策略解析：park=all/asr/none、control_allow 列表与字符串两种写法
  3. park 拦截 start（fake/stub spec，**不真启动进程**）
  4. park 不破坏 peer 护栏（常规 stop 仍按原规则拒绝）

安全边界（硬性）：
  · 只使用**永不匹配任何真实进程**的 proc_pattern；
  · 绝不 start 成功、绝不 kill 真实 PID、绝不连真实端口；
  · 全程用临时 VOICE_CONFIG / CPU_LAUNCH_LOG，不触碰生产配置/日志/GPU。
运行：  .venv/bin/python tests/test_gpu_supervisor_hot_policy.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import textwrap
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PASS = 0
FAIL = 0


def check(cond: bool, label: str, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {label}" + (f"   [{detail}]" if detail else ""))
    else:
        FAIL += 1
        print(f"  FAIL  {label}" + (f"   [{detail}]" if detail else ""))


_MTIME = [1_700_000_000_000_000_000]


def write_yaml(path: Path, text: str) -> None:
    """写 yaml 并强制推进 mtime_ns，确保 loader 的 (mtime,size) 失效判定可靠。"""
    path.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
    _MTIME[0] += 1_000_000  # +1ms
    t = _MTIME[0]
    os.utime(path, ns=(t, t))


_ISOLATED_KEYS = [
    "VOICE_CONFIG", "CPU_LAUNCH_LOG",
    "GPU_SUPERVISOR_CONTROL_ENABLED", "GPU_SUPERVISOR_CONTROL_ALLOW",
    "GPU_SUPERVISOR_AUTO_RECOVER", "AUTO_RECOVER_GRACE", "GPU_SUPERVISOR_PARK",
]


def _reset_loader_cache() -> None:
    try:
        from core.config import loader
        loader._YAML_CACHE = None            # type: ignore[attr-defined]
        loader._YAML_CACHE_STAT = None       # type: ignore[attr-defined]
        loader._YAML_CACHE_PATH = None       # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass


@contextmanager
def isolated_config():
    """隔离环境 + 临时 VOICE_CONFIG；退出时恢复并清空 loader 缓存。"""
    saved = {k: os.environ.get(k) for k in _ISOLATED_KEYS}
    for k in _ISOLATED_KEYS:
        os.environ.pop(k, None)
    with tempfile.TemporaryDirectory() as d:
        dd = Path(d)
        vp = dd / "voice.yaml"
        os.environ["VOICE_CONFIG"] = str(vp)
        os.environ["CPU_LAUNCH_LOG"] = str(dd / "launch.log")
        try:
            yield vp
        finally:
            _reset_loader_cache()
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


# ---------------------------------------------------------------- fake specs
def _make_sup(**kw):
    from core.gpu_manager.supervisor import GpuWorkerSupervisor, WorkerSpec

    def spec(key: str, port: int) -> WorkerSpec:
        return WorkerSpec(
            key=key, label=f"stub-{key}",
            proc_pattern=f"zz-nosuch-proc-{key}-{os.getpid()}",  # 永不匹配真实进程
            port=port, host="127.0.0.1",
            health_url=f"http://127.0.0.1:{port}/health",
            launch_cmd="true", log_path="/dev/null",
            start_timeout_s=0.3, stop_timeout_s=1.0, sigterm_grace_s=0.3,
        )

    sup = GpuWorkerSupervisor(
        [spec("asr", 65001), spec("tts", 65002)],
        control_enabled=kw.get("control_enabled", True),
        readiness_interval=10.0, readiness_timeout=0.2,
        control_allow=kw.get("control_allow", ["asr", "tts"]),
        stop_timeout_s=1.0, auto_recover=kw.get("auto_recover", False),
    )
    return sup


# ---------------------------------------------------------------- R7.1 / R7.2
def test_loader_hot_reload() -> None:
    from core.config import loader
    with isolated_config() as vp:
        write_yaml(vp, "gpu_supervisor:\n  park: none\n")
        got1 = loader.load_yaml().get("gpu_supervisor.park")
        write_yaml(vp, "gpu_supervisor:\n  park: all\n")
        got2 = loader.load_yaml().get("gpu_supervisor.park")
        check(got1 == "none" and got2 == "all",
              "R7.1 同进程改 yaml → load_yaml() 立即返回新值", f"{got1} -> {got2}")

        # 解析失败 → 返回上一次成功结果，绝不抛异常
        vp.write_text("{ this is : not : valid : [ yaml", encoding="utf-8")
        _MTIME[0] += 1_000_000
        os.utime(vp, ns=(_MTIME[0], _MTIME[0]))
        try:
            got3 = loader.load_yaml().get("gpu_supervisor.park")
            check(got3 == "all", "R2 解析失败 → 返回上一次成功结果（不抛）", f"park={got3}")
        except Exception as e:  # noqa: BLE001
            check(False, "R2 解析失败必须不抛异常", f"{type(e).__name__}: {e}")


def test_policy_parse() -> None:
    from core.config import loader
    with isolated_config() as vp:
        write_yaml(vp, """
            gpu_supervisor:
              control_allow: [asr, tts]
              park: all
        """)
        allow, src = loader.resolve("gpu_supervisor.control_allow")
        park, _ = loader.resolve("gpu_supervisor.park")
        check(allow == ["asr", "tts"] and src == "yaml",
              "R7.2a control_allow 列表写法 → list[str]", f"{allow} src={src}")
        check(park == "all", "R7.2b park=all 解析", f"park={park}")

        write_yaml(vp, """
            gpu_supervisor:
              control_allow: "tts, asr, tts"
              park: asr
        """)
        allow2, _ = loader.resolve("gpu_supervisor.control_allow")
        park2, _ = loader.resolve("gpu_supervisor.park")
        check(allow2 == ["tts", "asr"],
              "R7.2c control_allow 字符串写法 → 去空去重保序", f"{allow2}")
        check(park2 == "asr", "R7.2d park=asr 解析", f"park={park2}")

        write_yaml(vp, "gpu_supervisor:\n  park: none\n")
        park3, _ = loader.resolve("gpu_supervisor.park")
        check(park3 == "none", "R7.2e park=none 解析", f"park={park3}")

        write_yaml(vp, "version: 1\n")
        allow_def, src_def = loader.resolve("gpu_supervisor.control_allow")
        park_def, _ = loader.resolve("gpu_supervisor.park")
        check(allow_def == ["asr", "tts"] and src_def == "default"
              and park_def == "none",
              "R1 缺项回落内置默认（= 当前生产行为）",
              f"{allow_def} src={src_def} park={park_def}")

        # 优先级：env > yaml
        os.environ["GPU_SUPERVISOR_PARK"] = "tts"
        try:
            write_yaml(vp, "gpu_supervisor:\n  park: all\n")
            park_env, src_env = loader.resolve("gpu_supervisor.park")
            check(park_env == "tts" and src_env == "env",
                  "R1 优先级 env > yaml", f"park={park_env} src={src_env}")
        finally:
            os.environ.pop("GPU_SUPERVISOR_PARK", None)


# ---------------------------------------------------------------- R3
def test_refresh_policy() -> None:
    with isolated_config() as vp:
        write_yaml(vp, """
            gpu_supervisor:
              control_enabled: true
              control_allow: [asr]
              auto_recover: false
              recover_grace_s: 123
              park: tts
        """)
        sup = _make_sup()
        sup.refresh_policy(initial=True)
        check(sup.park == "tts", "R3 refresh park→tts", sup.park)
        check(sup.control_allow == {"asr"}, "R3 refresh control_allow", str(sup.control_allow))
        check(sup.auto_recover is False, "R3 refresh auto_recover=false")
        check(abs(sup.recover_grace_s - 123.0) < 1e-9, "R3 refresh recover_grace_s=123")

        write_yaml(vp, """
            gpu_supervisor:
              control_enabled: true
              control_allow: [asr, tts]
              auto_recover: true
              recover_grace_s: 600
              park: none
        """)
        changed = sup.refresh_policy()
        check(changed is True and sup.park == "none" and sup.auto_recover is True
              and sup.control_allow == {"asr", "tts"},
              "R3 文件变化 → 下一 tick 刷新生效")

        # 配置未变时，API 内存态切换不被刷新撤销
        sup.apply_policy({"park": "all"}, source="api")
        sup.refresh_policy()
        check(sup.park == "all",
              "R5 API 内存态切换不被 refresh 撤销", sup.park)


# ---------------------------------------------------------------- R4
def test_park_blocks_start() -> None:
    sup = _make_sup()
    sup.apply_policy({"park": "tts"})
    r = asyncio.run(sup.start("tts"))
    check(r.get("ok") is False and r.get("error") == "parked"
          and r.get("guard") == "parked",
          "R7.3 park 拦截 start（返回 parked）", str(r))
    check(sup.states.get("tts") == "STOPPED", "R7.3 被 park worker 未被启动")
    check(asyncio.run(sup.ensure_ready("tts")) is False,
          "R4 park 拦截 ensure_ready（按需唤醒入口）")
    check(sup.is_parked("asr") is False, "R4 park=tts 只影响 tts")

    sup.apply_policy({"park": "all"})
    check(sup.is_parked("asr") and sup.is_parked("tts"), "R4 park=all 覆盖全部")
    sup.apply_policy({"park": "none"})
    check(not sup.is_parked("asr") and not sup.is_parked("tts"),
          "R4 解除 park → 立即恢复可按需启动")


def test_peer_guard_intact() -> None:
    sup = _make_sup()
    sup.control_enabled = True
    sup.control_allow = {"asr", "tts"}
    sup.states["asr"] = "RUNNING"
    sup.states["tts"] = "STOPPED"  # peer 未 READY
    r = asyncio.run(sup.stop("asr"))
    check(r.get("guard") == "peer_not_ready",
          "R7.4 常规 stop 仍受 peer 护栏约束", str(r.get("guard")))
    check(sup.states.get("asr") == "RUNNING", "R7.4 常规 stop 未执行（asr 仍在跑）")


def test_park_bypass_peer_guard() -> None:
    sup = _make_sup()
    sup.control_enabled = True
    sup.control_allow = {"asr", "tts"}
    sup.states["tts"] = "RUNNING"
    sup.states["asr"] = "STOPPED"  # peer 未 READY —— 常规 stop 会被护栏拒绝
    sup.apply_policy({"park": "tts"})
    asyncio.run(sup._enforce_park())
    check(sup.states.get("tts") == "STOPPED",
          "R4 park 主动停止运行态 worker（绕过 peer 护栏）")


def test_park_skips_auto_recover() -> None:
    sup = _make_sup(auto_recover=True)
    sup.control_enabled = True
    sup.control_allow = {"asr", "tts"}
    sup.states["tts"] = "STOPPED"
    sup.last_ready_at["tts"] = time.time()
    called = []

    async def fake_start(k):  # type: ignore[no-untyped-def]
        called.append(k)
        return {"ok": True, "state": "WAKING"}

    sup.start = fake_start  # type: ignore[assignment]
    sup.apply_policy({"park": "tts"})
    asyncio.run(sup.auto_recover_check("tts"))
    check(not called and sup.states.get("tts") == "STOPPED",
          "R4 park worker 跳过 auto_recover（即使 auto_recover=true）")

    sup.apply_policy({"park": "none"})
    asyncio.run(sup.auto_recover_check("tts"))
    check(called == ["tts"], "R4 解除 park → auto_recover 恢复", str(called))


def test_policy_validation() -> None:
    sup = _make_sup()
    sup.apply_policy({"park": "tts"})
    before = sup.policy_snapshot()
    bad_inputs = [
        {"bogus": 1},
        {"park": "nope"},
        {"control_allow": "bogus"},
        {"recover_grace_s": -1},
        {"control_enabled": "maybe"},
        {},
    ]
    ok = True
    for bad in bad_inputs:
        try:
            sup.apply_policy(bad)
            ok = False
            print(f"        (未拒绝: {bad})")
        except ValueError:
            pass
    check(ok, "R5 非法 key/值全部被拒绝（ValueError/400）")
    check(sup.policy_snapshot() == before, "R5 非法输入不改变任何状态")


def main() -> int:
    print("=" * 78)
    print("R7 自测：GPU 监督器策略热切换（离线，不碰生产进程/GPU）")
    print("=" * 78)
    for fn in (test_loader_hot_reload, test_policy_parse, test_refresh_policy,
               test_park_blocks_start, test_peer_guard_intact,
               test_park_bypass_peer_guard, test_park_skips_auto_recover,
               test_policy_validation):
        print(f"\n[{fn.__name__}]")
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            check(False, f"{fn.__name__} 抛异常", f"{type(e).__name__}: {e}")
    print("-" * 78)
    print(f"PASS={PASS}  FAIL={FAIL}  →  {'✅ ALL PASS' if FAIL == 0 else '❌ FAIL'}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
