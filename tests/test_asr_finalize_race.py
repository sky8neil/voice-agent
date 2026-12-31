#!/usr/bin/env python3
"""
Stage3 — ASR finalize 竞态 regression test (可重复, 不依赖真人/真实网络)

背景（实测确认的协议事实）:
  vLLM Qwen3-ASR realtime 只在客户端发送 `commit {final:true}` 之后
  才回 `transcription.delta` + `transcription.done`，且有 ~250ms 解码延迟。
  => 「上一段的 done」会迟到，落在「下一段已经 VAD START 之后」。

本测试直接驱动服务的内部事件入口，构造各种事件顺序，断言:
  * 每个 segment 恰好 1 次 final commit (exactly-once)
  * segment 内全部音频都被 append 给 ASR (不丢尾段)

用法:
  python -m pytest test_asr_finalize_race.py -v
  python test_asr_finalize_race.py            # 直接跑, 打印表格
  环境变量 ASR_MODULE=_orig_qwen_realtime_stt  # 对旧版跑 A/B
"""
from __future__ import annotations

import asyncio
import importlib
import os
import sys
from dataclasses import dataclass, field

sys.path.insert(0, "/opt/voice-agent")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MODULE = os.environ.get("ASR_MODULE", "qwen_realtime_stt")
CHUNK = b"\x00\x01" * 1600  # 100ms @16k mono s16


class FakeWS:
    """记录客户端发出的所有消息"""

    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, raw):
        import json
        self.sent.append(json.loads(raw))

    def commits(self, final=None):
        out = [m for m in self.sent if m.get("type") == "input_audio_buffer.commit"]
        if final is True:
            return [m for m in out if m.get("final") is True]
        if final is False:
            return [m for m in out if m.get("final") is not True]
        return out

    def appended_bytes(self) -> int:
        import base64
        n = 0
        for m in self.sent:
            if m.get("type") == "input_audio_buffer.append":
                n += len(base64.b64decode(m["audio"]))
        return n


@dataclass
class Result:
    case: str
    seq: list = field(default_factory=list)
    expect_final_commits: int = 0
    actual_final_commits: int = 0
    expect_appended_bytes: int = 0
    actual_appended_bytes: int = 0
    expect_transcriptions: int = 0
    actual_transcriptions: int = 0
    ok: bool = False
    note: str = ""


def make_service():
    mod = importlib.import_module(MODULE)
    svc = mod.QwenRealtimeSTTService(url="ws://127.0.0.1:1/v1/realtime")
    ws = FakeWS()
    svc._websocket = ws
    svc._connected = True
    # 收集推送到 pipeline 的帧
    svc.emitted = []

    async def _push(frame, direction=None):
        svc.emitted.append(frame)

    svc.push_frame = _push  # type: ignore
    return svc, ws


async def feed(svc, n=5):
    for _ in range(n):
        async for _f in svc.run_stt(CHUNK):
            pass


def done_event(text):
    return {"type": "transcription.done", "text": text,
            "usage": {"total_tokens": 1}}


async def on_done(svc, ev):
    """走与 _receive_messages 相同的处理路径"""
    h = getattr(svc, "_handle_transcription_done", None)
    if h is not None:
        await h(ev)
        return
    # 旧版: 内联在 _receive_messages 里的逻辑
    text = ev.get("text", "")
    if text:
        from pipecat.frames.frames import TranscriptionFrame
        from pipecat.utils.time import time_now_iso8601
        await svc.push_frame(TranscriptionFrame(
            text=text, user_id="u", timestamp=time_now_iso8601(),
            language=None, result=ev))
    svc._utterance_started = False


async def vad_start(svc):
    if hasattr(svc, "_on_vad_start"):
        await svc._on_vad_start()
    else:
        svc._utterance_started = False
        await svc._start_utterance()


async def vad_stop(svc):
    if hasattr(svc, "_on_vad_stop"):
        await svc._on_vad_stop()
    else:
        await svc._finalize_utterance()


async def expire_pending(svc):
    """把 PENDING 超时保护向前推进 (不 sleep)。"""
    if hasattr(svc, "_pending_since"):
        svc._pending_since -= 10.0
    if hasattr(svc, "_maybe_expire_pending"):
        await svc._maybe_expire_pending()


