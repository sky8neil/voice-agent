#!/usr/bin/env python3
"""Stage 3.1 离线自检 —— 证明「TTS 生命周期唯一入口 = GpuManagerFacade」。

不接触生产：全部使用 FakeSupervisor（记录调用、模拟状态迁移）。

覆盖：
  A. facade 成为唯一 start/stop 入口，且 start_tts 幂等（绝不第二次 spawn）
  B. 只读查询 available()/tts_state()/tts_probed()
  C. VoiceStateMachine 只经 facade（IDLE 卸载 / 离开 IDLE 唤醒）
  D. qwen_tts_service / voice_state_machine 源码中不再出现 supervisor 直连
"""
from __future__ import annotations

import inspect
import os
import sys

sys.path.insert(0, "/opt/voice-agent")

PASS = FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name}  {detail}")


class FakeSupervisor:
    """最小 supervisor 替身：记录 start/stop 调用，模拟状态机。"""

    STOPPED, WAKING, READY, STOPPING = "STOPPED", "WAKING", "READY", "STOPPING"

    def __init__(self) -> None:
        self.states = {"tts": self.STOPPED, "asr": self.READY}
        self.last_probe = {"tts": {}, "asr": {"ok": True}}
        self.calls: list[tuple[str, str]] = []
        self.launch_count = {"tts": 0}
        self.spawn_count = 0

    async def start(self, key: str) -> dict:
        self.calls.append(("start", key))
        st = self.states.get(key)
        if st in ("WAKING", "READY", "RUNNING", "STARTING"):      # supervisor 自身幂等
            return {"ok": True, "noop": True, "state": st}
        self.states[key] = self.WAKING
        self.launch_count[key] = self.launch_count.get(key, 0) + 1
        self.spawn_count += 1
        self.states[key] = self.READY
        return {"ok": True, "state": self.READY}

    async def stop(self, key: str) -> dict:
        self.calls.append(("stop", key))
        self.states[key] = self.STOPPING
        self.states[key] = self.STOPPED
        return {"ok": True, "state": self.STOPPED, "waited_s": 0.5, "sigkill_used": False}

    async def probe(self, key: str, deep: bool = False) -> dict:
        self.calls.append(("probe", key))
        self.last_probe[key] = {"ok": True}
        return {"state": self.states.get(key), "stage": "ready"}

    async def wait_ready(self, key: str, timeout=None) -> bool:
        self.calls.append(("wait_ready", key))
        self.last_probe[key] = {"ok": True}      # 真 supervisor.wait_ready 内部会 probe()
        return self.states.get(key) == self.READY

    def get_status(self) -> dict:
        return {"states": dict(self.states), "launch_count": dict(self.launch_count)}


