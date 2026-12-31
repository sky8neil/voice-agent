#!/usr/bin/env python
"""SPEC-hermes-backend 第 3.5 节：处理器级集成自测。

用法（在 /opt/voice-agent 下）：
    .venv/bin/python tools/test_hermes_backend.py

覆盖：
  1) 假 key / 不可达：客户端抛 HermesChatAgentError，处理器**不崩**，
     仍发出 LLMFullResponseStartFrame / LLMFullResponseEndFrame，且不产出文本。
  2) 真实 key（仅从**进程环境** HERMES_API_KEY 读，绝不读 .env）：
     跑三轮多轮记忆，断言第三轮回复含「健身」。无 key → 打印 SKIP。
  3) 测试用独立 session id（voice_selftest_<ts>），测完打印供人工核对 state.db。
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipecat.frames.frames import (  # noqa: E402
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext  # noqa: E402
from pipecat.processors.frame_processor import FrameDirection  # noqa: E402

from core.controller.processors.hermes_agent import HermesChatAgentProcessor  # noqa: E402
from core.session.hermes_session_map import HermesSessionMap  # noqa: E402
from gateway.adapters.hermes_chat_agent import (  # noqa: E402
    HermesChatAgentClient,
    HermesChatAgentError,
)

FAILURES: list[str] = []


class RecordingProcessor(HermesChatAgentProcessor):
    """记录本处理器向下游推送的帧（standalone，无需跑完整 pipeline）。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.frames: list = []

    async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
        self.frames.append(frame)


def _ok(name: str, cond: bool, detail: str = "") -> None:
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILURES.append(name)


async def _run_round(proc: RecordingProcessor, text: str):
    proc.frames.clear()
    ctx = LLMContext()
    ctx.add_message({"role": "user", "content": text})
    await proc.process_frame(
        LLMContextFrame(context=ctx), FrameDirection.DOWNSTREAM
    )
    task = getattr(proc, "_task", None)
    if task is not None:
        try:
            await task
        except Exception as e:  # noqa: BLE001
            print(f"  (task ended with {type(e).__name__})")
    reply = "".join(f.text for f in proc.frames if isinstance(f, LLMTextFrame))
    started = any(isinstance(f, LLMFullResponseStartFrame) for f in proc.frames)
    ended = any(isinstance(f, LLMFullResponseEndFrame) for f in proc.frames)
    return reply, started, ended


# --------------------------------------------------------------- 1) 假 key
async def test_fake_key() -> None:
    print("\n=== [1] 假 key / 不可达：客户端抛错 + 处理器不崩 ===")
    tmp = tempfile.mkdtemp(prefix="hermes_selftest_")
    smap = HermesSessionMap(os.path.join(tmp, "map.json"), strategy="per_connection")

    # 假 key + 不可达端口 → 确定性触发连接错误（与 401 同属 HermesChatAgentError）
    client = HermesChatAgentClient(
        base_url="http://127.0.0.1:59999",
        api_key="fake-key-for-selftest",
        timeout=3.0,
    )

    raised = False
    try:
        async for _ in client.stream_chat("你好", "voice_selftest_fake"):
            pass
    except HermesChatAgentError as e:
        raised = True
        print(f"  stream_chat raised HermesChatAgentError: {e}")
    except Exception as e:  # noqa: BLE001
        print(f"  stream_chat raised unexpected {type(e).__name__}: {e}")
    _ok("client.stream_chat raises HermesChatAgentError", raised)

    ok, summary = await client.health()
    _ok("client.health returns (False, dict) without raising", ok is False and isinstance(summary, dict),
        f"summary={summary}")

    proc = RecordingProcessor(client, smap, stream=True, name="HermesSelftest")
    proc.voice_session_id = "voice_selftest_fake"
    reply, started, ended = await _run_round(proc, "你好")
    _ok("processor emits LLMFullResponseStartFrame", started)
    _ok("processor emits LLMFullResponseEndFrame", ended)
    _ok("processor emits no text on failure", reply == "", f"reply={reply!r}")


# --------------------------------------------------------------- 2) 真实 key
async def test_real_key() -> None:
    print("\n=== [2] 真实 key：三轮多轮记忆 ===")
    api_key = os.environ.get("HERMES_API_KEY", "").strip()
    if not api_key:
        print("SKIP: 进程环境未设置 HERMES_API_KEY（不读 .env）")
        return

    from core.config import loader as cfg  # noqa: WPS433

    base_url = cfg.get("llm.hermes.base_url", "http://127.0.0.1:8642")
    agent = cfg.get("llm.hermes.agent", "chat")
    user = cfg.get("llm.hermes.user", "sky")
    timeout = float(cfg.get("llm.hermes.timeout", 120))

    ts = int(time.time())
    voice_session_id = f"voice_selftest_{ts}"
    session_id = voice_session_id
    print(f"SELFTEST_SESSION_ID={session_id}")

    tmp = tempfile.mkdtemp(prefix="hermes_selftest_real_")
    smap = HermesSessionMap(
        os.path.join(tmp, "map.json"), strategy="per_connection", identity=user
    )
    # 固定为测试 session id（避免每轮新建）
    smap.set(voice_session_id, session_id)

    client = HermesChatAgentClient(
        base_url=base_url, api_key=api_key, agent=agent, user=user, timeout=timeout
    )
    proc = RecordingProcessor(client, smap, stream=True, name="HermesSelftestReal")
    proc.voice_session_id = voice_session_id

    turns = [
        "你好，你是谁？",
        "我刚才说我今天准备去健身。",
        "我刚才准备去干什么？",
    ]
    replies = []
    for i, text in enumerate(turns, 1):
        print(f"  [round {i}] user: {text}")
        reply, started, ended = await _run_round(proc, text)
        print(f"  [round {i}] assistant: {reply!r}")
        _ok(f"round {i} response non-empty", bool(reply.strip()))
        _ok(f"round {i} start+end frames present", started and ended)
        replies.append(reply)

    third = replies[2] if len(replies) > 2 else ""
    _ok("round 3 reply contains 健身", "健身" in third, f"round3={third!r}")
    print(f"(人工核对 Hermes state.db 的 session id: {session_id})")


def main() -> int:
    asyncio.run(test_fake_key())
    asyncio.run(test_real_key())
    print("\n===== RESULT =====")
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}): " + ", ".join(FAILURES))
        return 1
    print("ALL PASS (real-key portion may be SKIP)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
