# voice-kws — 独立 CPU 唤醒词服务（方案 3 · 第一阶段）

独立于现有 Qwen3-ASR / Pipecat / 本地 TTS 的 **CPU-only** 关键词唤醒（KWS）微服务。
与现有 Voice Agent **零耦合**：不 import、不依赖、不修改它的任何东西。

- 引擎：`sherpa-onnx` 1.13.7 → Zipformer KWS `sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`
  （encoder **INT8** / joiner **INT8** / decoder **FP32**，chunk_size=**8** ≈ 160 ms 延迟）
- 唤醒词：**哈喽哈喽** → `h ā l óu h ā l óu @哈喽哈喽`（`config/keywords.txt`）
  - 说「哈喽 哈喽」或「hello hello」都能唤醒（真人录音实测 8/8）
  - ⚠️ 双词整句必须把 `keywords_score` 设为 **2.0**（工作区间 1.5~3.5；默认 1.0 或 ≥4.0 都会漏检）
  - ⚠️ 说两遍时中间停顿要 **≲1.2 秒**（真人实测容错上限）
  - 详见 `docs/WAKE_WORD-双词整句-20260911.md`
- 监听：**127.0.0.1:8070**（仅本机）
- **CPU ONLY**：sherpa-onnx 核心为 CPU-only 编译，零 CUDA、零 P4 显存占用（实测显存无增量）
- 常驻成本：idle **0.1 %** 单核 CPU / **131 MiB** RSS

## 快速开始

```bash
systemctl status voice-kws
curl -s http://127.0.0.1:8070/health | python3 -m json.tool
curl -s http://127.0.0.1:8070/status | python3 -m json.tool

# 手动触发唤醒（PTT 入口）
curl -s -X POST "http://127.0.0.1:8070/trigger/wake?source=ptt"

# 订阅事件（另开终端）
python3 - <<'PY'
import asyncio, websockets, json
async def m():
    async with websockets.connect("ws://127.0.0.1:8070/ws/events") as ws:
        while True: print(json.loads(await ws.recv()))
asyncio.run(m())
PY
```

## 端点

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | status / sherpa-onnx 版本 / model_loaded / provider / keyword / uptime |
| GET | `/status` | 状态 / 连接数 / 唤醒计数 / 模型 / provider / 线程 / 预留状态机参数 |
| POST | `/trigger/wake` | 外部触发（PTT/快捷键/Stream Deck/iPhone/网页）→ `WAKE` 事件，`source` 默认 `ptt` |
| POST | `/trigger/sleep` | → `SLEEP_REQUEST` 事件（仅发事件，不控制任何现有服务） |
| WS | `/ws/audio` | 音频输入：JSON metadata 握手 + 二进制 PCM s16le/16k/mono（每连接独立 KWS stream） |
| WS | `/ws/events` | 事件订阅：`HELLO` / `WAKE` / `SLEEP_REQUEST` |

## 测试

```bash
cd /opt/voice-kws
venv/bin/python tests/test_kws_core.py \
  --model-dir models/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20 \
  --keywords  models/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20/test_wavs/keywords.txt \
  --wav models/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20/test_wavs/zh_3.wav

venv/bin/python tests/run_tests.py --base-url http://127.0.0.1:8070
```

## 运维

```bash
systemctl restart voice-kws                   # 改配置/唤醒词后
tail -f logs/voice-kws.log                    # 运行日志（10MB x 5 rotating）
journalctl -u voice-kws -f                    # stdout/stderr
bash tools/regenerate_keywords.sh             # 修改 keywords_raw.txt 后重新编译
```

## 文档

| 文件 | 内容 |
|---|---|
| `docs/DEPLOYMENT.md` | 版本 / 模型 / 镜像 / 目录 / 配置 / systemd / 启停 / 修改唤醒词 / 卸载 / 回滚 |
| `docs/TEST_REPORT.md` | 全部测试实测结果（19 项集成测试 + 模型链路 + 资源 + 重启） |
| `docs/INTEGRATION_PLAN.md` | **下一阶段**接入现有 Voice Agent 的详细方案（状态机 / 音频路径 / 改动清单 / 风险 / 回滚），**本轮未执行** |

## 语音样本提醒

`CUSTOM WAKE ACOUSTIC TEST: PENDING REAL MICROPHONE SAMPLE`
本机（NAS）无麦克风设备，因此「真人说『小酒馆』能否被识别」**尚未验证**。
请录一段 16 kHz 单声道 WAV 后用 `tests/test_kws_core.py --keywords config/keywords.txt --wav <样本>` 验证：

```bash
ffmpeg -i 录音.m4a -ar 16000 -ac 1 -acodec pcm_s16le /tmp/xiaojiuguan.wav
```