def main() -> int:
    import asyncio

    from core.gpu_manager.facade import GpuManagerFacade
    from voice_state_machine import VoiceState, VoiceStateMachine

    print("A. facade = TTS 唯一入口 / 幂等性")
    fake = FakeSupervisor()
    gm = GpuManagerFacade(fake)
    check("available() == True", gm.available() is True)
    check("tts_state() 初始 STOPPED", gm.tts_state() == "STOPPED")
    check("tts_probed() == False（从未探测）", gm.tts_probed() is False)

    r1 = asyncio.run(gm.start_tts(reason="selftest#1"))
    check("start_tts -> ok/READY", r1.get("ok") and r1.get("state") == "READY", str(r1))
    check("spawn 恰好 1 次", fake.spawn_count == 1, f"spawn={fake.spawn_count}")
    check("launch_count.tts == 1", fake.launch_count["tts"] == 1)

    r2 = asyncio.run(gm.start_tts(reason="selftest#2(已 READY)"))
    check("已 READY 时 start_tts 为 no-op", r2.get("noop") is True, str(r2))
    check("★ 绝不产生第二个实例：spawn 仍为 1", fake.spawn_count == 1, f"spawn={fake.spawn_count}")
    check("★ launch_count.tts 仍为 1", fake.launch_count["tts"] == 1)

    r3 = asyncio.run(gm.start_tts(reason="selftest#3(WAKING)"))
    fake.states["tts"] = "WAKING"
    r4 = asyncio.run(gm.start_tts(reason="selftest#4(WAKING)"))
    check("WAKING 时 start_tts no-op（不起第二个）", r4.get("noop") is True, str(r4))
    check("★ WAKING 期间 spawn 未增加", fake.spawn_count == 1, f"spawn={fake.spawn_count}")
    _ = r3

    print("B. 卸载入口 + 只读查询")
    rd = asyncio.run(gm.stop_tts_detail(reason="selftest"))
    check("stop_tts_detail -> ok/STOPPED", rd.get("ok") and rd.get("state") == "STOPPED", str(rd))
    check("stop_tts_detail 透传 waited_s", rd.get("waited_s") == 0.5, str(rd))
    check("stop_tts() bool 契约", asyncio.run(gm.stop_tts()) is True)
    check("wait_tts_ready 委托 supervisor", asyncio.run(gm.wait_tts_ready(0.1)) is False)
    fake.states["tts"] = "READY"
    check("tts_state() == READY", gm.tts_state() == "READY")
    check("tts_probed() 探测后为 True", gm.tts_probed() is True)
    fake.last_probe["tts"] = {}
    check("tts_probed() 未探测 -> False（不阻断语义基础）", gm.tts_probed() is False)
    asyncio.run(fake.probe("tts"))
    check("probe() 后 tts_probed() -> True", gm.tts_probed() is True)
    gm_none = GpuManagerFacade.__new__(GpuManagerFacade)
    gm_none._sup = None
    import core.gpu_manager.supervisor as _s

    _orig = _s.get_supervisor
    _s.get_supervisor = lambda: None                      # 模拟「未装配」
    try:
        check("未装配时 available() == False", gm_none.available() is False)
        check("未装配时 start_tts 安全返回 ok=False",
              asyncio.run(gm_none.start_tts()).get("ok") is False)
        check("未装配时 stop_tts_detail 安全返回", asyncio.run(gm_none.stop_tts_detail()).get("ok") is False)
    finally:
        _s.get_supervisor = _orig

    print("C. VoiceStateMachine 只经 facade")
    fake2 = FakeSupervisor()
    fake2.states["tts"] = "READY"
    fake2.last_probe["tts"] = {"ok": True}
    sm = VoiceStateMachine(active_idle_seconds=60, warm_idle_seconds=600)
    sm.attach_supervisor(fake2)
    check("状态机不再暴露 _sup()（旧直连入口已删除）", not hasattr(sm, "_sup"))
    check("状态机 facade 已绑定", sm._facade() is not None)
    check("facade 读到的 tts 状态正确", sm._facade().tts_state() == "READY")

    asyncio.run(_sm_cycle(sm, VoiceState))
    check("IDLE 边界 -> 经 facade 调用 supervisor.stop('tts')",
          ("stop", "tts") in fake2.calls, str(fake2.calls))
    check("离开 IDLE -> 经 facade 调用 supervisor.start('tts')",
          ("start", "tts") in fake2.calls, str(fake2.calls))
    check("★ 一次唤醒只 spawn 一个 TTS", fake2.spawn_count == 1, f"spawn={fake2.spawn_count}")

    print("D. 源码级：业务文件不再直连 supervisor")
    import qwen_tts_service
    import voice_state_machine as vsm_mod

    for mod, label in ((qwen_tts_service, "qwen_tts_service.py"), (vsm_mod, "voice_state_machine.py")):
        src = inspect.getsource(mod)
        check(f"{label} 无 `gpu_worker_supervisor import`", "gpu_worker_supervisor" not in src)
        check(f"{label} 无 `sup.start/stop(`", ".start(\"tts\")" not in src and ".stop(\"tts\")" not in src)
        check(f"{label} 无 `states.get(\"tts\")` 轮询", 'states.get("tts")' not in src)
    check("qwen_tts_service 已改用 facade", "get_gpu_manager" in inspect.getsource(qwen_tts_service))

    print("E. 文字 fallback 语义（TTS 不就绪 -> 降级纯文本）")
    import core.gpu_manager.facade as _fac
    from qwen_tts_service import Qwen3TTSService

    class _Stub:
        _backend_ready = Qwen3TTSService._backend_ready
        _ensure_backend_ready = Qwen3TTSService._ensure_backend_ready

    stub = _Stub()

    class FakeGM:
        def __init__(self) -> None:
            self.available_ = True
            self.probed_ = True
            self.state_ = "STOPPED"
            self.ready_ = False
            self.started: list[str] = []

        def available(self) -> bool:
            return self.available_

        def tts_probed(self) -> bool:
            return self.probed_

        def tts_state(self) -> str:
            return self.state_

        async def start_tts(self, *, reason: str = "") -> dict:
            self.started.append(reason)
            return {"ok": True, "state": "WAKING"}

        async def wait_tts_ready(self, timeout=None) -> bool:
            return self.ready_

    _orig_gm = _fac.get_gpu_manager
    gm_fake = FakeGM()
    _fac.get_gpu_manager = lambda: gm_fake
    try:
        got = asyncio.run(stub._ensure_backend_ready(0.1))
        check("TTS STOPPED -> 主动经 facade 唤醒", gm_fake.started == ["tts_service_ensure_backend_ready"],
              str(gm_fake.started))
        check("★ 等不到 READY -> 返回 False（走纯文本 fallback）", got is False, str(got))
        gm_fake.ready_ = True
        check("READY 后 -> 返回 True（语音输出）",
              asyncio.run(stub._ensure_backend_ready(0.1)) is True)
        gm_fake.state_ = "READY"
        check("_backend_ready: probed+READY -> True", stub._backend_ready() is True)
        gm_fake.state_ = "STOPPED"
        check("_backend_ready: probed+STOPPED -> False（可降级）", stub._backend_ready() is False)
        gm_fake.probed_ = False
        check("_backend_ready: 未探测 -> True（绝不误降级）", stub._backend_ready() is True)
        gm_fake.probed_, gm_fake.available_ = True, False
        check("_backend_ready: supervisor 不可用 -> True", stub._backend_ready() is True)
    finally:
        _fac.get_gpu_manager = _orig_gm

    print("F. 控制面 control_api 也经 facade（唯一入口）")
    os.environ["GPU_SUPERVISOR_CONTROL_API"] = "1"
    os.environ["GPU_SUPERVISOR_CONTROL_ENABLED"] = "1"
    os.environ["GPU_SUPERVISOR_CONTROL_ALLOW"] = "tts,asr"
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from core.gpu_manager import control_api as capi
    from core.gpu_manager import facade as _fc

    fake2 = FakeSupervisor()
    app = FastAPI()
    app.include_router(capi.build_router(lambda: fake2))
    try:
        cli = TestClient(app, client=("127.0.0.1", 5555))
    except TypeError:
        capi._LOOPBACK = capi._LOOPBACK | {"testclient"}
        cli = TestClient(app)

    seen = []
    _orig_sw = _fc.GpuManagerFacade.start_worker

    async def _spy(self, worker, **kw):
        seen.append(("start_worker", worker))
        return await _orig_sw(self, worker, **kw)

    _fc.GpuManagerFacade.start_worker = _spy
    try:
        r1 = cli.post("/control/gpu-worker/start/tts")
        r2 = cli.post("/control/gpu-worker/stop/tts")
    finally:
        _fc.GpuManagerFacade.start_worker = _orig_sw
    check("POST /start/tts -> 200", r1.status_code == 200, r1.text[:70])
    check("★ start 经 facade.start_worker（无绕过）", ("start_worker", "tts") in seen)
    check("POST /stop/tts -> 200", r2.status_code == 200, r2.text[:70])
    check("★ stop 落到 supervisor.stop('tts')", ("stop", "tts") in fake2.calls)
    print(f"\n结果: {PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


async def _sm_cycle(sm, VS) -> None:
    """驱动 ACTIVE -> IDLE -> ACTIVE，等待后台任务完成。"""
    import asyncio

    sm._set_state(VS.ACTIVE, "selftest_init")
    sm._set_state(VS.IDLE, "selftest_idle")
    if sm._tts_sleep_task:
        await asyncio.wait_for(sm._tts_sleep_task, timeout=5)
    sm._set_state(VS.ACTIVE, "selftest_wake")
    if sm._tts_wake_task:
        await asyncio.wait_for(sm._tts_wake_task, timeout=5)
    await asyncio.sleep(0)


if __name__ == "__main__":
    os.environ.setdefault("TTS_IDLE_SLEEP", "1")
    raise SystemExit(main())
