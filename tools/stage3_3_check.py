#!/usr/bin/env python3
"""Stage 3.3 离线自检 —— TTS 就绪探针「零生成」验证（不碰生产）。

方法：在本地起一个 stub HTTP 服务模拟 tts-server，记录**每一个**收到的请求
（方法 / 路径 / 是否有 body），然后调用 supervisor 的 _probe_deep / probe：
  · health_ready 模式：只允许 GET /health + GET /v1/models；**任何 POST 即失败**
  · tts_speech 模式（旧）：必须自动降级为 health_ready，且仍然零 POST
  · 三级判定：process_alive / port_ready / health_ready 必须都出现
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.gpu_manager.supervisor import (  # noqa: E402
    GpuWorkerSupervisor, WorkerSpec, STOPPED, READY)

REQS: list[dict] = []
PASS = FAIL = 0


def check(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {label}")
    else:
        FAIL += 1
        print(f"  ❌ {label}")


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):  # 静音
        pass

    def _rec(self, body: bool) -> None:
        REQS.append({"method": self.command, "path": self.path, "body": body})

    def do_GET(self):  # noqa: N802
        self._rec(False)
        if self.path == "/health":
            payload = {"status": "ok"}
        elif self.path == "/v1/models":
            payload = {"object": "list", "data": [
                {"id": "qwen3-tts-0.6b-customvoice-q8", "object": "model"}]}
        else:
            self.send_response(404)
            self.end_headers()
            return
        b = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):  # noqa: N802
        self._rec(True)          # ← 真实合成请求会落在这里
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"audio-bytes")


def _mk(port: int, mode: str) -> WorkerSpec:
    return WorkerSpec(
        key="tts", label="stub-tts",
        proc_pattern=f"stub-tts-never-matches-{port}",
        port=port, host="127.0.0.1",
        health_url=f"http://127.0.0.1:{port}/health",
        launch_cmd="true", log_path="/dev/null",
        start_timeout_s=5.0, stop_timeout_s=5.0,
        health_must_contain="ok",
        deep_probe=mode,
        models_url=f"http://127.0.0.1:{port}/v1/models",
        expected_model="qwen3-tts-0.6b-customvoice-q8",
    )


def _sup(spec: WorkerSpec) -> GpuWorkerSupervisor:
    return GpuWorkerSupervisor([spec], control_enabled=False,
                               readiness_interval=10.0, readiness_timeout=5.0)


def main() -> int:
    srv = HTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"stub tts-server: 127.0.0.1:{port}\n")

    async def run() -> None:
        # ---- A. health_ready：零生成
        print("A. health_ready 模式（新）")
        REQS.clear()
        spec = _mk(port, "health_ready")
        d = await _sup(spec)._probe_deep(spec, 5.0)
        check(d.get("ok") is True, f"deep probe ok=True ({d.get('stage')})")
        check(d.get("generated_audio") is False, "显式标记 generated_audio=False")
        check(all(r["method"] == "GET" for r in REQS),
              f"全部为 GET，零 POST（实际: {[r['method'] for r in REQS]}）")
        check(not any(r["body"] for r in REQS), "无任何带 body 的请求（=无合成）")
        check(sorted(r["path"] for r in REQS) == ["/health", "/v1/models"],
              f"命中 /health + /v1/models（实际: {sorted(r['path'] for r in REQS)}）")
        check((d.get("models") or {}).get("models") == ["qwen3-tts-0.6b-customvoice-q8"],
              "模型 id 校验通过")
        print(f"     实测请求: {REQS}")

        # ---- B. 旧 tts_speech 必须硬禁用并降级
        print("\nB. tts_speech 模式（旧，应硬禁用）")
        REQS.clear()
        spec2 = _mk(port, "tts_speech")
        d2 = await _sup(spec2)._probe_deep(spec2, 5.0)
        check(d2.get("ok") is True, "降级后 ok=True")
        check(d2.get("mode") == "health_ready", f"mode 已降级={d2.get('mode')}")
        check(not any(r["method"] == "POST" for r in REQS),
              "★ 零 POST —— 绝不再发真实合成")

        # ---- C. probe() 三级键显式分离
        print("\nC. probe() 三级判定键")
        REQS.clear()
        sup_c = _sup(_mk(port, "health_ready"))
        sup_c._pids = lambda pat: [12345]        # 测试替身：假装进程活着
        p = await sup_c.probe("tts", deep=True)
        check(p.get("process_alive") is True, "含 process_alive=True")
        check(p.get("port_ready") is True, "含 port_ready=True")
        check(p.get("health_ready", {}).get("ok") is True, "含 health_ready.ok=True")
        check("proc" in p and "port" in p, "兼容旧键 proc/port")
        check(p.get("stage") == "ready", f"最终 stage=ready（实际 {p.get('stage')}）")
        check(not any(r["method"] == "POST" for r in REQS), "probe 全程零 POST")

        # ---- D. /v1/models 不可用时必须判失败（不能假 READY）
        print("\nD. 模型未注册时不得判 READY")
        spec3 = replace(_mk(port, "health_ready"),
                        expected_model="不存在的模型")
        d3 = await _sup(spec3)._probe_deep(spec3, 5.0)
        check(d3.get("ok") is False and d3.get("stage") == "models",
              f"模型不匹配 -> ok=False stage={d3.get('stage')}")

    asyncio.run(run())
    print(f"\n结果: {PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
