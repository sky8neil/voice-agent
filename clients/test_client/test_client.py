#!/usr/bin/env python3
"""test_client —— 最小 UI 客户端（Stage 2 验收工具）。

**只做一件事**：连接 Gateway 的公开 WebSocket，把收到的事件原样打印。
它不 import 任何 core/services 内部模块，证明 UI 层与底层真正解耦。

用法:
    python3 clients/test_client/test_client.py                       # 默认 ws://127.0.0.1:8000/gateway/ws
    python3 clients/test_client/test_client.py --kind live2d
    python3 clients/test_client/test_client.py --status              # 额外发一次 command.get_status
    python3 clients/test_client/test_client.py --duration 60
    python3 clients/test_client/test_client.py --reserved            # 验证保留命令被拒绝

期望完整看到一轮对话的事件序列:
    wake.detected -> user.speech_start -> user.transcript.partial/final
    -> assistant.thinking -> assistant.text.delta -> assistant.text.done
    -> tts.speaking(start) -> tts.speaking(stop) -> state.idle
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from typing import Any

try:
    import websockets
except ImportError:  # pragma: no cover
    print("需要 websockets: /opt/voice-agent/.venv/bin/python 运行本脚本", file=sys.stderr)
    raise


# --------------------------------------------------------------- 展示
COLORS = {
    "wake.detected": "\033[1;33m",
    "user.speech_start": "\033[36m",
    "user.transcript.final": "\033[1;36m",
    "assistant.thinking": "\033[35m",
    "assistant.text.delta": "\033[35m",
    "tts.speaking": "\033[1;32m",
    "assistant.interrupted": "\033[1;31m",
    "state.idle": "\033[90m",
    "error": "\033[1;31m",
}
RESET = "\033[0m"
DIM = "\033[90m"


def _short(v: Any, n: int = 90) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return s if len(s) <= n else s[: n - 1] + "…"


def show(ev: dict[str, Any], count: int) -> None:
    t = str(ev.get("type", "?"))
    c = COLORS.get(t, "")
    ts = time.strftime("%H:%M:%S", time.localtime(ev.get("timestamp") or time.time()))
    sid = (ev.get("session_id") or "-")[:14]
    data = ev.get("data") or {}
    extra = ""
    if t == "user.transcript.final":
        extra = f"  text={_short(data.get('text'))!r}"
    elif t == "assistant.text.delta":
        extra = f"  +{_short(data.get('text'), 60)!r}"
    elif t in ("tts.starting", "tts.ready", "tts.stopped", "tts.error"):
        extra = f"  worker={data.get('worker')} {data.get('from')}->{data.get('to') or data.get('ok')}"
    elif t == "tts.speaking":
        extra = f"  {data.get('phase')}"
    elif t == "wake.detected":
        extra = f"  keyword={data.get('keyword')} source={data.get('source')}"
    elif t == "assistant.interrupted":
        extra = f"  ({data.get('mechanism')})"
    elif t.startswith("client."):
        extra = f"  id={data.get('client_id')} observers={data.get('observers_total')}"
    elif t == "state.idle":
        extra = f"  {data}"
    print(f"{c}[{count:3d}] {ts} {t:<26}{RESET}{extra}", flush=True)


# --------------------------------------------------------------- 主流程
async def run(args: argparse.Namespace) -> int:
    qs = f"?kind={args.kind}&role=observer"
    url = args.url + qs
    print(f"{DIM}连接 {url}{RESET}", flush=True)
    got: dict[str, int] = {}
    seq_seen: list[int] = []
    n = 0
    t0 = time.time()

    async with websockets.connect(url, open_timeout=10) as ws:
        if args.status:
            await ws.send(json.dumps({"type": "command.get_status", "request_id": "req-status-1"}))
        if args.reserved:
            await ws.send(json.dumps({"type": "command.interrupt", "request_id": "req-bad-1"}))

        async def auto_ping() -> None:
            while True:
                await asyncio.sleep(15)
                try:
                    await ws.send(json.dumps({"type": "command.ping", "request_id": "req-ping"}))
                except Exception:  # noqa: BLE001
                    return

        ping_task = asyncio.create_task(auto_ping())
        try:
            while True:
                if args.duration and (time.time() - t0) > args.duration:
                    print(f"{DIM}达到 --duration {args.duration}s，退出{RESET}")
                    break
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                ev = json.loads(raw)
                t = str(ev.get("type"))
                got[t] = got.get(t, 0) + 1
                if ev.get("seq"):
                    seq_seen.append(ev["seq"])
                n += 1
                if t == "command.reply":
                    print(f"{DIM}[{n:3d}] command.reply ok={ev['data'].get('ok')} "
                          f"err={ev['data'].get('error')} {_short(ev['data'].get('data'), 200)}{RESET}")
                elif t == "system.ready":
                    show(ev, n)
                    caps = ev["data"].get("capabilities", {})
                    print(f"{DIM}      capabilities: commands={caps.get('commands')} "
                          f"reserved={caps.get('reserved_commands')}{RESET}")
                else:
                    show(ev, n)
        except websockets.ConnectionClosed:
            print(f"{DIM}连接关闭{RESET}")
        finally:
            ping_task.cancel()

    print(f"\n{DIM}── 汇总: 共 {n} 条事件, 用时 {time.time()-t0:.1f}s ──{RESET}")
    for k in sorted(got, key=lambda x: -got[x]):
        print(f"{DIM}   {got[k]:3d} × {k}{RESET}")
    if seq_seen and len(seq_seen) > 1:
        gaps = (max(seq_seen) - min(seq_seen) + 1) - len(set(seq_seen))
        print(f"{DIM}   seq 区间 {min(seq_seen)}..{max(seq_seen)}, 丢失 {gaps}{RESET}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Voice Agent Gateway 测试客户端（只读观察者）")
    p.add_argument("--url", default="ws://127.0.0.1:8000/gateway/ws")
    p.add_argument("--kind", default="test_client")
    p.add_argument("--duration", type=float, default=0, help="秒；0=一直运行")
    p.add_argument("--status", action="store_true", help="连接后请求一次状态")
    p.add_argument("--reserved", action="store_true", help="测试保留命令被拒绝")
    args = p.parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
