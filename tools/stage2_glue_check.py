#!/usr/bin/env python3
"""Stage 2 胶水自检：bootstrap 导出函数 + facade 观察器可用性。"""
from __future__ import annotations

import sys

sys.path.insert(0, "/opt/voice-agent")

from core.events.bus import get_bus, safe_emit  # noqa: E402
from core.controller.bootstrap import (  # noqa: E402
    core_observers, emit_kws_native, emit_session_event, emit_state_change,
)

FAIL: list[str] = []


def check(n: str, c: bool, d: str = "") -> None:
    print(f"  [{'PASS' if c else 'FAIL'}] {n}" + (f"  — {d}" if d else ""))
    if not c:
        FAIL.append(n)


bus = get_bus()
q = bus.subscribe()

print("\n\033[1mA. safe_emit 支持 timestamp\033[0m")
r = safe_emit("state.idle", session_id="s-x", data={"a": 1}, timestamp=1789115999.5)
check("safe_emit 带 timestamp 成功", r is not None)
ev = q.get_nowait()
check("timestamp 被正确写入", ev["timestamp"] == 1789115999.5, str(ev["timestamp"]))

print("\n\033[1mB. emit_state_change(old,new,reason)\033[0m")
emit_state_change("ACTIVE", "WARM_IDLE", "idle_30s")
ev = q.get_nowait()
check("发出 state.warm_idle", ev["type"] == "state.warm_idle", ev["type"])
check("data 含 from/to/reason",
      ev["data"] == {"from": "ACTIVE", "to": "WARM_IDLE", "reason": "idle_30s"}, str(ev["data"]))
emit_state_change("WARM_IDLE", "IDLE", "idle_120s")
check("发出 state.idle", q.get_nowait()["type"] == "state.idle")
emit_state_change("BOGUS", "NOPE", "x")
check("未知状态不发事件", q.empty())

print("\n\033[1mC. emit_kws_native(voice-kws 原生)\033[0m")
emit_kws_native({"event": "WAKE", "keyword": "哈喽哈喽", "source": "kws", "score": 0.93})
ev = q.get_nowait()
check("WAKE → wake.detected", ev["type"] == "wake.detected", ev["type"])
check("keyword 透传", ev["data"].get("keyword") == "哈喽哈喽", str(ev["data"]))
emit_kws_native({"event": "READY"})
check("READY 不发事件", q.empty())
emit_kws_native({"event": "HELLO"})
check("HELLO 不发事件", q.empty())

print("\n\033[1mD. emit_session_event\033[0m")
emit_session_event("connected", "fake-client-1")
ev = q.get_nowait()
check("connected → session.started", ev["type"] == "session.started", ev["type"])
check("session_id 已分配", bool(ev.get("session_id")), str(ev.get("session_id")))
emit_session_event("disconnected", "fake-client-1")
check("disconnected → session.ended", q.get_nowait()["type"] == "session.ended")

print("\n\033[1mE. core_observers() 降级安全\033[0m")
obs = core_observers()
check("返回 1 个 observer", isinstance(obs, list) and len(obs) == 1, str(obs))

print("\n\033[1mF. TtsLifecycleWatcher\033[0m")
from core.gpu_manager.facade import TtsLifecycleWatcher, get_gpu_manager  # noqa: E402
w = TtsLifecycleWatcher(interval=999)
check("可实例化", w is not None)
check("有 start/stop", hasattr(w, "start") and hasattr(w, "stop"))
check("facade 有 ensure_tts_ready", hasattr(get_gpu_manager(), "ensure_tts_ready"))

bus.unsubscribe(q)
if FAIL:
    print(f"\n\033[1m结果: \033[31m{FAIL}\033[0m\033[0m")
else:
    print("\n\033[1m结果: \033[32mALL PASS\033[0m\033[0m")
sys.exit(1 if FAIL else 0)
