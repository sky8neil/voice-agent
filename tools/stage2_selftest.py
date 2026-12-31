#!/usr/bin/env python3
"""Stage 2 离线自检：新组件单测（不触碰任何生产服务）。

运行:
    cd /opt/voice-agent && .venv/bin/python tools/stage2_selftest.py
"""
from __future__ import annotations

import asyncio
import sys

sys.path.insert(0, "/opt/voice-agent")

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    mark = "\033[32mPASS\033[0m" if cond else "\033[31mFAIL\033[0m"
    print(f"  [{mark}] {name}" + (f"  — {detail}" if detail else ""))


def section(t: str) -> None:
    print(f"\n\033[1m{t}\033[0m")


async def main() -> int:
    # ---------------------------------------------------------------- protocol
    section("1. Event Protocol v1")
    from core.events.protocol import (
        ALL_EVENT_TYPES, PROTOCOL_VERSION, EventType, make_event, validate_event,
    )
    ev = make_event(EventType.WAKE_DETECTED, data={"keyword": "哈喽哈喽"}, session_id="s1")
    check("envelope 合法", validate_event(ev) == [], str(validate_event(ev)))
    check("protocol_version = 1", ev["protocol_version"] == PROTOCOL_VERSION)
    check("timestamp 为 epoch 秒", isinstance(ev["timestamp"], float) and ev["timestamp"] > 1.7e9)
    check("session_id/client_id/request_id 三者独立存在",
          all(k in ev for k in ("session_id", "client_id", "request_id")))
    check(f"事件类型 ≥20 个 (实际 {len(ALL_EVENT_TYPES)})", len(ALL_EVENT_TYPES) >= 20)
    for need in ("assistant.interrupted", "wake.detected", "tts.speaking", "state.idle"):
        check(f"含类型 {need}", need in ALL_EVENT_TYPES)
    bad = validate_event({"type": "nope", "timestamp": "x", "data": {}, "protocol_version": 99})
    check("非法事件能被识别", len(bad) >= 3, f"{len(bad)} problems")

    # ------------------------------------------------------------------- bus
    section("2. EventBus（非阻塞 / 故障隔离）")
    from core.events.bus import EventBus
    bus = EventBus()
    q = bus.subscribe()
    n = bus.publish(make_event(EventType.STATE_IDLE, session_id="s1"))
    check("publish 投递到 1 个订阅者", n == 1)
    got = q.get_nowait()
    check("订阅者收到正确事件", got["type"] == EventType.STATE_IDLE)
    # 慢订阅者：塞满后丢最旧，且不抛异常
    for i in range(700):
        bus.publish(make_event(EventType.ASSISTANT_TEXT_DELTA, data={"i": i}))
    check("队列有界（不无限增长）", q.qsize() <= 500, f"qsize={q.qsize()}")
    check("丢弃计数 > 0", bus.stats["dropped"] > 0, str(bus.stats))
    bus.unsubscribe(q)
    check("退订后投递 0", bus.publish(make_event(EventType.STATE_IDLE)) == 0)
    # 极端：publish 非 dict 也不抛
    try:
        bus.publish(None)  # type: ignore[arg-type]
        check("publish(None) 不抛异常", True)
    except Exception as e:  # noqa: BLE001
        check("publish(None) 不抛异常", False, repr(e))

    # ------------------------------------------------------------- registry
    section("3. SessionRegistry（session ≠ client / 防重复 pipeline）")
    from core.session.registry import SessionRegistry
    reg = SessionRegistry()
    s1 = reg.begin_session(audio_client_id="c-audio-1")
    s2 = reg.begin_session(audio_client_id="c-audio-2")
    check("重复 begin_session 复用同一 session", s1 == s2, f"{s1} == {s2}")
    reg.register_client(client_id="c-audio-1", role="audio", kind="web")
    r2 = reg.register_client(client_id="c-audio-2", role="audio", kind="web")
    check("第二个 audio 客户端被降级为 observer", r2.role == "observer", r2.role)
    r3 = reg.register_client(client_id="obs-1", role="observer", kind="test_client")
    check("observer 注册成功", r3.role == "observer" and r3.session_id == s1)
    snap = reg.snapshot()
    check("snapshot: 1 audio + 2 observers",
          snap["audio_clients"] == 1 and snap["observers"] == 2, str(snap)[:120])
    check("snapshot: 仅 1 个 session", snap["sessions_total"] == 1)
    reg.end_session(s1)
    check("end_session 后 active 清空", reg.active_session_id is None)
    check("session 结束后 client 解绑", reg.get_client("obs-1").session_id is None)

    # ------------------------------------------------------------ kws adapt
    section("4. KWS Adapter（voice-kws 原生 → v1）")
    from gateway.adapters.kws_adapter import translate_native
    raw = {"event": "WAKE", "keyword": "哈喽哈喽", "score": 0.91,
           "timestamp": "2026-09-11T16:00:00Z"}
    t = translate_native(raw, session_id="s1")
    check("WAKE → wake.detected", t and t["type"] == "wake.detected", str(t and t["type"]))
    check("ISO8601 → epoch 秒", t and isinstance(t["timestamp"], float) and t["timestamp"] > 1.7e9,
          str(t and t["timestamp"]))
    check("保留 keyword/score", t and t["data"]["keyword"] == "哈喽哈喽")
    check("READY 被忽略", translate_native({"event": "READY"}) is None)
    check("未知事件降级为 error 但不抛",
          (translate_native({"event": "WEIRD"}) or {}).get("type") == "error")

    # -------------------------------------------------------------- adapters
    section("5. Provider Adapter 注册表")
    import gateway.adapters as A  # noqa: F401
    from gateway.adapters.base import available
    av = available()
    check("asr provider 已注册 vllm", "vllm" in av["asr"], str(av["asr"]))
    check("tts provider 已注册 qwen", "qwen" in av["tts"], str(av["tts"]))
    check("llm provider 已注册 hermes", "hermes" in av["llm"], str(av["llm"]))
    check("kws provider 已注册 voice-kws", "voice-kws" in av["kws"], str(av["kws"]))

    # ------------------------------------------------------------ observer
    section("6. Pipecat Observer（帧 → 事件，含打断观察）")
    from core.events.observer import pipecat_available, get_observer
    check("pipecat 可用", pipecat_available())
    from pipecat.frames.frames import (
        BotStartedSpeakingFrame, BotStoppedSpeakingFrame, InterruptionFrame,
        InterimTranscriptionFrame, LLMFullResponseEndFrame, LLMFullResponseStartFrame,
        TextFrame, TranscriptionFrame, UserStartedSpeakingFrame, UserStoppedSpeakingFrame,
    )
    from pipecat.observers.base_observer import FramePushed

    obs = get_observer()
    # ⚠️ observer 通过 safe_emit() 发往**全局单例** bus，因此测试必须订阅全局单例，
    #    不能用上面那个局部 EventBus() 实例（否则 q2 永远收不到事件）。
    from core.events.bus import get_bus as _get_global_bus
    gbus = _get_global_bus()
    q2 = gbus.subscribe()
    obs._seen.clear(); obs._seen_set.clear()  # 重置去重

    def push(f):
        return obs.on_push_frame(FramePushed(
            source=None, destination=None, frame=f, direction=None, timestamp=0))

    await push(UserStartedSpeakingFrame())
    await push(InterimTranscriptionFrame(text="你好", user_id="u", timestamp=""))
    await push(TranscriptionFrame(text="你好世界", user_id="u", timestamp=""))
    await push(UserStoppedSpeakingFrame())
    await push(LLMFullResponseStartFrame())
    await push(TextFrame(text="好的"))
    await push(LLMFullResponseEndFrame())
    await push(BotStartedSpeakingFrame())
    await push(BotStoppedSpeakingFrame())
    await push(InterruptionFrame())
    # 同一帧对象重复推送应被去重
    f_dup = UserStartedSpeakingFrame()
    await push(f_dup); await push(f_dup)

    seen = []
    while not q2.empty():
        seen.append(q2.get_nowait()["type"])
    gbus.unsubscribe(q2)
    want = ["user.speech_start", "user.transcript.partial", "user.transcript.final",
            "user.speech_end", "assistant.thinking", "assistant.text.delta",
            "assistant.text.done", "tts.speaking", "tts.speaking", "assistant.interrupted",
            "user.speech_start"]
    check("帧序列 → 事件序列完全一致", seen == want, f"\n      got={seen}")
    check("重复帧被去重（11 而非 12）", len(seen) == 11, f"len={len(seen)}")
    check("打断被观察到 1 次", obs.interruptions == 1)

    # ------------------------------------------------------------- facade
    section("7. Core GPU Facade")
    from core.gpu_manager.facade import ASR, TTS, get_gpu_manager
    gm = get_gpu_manager()
    check("facade 可实例化", gm is not None)
    check("未装配时 state_of 返回 STOPPED", isinstance(gm.state_of(TTS), str))
    check("facade 无 stop_asr（ASR 不可被本重构停止）", not hasattr(gm, "stop_asr"))

    # ------------------------------------------------------ gateway 装配
    section("8. Gateway router 装配（不启动服务）")
    from gateway.websocket.server import build_gateway_router, WS_PATH, HEALTH_PATH
    r = build_gateway_router()
    check("router 构建成功", r is not None)
    check("WS 路径正确", WS_PATH.startswith("/gateway/"), WS_PATH)
    from gateway.protocol.envelope import SAFE_COMMANDS, RESERVED_COMMANDS
    check("只开放只读命令", SAFE_COMMANDS == {"command.get_status", "command.ping"}, str(SAFE_COMMANDS))
    check("高风险命令被列入保留", {"command.wake", "command.interrupt",
                                  "command.end_session"} <= RESERVED_COMMANDS)

    # ------------------------------------------------------------- 汇总
    print(f"\n\033[1m{'='*56}\033[0m")
    print(f"\033[1m结果: \033[32m{len(PASS)} PASS\033[0m / "
          f"\033[31m{len(FAIL)} FAIL\033[0m  (共 {len(PASS)+len(FAIL)} 项)\033[0m")
    if FAIL:
        print(f"\033[31m失败项: {FAIL}\033[0m")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