# --------------------------------------------------------------- 用例
async def run_all() -> list[Result]:
    R: list[Result] = []

    # Case 1: 正常 — done 在 VAD STOP 之后 (服务器需 final commit 才回 done)
    svc, ws = make_service()
    await vad_start(svc); await feed(svc, 5)
    await vad_stop(svc)
    await on_done(svc, done_event("你好"))
    R.append(Result("Case1 done-after-vad_stop", expect_final_commits=1,
                    actual_final_commits=len(ws.commits(final=True)),
                    expect_appended_bytes=5 * len(CHUNK),
                    actual_appended_bytes=ws.appended_bytes(),
                    expect_transcriptions=1, actual_transcriptions=len(svc.emitted)))

    # Case 2: 竞态核心 — 上一段的 done 迟到, 落在下一段 VAD START 之后
    #   segA: start -> audio -> stop -> final commit
    #   segB: VAD START (A 的 done 未回 -> 音频暂存) -> A 的 done 到达
    #         -> 补开 segB 并补发暂存音频 -> 继续 audio -> stop -> final commit
    svc, ws = make_service()
    await vad_start(svc); await feed(svc, 3); await vad_stop(svc)
    base = len(ws.commits(final=True))
    await vad_start(svc)                       # segB: A 的 done 未回 -> PENDING
    await feed(svc, 4)                         # segB 音频 (暂存)
    await on_done(svc, done_event("小酒馆。"))  # segA 的 done 到达 -> 补开 segB
    await feed(svc, 5)                         # segB 继续音频
    await vad_stop(svc)                        # segB 的 VAD STOP -> final commit
    R.append(Result("Case2 late-done-serialized",
                    expect_final_commits=base + 1,
                    actual_final_commits=len(ws.commits(final=True)),
                    expect_appended_bytes=12 * len(CHUNK),
                    actual_appended_bytes=ws.appended_bytes(),
                    expect_transcriptions=1, actual_transcriptions=len(svc.emitted)))

    # Case 3: VAD START -> VAD STOP, 服务器始终不回 done
    svc, ws = make_service()
    await vad_start(svc); await feed(svc, 4); await vad_stop(svc)
    R.append(Result("Case3 no-done", expect_final_commits=1,
                    actual_final_commits=len(ws.commits(final=True)),
                    expect_appended_bytes=4 * len(CHUNK),
                    actual_appended_bytes=ws.appended_bytes(),
                    expect_transcriptions=0, actual_transcriptions=len(svc.emitted)))

    # Case 4: done 重复到达
    svc, ws = make_service()
    await vad_start(svc); await feed(svc, 3); await vad_stop(svc)
    await on_done(svc, done_event("你好"))
    await on_done(svc, done_event("你好"))
    R.append(Result("Case4 duplicate-done", expect_final_commits=1,
                    actual_final_commits=len(ws.commits(final=True)),
                    expect_appended_bytes=3 * len(CHUNK),
                    actual_appended_bytes=ws.appended_bytes(),
                    expect_transcriptions=1, actual_transcriptions=len(svc.emitted)))

    # Case 5: VAD STOP 重复到达
    svc, ws = make_service()
    await vad_start(svc); await feed(svc, 3)
    await vad_stop(svc); await vad_stop(svc)
    await on_done(svc, done_event("你好"))
    R.append(Result("Case5 duplicate-vad_stop", expect_final_commits=1,
                    actual_final_commits=len(ws.commits(final=True)),
                    expect_appended_bytes=3 * len(CHUNK),
                    actual_appended_bytes=ws.appended_bytes(),
                    expect_transcriptions=1, actual_transcriptions=len(svc.emitted)))

    # Case 6: 极短语音 (1 chunk)
    svc, ws = make_service()
    await vad_start(svc); await feed(svc, 1); await vad_stop(svc)
    await on_done(svc, done_event("好"))
    R.append(Result("Case6 very-short", expect_final_commits=1,
                    actual_final_commits=len(ws.commits(final=True)),
                    expect_appended_bytes=1 * len(CHUNK),
                    actual_appended_bytes=ws.appended_bytes(),
                    expect_transcriptions=1, actual_transcriptions=len(svc.emitted)))

    # Case 7: 长句 + 中间停顿 (真实协议下: 停顿 -> VAD STOP -> final commit -> done,
    #                              然后 VAD START -> 新段)
    svc, ws = make_service()
    await vad_start(svc); await feed(svc, 10)
    await vad_stop(svc)
    await on_done(svc, done_event("前半句"))
    await vad_start(svc); await feed(svc, 10)
    await vad_stop(svc)
    await on_done(svc, done_event("后半句"))
    R.append(Result("Case7 long-with-pause(2 segments)", expect_final_commits=2,
                    actual_final_commits=len(ws.commits(final=True)),
                    expect_appended_bytes=20 * len(CHUNK),
                    actual_appended_bytes=ws.appended_bytes(),
                    expect_transcriptions=2, actual_transcriptions=len(svc.emitted)))

    # Case 7b: 服务器在【没有对应 final commit】时发来 done (防御性: 文本不能丢)
    svc, ws = make_service()
    await vad_start(svc); await feed(svc, 5)
    await on_done(svc, done_event("未预期的转写"))
    await vad_stop(svc)
    R.append(Result("Case7b unsolicited-done-not-dropped", expect_final_commits=1,
                    actual_final_commits=len(ws.commits(final=True)),
                    expect_appended_bytes=5 * len(CHUNK),
                    actual_appended_bytes=ws.appended_bytes(),
                    expect_transcriptions=1, actual_transcriptions=len(svc.emitted)))

    # Case 9: 连续两句话, 间隔很短 (segB 在 segA 的 done 之前就开始)
    svc, ws = make_service()
    await vad_start(svc); await feed(svc, 3); await vad_stop(svc)
    await vad_start(svc); await feed(svc, 3); await vad_stop(svc)
    await on_done(svc, done_event("A"))
    await on_done(svc, done_event("B"))
    R.append(Result("Case9 rapid-two-utterances", expect_final_commits=2,
                    actual_final_commits=len(ws.commits(final=True)),
                    expect_appended_bytes=6 * len(CHUNK),
                    actual_appended_bytes=ws.appended_bytes(),
                    expect_transcriptions=2, actual_transcriptions=len(svc.emitted)))

    # Case 11: done 永不返回 -> PENDING 超时保护必须开段并收尾 (不死锁)
    svc, ws = make_service()
    await vad_start(svc); await feed(svc, 2); await vad_stop(svc)   # segA 等 done
    await vad_start(svc)                        # segB -> PENDING
    await feed(svc, 3)                          # 暂存
    await expire_pending(svc)                   # 强制超时 -> 补开 segB
    await vad_stop(svc)                         # segB 收尾
    R.append(Result("Case11 pending-timeout-no-deadlock",
                    expect_final_commits=2,
                    actual_final_commits=len(ws.commits(final=True)),
                    expect_appended_bytes=5 * len(CHUNK),
                    actual_appended_bytes=ws.appended_bytes(),
                    expect_transcriptions=0, actual_transcriptions=len(svc.emitted)))

    # Case 10: ASR 连接中途异常 -> 重连后新 utterance 必须正常工作 (不死锁)
    svc, ws = make_service()
    await vad_start(svc); await feed(svc, 2)
    svc._connected = False          # 模拟断线
    await feed(svc, 2)
    await vad_stop(svc)             # 断线中, 无法发送 commit (也不应抛异常)
    # 重连: 新 ws
    ws2 = FakeWS()
    svc._websocket = ws2
    svc._connected = True
    await vad_start(svc); await feed(svc, 3); await vad_stop(svc)
    await on_done(svc, done_event("恢复后"))
    R.append(Result("Case10 disconnect-then-recover",
                    expect_final_commits=1,
                    actual_final_commits=len(ws2.commits(final=True)),
                    expect_appended_bytes=3 * len(CHUNK),
                    actual_appended_bytes=ws2.appended_bytes(),
                    expect_transcriptions=1, actual_transcriptions=len(svc.emitted)))

    for r in R:
        r.ok = (r.actual_final_commits == r.expect_final_commits
                and r.actual_appended_bytes == r.expect_appended_bytes
                and r.actual_transcriptions == r.expect_transcriptions)
    return R


def main():
    print(f"=== ASR finalize 竞态 regression (module={MODULE}) ===")
    res = asyncio.run(run_all())
    print(f"{'Case':<34} {'final':>10} {'bytes':>16} {'trans':>10}  Result")
    for r in res:
        f = f"{r.actual_final_commits}/{r.expect_final_commits}"
        b = f"{r.actual_appended_bytes}/{r.expect_appended_bytes}"
        t = f"{r.actual_transcriptions}/{r.expect_transcriptions}"
        print(f"{r.case:<34} {f:>10} {b:>16} {t:>10}  {'PASS' if r.ok else 'FAIL'}")
    npass = sum(1 for r in res if r.ok)
    print(f"\n{npass}/{len(res)} PASS   (module={MODULE})")
    return 0 if npass == len(res) else 1


if __name__ == "__main__":
    sys.exit(main())
