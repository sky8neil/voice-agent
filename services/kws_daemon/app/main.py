#!/usr/bin/env python3
"""
voice-kws daemon — 独立 CPU 唤醒词 (KWS) 服务 · 方案 3 第一阶段

入口:
  GET  /health                 健康检查
  GET  /status                 运行状态
  POST /trigger/wake           外部触发 (PTT / 快捷键 / Stream Deck / iPhone / 网页按钮)
  POST /trigger/sleep          生成 SLEEP_REQUEST 事件 (本轮不控制任何现有服务)
  WS   /ws/audio               音频输入 (PCM s16le / mono / 16kHz), 每连接独立 KWS stream
  WS   /ws/events              事件订阅 (WAKE / SLEEP_REQUEST ...)

CPU ONLY: provider 固定 cpu, 不使用 CUDA, 不占用 NVIDIA P4 显存。
本服务与 Qwen3-ASR / Pipecat / 本地 TTS / voice-agent 完全解耦。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import logging.handlers
import os
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import sherpa_onnx
import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import __version__
from app.event_bus import EventBus
from app.kws_engine import KwsEngine, ModelNotLoadable
from app.settings import load_settings
from app.wake_gate import GateDecision, WakeGate

DEFAULT_CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "config", "config.yaml")

log = logging.getLogger("voice-kws")

ACCEPTED_FORMATS = {"pcm_s16le", "s16le", "pcm16", "s16", "pcm_signed_16_le"}


# ----------------------------------------------------------------------
def setup_logging(s) -> None:
    os.makedirs(os.path.dirname(s.log_file), exist_ok=True)
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s [%(name)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(getattr(logging, s.log_level, logging.INFO))
    root.handlers.clear()

    fh = logging.handlers.RotatingFileHandler(
        s.log_file, maxBytes=s.log_max_bytes, backupCount=s.log_backup_count, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)

    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


# ----------------------------------------------------------------------
class VoiceKws:
    def __init__(self, settings) -> None:
        self.s = settings
        self.started_at = time.time()
        self.bus = EventBus()
        self.engine = KwsEngine(settings)
        self.gate = WakeGate(settings)
        self.audio_clients = 0
        self.total_wake_count = 0
        self.last_wake_time: str | None = None
        self.last_wake_source: str | None = None

    # ---- 事件构造 (KWS 与 PTT 走同一条通道, 只有 source 不同) ----
    async def emit_wake(self, source: str, keyword: str, score=None, extra: dict | None = None):
        ev = {
            "event": "WAKE",
            "source": source,                     # kws | ptt
            "keyword": keyword,
            "timestamp": now_iso(),
            # sherpa-onnx KeywordSpotter 的 Python API 不返回置信度 -> 不伪造, 固定 null
            "confidence_or_score": score if score is not None else None,
        }
        if extra:
            ev.update(extra)
        self.total_wake_count += 1
        self.last_wake_time = ev["timestamp"]
        self.last_wake_source = source
        await self.bus.publish(ev)
        return ev

    async def emit_simple(self, event: str, source: str, extra: dict | None = None):
        ev = {"event": event, "source": source, "timestamp": now_iso()}
        if extra:
            ev.update(extra)
        await self.bus.publish(ev)
        return ev

    # ---- 门控判定 -> 事件 (KWS 路径的唯一出口) ----
    async def publish_decision(self, d: GateDecision, peer: str, frame: int | None) -> None:
        """WakeGate 判定落地:
             passed  -> 发 WAKE (仅此一种情况会唤醒)
             armed   -> 未达次数, 只发 WAKE_ARMED (可关), 供前端提示"请再说一次"
             其它    -> 只记日志
        """
        common = {"client": peer, "hits_in_window": d.hits_in_window,
                  "hit_span_seconds": round(d.span_seconds, 3)}
        # 门控关闭时不打印 "hits=1/2" —— 会被误读成"没凑够 2 次却唤醒了"
        gate_txt = (f"hits={d.hits_in_window}/{self.gate.require_hits} span={d.span_seconds:.3f}s"
                    if self.gate.enabled else "gate=off")
        if d.passed:
            if frame is None:
                log.info("WAKE detected (flush): keyword=%s source=kws client=%s %s",
                         d.keyword, peer, gate_txt)
            else:
                log.info("WAKE detected: keyword=%s source=kws client=%s frame=%d %s",
                         d.keyword, peer, frame, gate_txt)
            await self.emit_wake(source="kws", keyword=d.keyword,
                                 extra={**common, "detected_token": d.keyword})
        elif d.reason == "armed":
            log.info("WAKE armed (%d/%d): keyword=%s source=kws client=%s frame=%s "
                     "expires_in=%.2fs — 单次命中不唤醒",
                     d.hits_in_window, self.gate.require_hits, d.keyword, peer, frame,
                     max(0.0, self.gate.window - d.span_seconds))
            if self.s.gate_emit_armed_event:
                await self.emit_simple("WAKE_ARMED", source="kws",
                                       extra={**common, "keyword": d.keyword,
                                              "need_more": d.need_more,
                                              "expires_in_seconds": round(
                                                  max(0.0, self.gate.window - d.span_seconds), 3)})
        else:
            log.info("gate dropped hit: keyword=%s reason=%s client=%s frame=%s",
                     d.keyword, d.reason, peer, frame)


vk: VoiceKws | None = None


# ----------------------------------------------------------------------
def build_app(settings) -> FastAPI:
    global vk

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        global vk
        vk = VoiceKws(settings)
        vk.engine.load()
        log.info("=" * 66)
        log.info("voice-kws started | bind=%s:%d | keyword=%s | provider=%s",
                 settings.bind_host, settings.port, settings.keyword, settings.provider)
        log.info("sherpa-onnx %s | state_machine.enabled=%s (active_idle=%ss warm_idle=%ss)",
                 sherpa_onnx.__version__, settings.state_machine_enabled,
                 settings.active_idle_seconds, settings.warm_idle_seconds)
        log.info("=" * 66)
        yield
        log.info("voice-kws shutting down")

    app = FastAPI(title="voice-kws", version=__version__, lifespan=lifespan)

    # ---------------- /health ----------------
    @app.get("/health")
    async def health():
        return {
            "status": "ok",
            "service": "voice-kws",
            "version": __version__,
            "sherpa_onnx_version": sherpa_onnx.__version__,
            "model_loaded": vk.engine.spotter is not None,
            "provider": vk.engine.provider,
            "keyword": settings.keyword,
            "uptime_seconds": round(time.time() - vk.started_at, 3),
            "wake_gate_enabled": settings.gate_enabled,
        }

    # ---------------- /status ----------------
    @app.get("/status")
    async def status():
        return {
            "state": "KWS_ONLY",       # 第一阶段: 无状态机, KWS 常驻
            "keyword": settings.keyword,
            "connected_audio_clients": vk.audio_clients,
            "connected_event_clients": vk.bus.subscriber_count,
            "total_wake_count": vk.total_wake_count,
            "last_wake_time": vk.last_wake_time,
            "last_wake_source": vk.last_wake_source,
            "model": settings.model_name,
            "model_files": vk.engine.model_files,
            "provider": vk.engine.provider,
            "precision": vk.engine.precision,
            "chunk_size": vk.engine.chunk_size,
            "cpu_threads": settings.num_threads,
            "sample_rate": settings.sample_rate,
            "uptime_seconds": round(time.time() - vk.started_at, 3),
            "wake_gate": vk.gate.describe(),
            "state_machine_reserved": {
                "enabled": settings.state_machine_enabled,
                "active_idle_seconds": settings.active_idle_seconds,
                "warm_idle_seconds": settings.warm_idle_seconds,
            },
        }

    # ---------------- /trigger/wake ----------------
    @app.post("/trigger/wake")
    async def trigger_wake(request: Request):
        source = request.query_params.get("source", "ptt")
        keyword = request.query_params.get("keyword", settings.keyword)
        try:
            body = await request.json()
            if isinstance(body, dict):
                source = body.get("source", source)
                keyword = body.get("keyword", keyword)
        except Exception:
            pass
        log.info("PTT trigger: POST /trigger/wake source=%s keyword=%s", source, keyword)
        ev = await vk.emit_wake(source=source, keyword=keyword)
        return JSONResponse(ev)

    # ---------------- /trigger/sleep ----------------
    @app.post("/trigger/sleep")
    async def trigger_sleep(request: Request):
        source = request.query_params.get("source", "ptt")
        log.info("SLEEP_REQUEST trigger: source=%s (仅生成事件, 不停止任何现有服务)", source)
        ev = await vk.emit_simple("SLEEP_REQUEST", source=source,
                                  extra={"note": "phase1: event only, no service control"})
        return JSONResponse(ev)

    # ---------------- /ws/events ----------------
    @app.websocket("/ws/events")
    async def ws_events(ws: WebSocket):
        await ws.accept()
        q = await vk.bus.subscribe()
        try:
            await ws.send_json({"event": "HELLO", "service": "voice-kws",
                                "version": __version__, "keyword": settings.keyword,
                                "timestamp": now_iso()})

            async def pump():
                while True:
                    ev = await q.get()
                    await ws.send_json(ev)

            pump_task = asyncio.create_task(pump())
            try:
                while True:
                    # 只用于感知客户端断开; 收到内容不解释
                    await ws.receive_text()
            except WebSocketDisconnect:
                pass
            finally:
                pump_task.cancel()
        except Exception as e:                                  # noqa: BLE001
            log.warning("event ws error: %s", e)
        finally:
            await vk.bus.unsubscribe(q)
            try:
                await ws.close()
            except Exception:
                pass

    # ---------------- /ws/audio ----------------
    @app.websocket("/ws/audio")
    async def ws_audio(ws: WebSocket):
        await ws.accept()
        peer = f"{ws.client.host}:{ws.client.port}" if ws.client else "?"
        vk.audio_clients += 1
        log.info("audio client connected: %s (total=%d)", peer, vk.audio_clients)

        stream = None
        got_hello = False
        src = {"sample_rate": settings.sample_rate,
               "channels": settings.channels,
               "sample_format": settings.sample_format}
        frames = 0
        bytes_in = 0
        try:
            while True:
                msg = await ws.receive()
                mtype = msg.get("type")
                if mtype == "websocket.disconnect":
                    break

                # ---- 文本: hello / 元数据 ----
                if msg.get("text") is not None:
                    raw = msg["text"]
                    try:
                        meta = json.loads(raw)
                    except Exception:
                        await ws.send_json({"event": "ERROR", "code": "BAD_JSON",
                                            "message": "text frames must be JSON metadata",
                                            "received": raw[:120], "timestamp": now_iso()})
                        log.warning("bad audio metadata from %s: %r", peer, raw[:120])
                        continue

                    if not isinstance(meta, dict):
                        await ws.send_json({"event": "ERROR", "code": "BAD_METADATA",
                                            "message": "metadata must be a JSON object",
                                            "timestamp": now_iso()})
                        continue

                    req_sr = int(meta.get("sample_rate", settings.sample_rate))
                    req_ch = int(meta.get("channels", settings.channels))
                    req_fmt = str(meta.get("sample_format", settings.sample_format)).lower()

                    errs = []
                    if req_sr != settings.sample_rate:
                        errs.append({"field": "sample_rate", "got": req_sr,
                                     "expected": settings.sample_rate,
                                     "hint": "phase1 不做重采样, 请客户端转成 16000Hz"})
                    if req_ch != settings.channels:
                        errs.append({"field": "channels", "got": req_ch,
                                     "expected": settings.channels})
                    if req_fmt not in ACCEPTED_FORMATS:
                        errs.append({"field": "sample_format", "got": req_fmt,
                                     "expected": settings.sample_format})
                    if errs:
                        await ws.send_json({"event": "ERROR", "code": "UNSUPPORTED_AUDIO_FORMAT",
                                            "errors": errs, "timestamp": now_iso()})
                        log.warning("unsupported audio format from %s: %s", peer, errs)
                        await ws.close(code=1003)
                        return

                    if stream is None:
                        stream = vk.engine.new_stream()
                    got_hello = True
                    await ws.send_json({"event": "READY", "sample_rate": req_sr,
                                        "channels": req_ch, "sample_format": settings.sample_format,
                                        "keyword": settings.keyword, "timestamp": now_iso()})
                    log.info("audio client %s handshake ok: sr=%d ch=%d fmt=%s",
                             peer, req_sr, req_ch, req_fmt)
                    continue

                # ---- 二进制: PCM ----
                data = msg.get("bytes")
                if data is None:
                    continue
                if stream is None:
                    stream = vk.engine.new_stream()
                    log.info("audio client %s: no hello, using defaults sr=%d ch=%d fmt=%s",
                             peer, settings.sample_rate, settings.channels, settings.sample_format)
                if len(data) % 2 != 0:
                    await ws.send_json({"event": "ERROR", "code": "BAD_PCM_FRAME",
                                        "message": f"PCM s16le frame must have even length, got {len(data)}",
                                        "timestamp": now_iso()})
                    log.warning("odd-length PCM frame from %s: %d bytes", peer, len(data))
                    continue

                frames += 1
                bytes_in += len(data)
                hits = await vk.engine.feed_async(stream, data)
                # 唤醒门控: 单次命中不唤醒, 窗口内连续 N 次才放行 (见 app/wake_gate.py)
                for decision in vk.gate.feed(peer, hits):
                    await vk.publish_decision(decision, peer, frames)

        except WebSocketDisconnect:
            pass
        except Exception as e:                                  # noqa: BLE001
            log.exception("audio ws error for %s: %s", peer, e)
        finally:
            if stream is not None:
                try:
                    hits = await vk.engine.flush_async(stream)
                    for decision in vk.gate.feed(peer, hits):
                        await vk.publish_decision(decision, peer, None)
                except Exception as e:                            # noqa: BLE001
                    log.debug("flush on disconnect failed: %s", e)
            vk.gate.drop(peer)
            vk.audio_clients -= 1
            log.info("audio client disconnected: %s (frames=%d bytes=%d, total=%d)",
                     peer, frames, bytes_in, vk.audio_clients)
            try:
                await ws.close()
            except Exception:
                pass

    return app


# ----------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser(description="voice-kws — CPU-only keyword spotting daemon")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    args = ap.parse_args()

    settings = load_settings(args.config)
    setup_logging(settings)

    log.info("voice-kws %s | config=%s", __version__, settings.config_path)
    app = build_app(settings)

    config = uvicorn.Config(app, host=settings.bind_host, port=settings.port,
                            log_level=settings.log_level.lower(), access_log=False,
                            ws_ping_interval=20, ws_ping_timeout=20)
    server = uvicorn.Server(config)
    server.run()


if __name__ == "__main__":
    main()
