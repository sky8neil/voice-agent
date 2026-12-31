# Live2D 嘴型跟随 TTS —— 验收证据（2026-09-12）

> 场景：真实链路（真人录音 → WebRTC → Pipecat → VAD/ASR/LLM/TTS → EventBus → Gateway WS → `:8090` 页面）。
> 采集：Playwright 无头 Chromium（真实 WebGL 2.0）页面内 **25ms** 采样 + WebSocket 抓包 + 截图；
> 分析：`tools/analyze_live2d_e2e.py`（锚点取自驱动记录的真实 epoch）。
> **结论：15/15 PASS**，后端一行未改（observer / Gateway / 协议均未动）。

## 关键数字

| 项 | 实测 |
|---|---|
| T1 说话期嘴型 | `max=0.872 mean=0.452`、**66 个不同值**（179 样本）；说话前 1s / 结束后 0.3~1.5s 均 `max=0` |
| T2 打断前 | 正在说话 `max=0.776`（19/19 帧张嘴） |
| T2 打断后闭嘴延迟 | 页面收 `assistant.interrupted` → **+66ms** 首个闭嘴样本；`+0~150ms`/`150~600ms`/`600~2000ms` 三段 `max=0` |
| T2 后端联动 | barge→interrupted 900ms；`tts.speaking(stop)` 紧随打断 **10ms** |
| T3 连续两轮 | 两轮 OK；首轮为**真实打断**（页面同时收 `user.speech_start`+`assistant.interrupted`）→ 正确标 `interrupted` |
| T4 静音 12s | 后端 `tts` 事件 0；416 帧 `mouth_max=0`、`speaking=True` 0 帧 |
| 模型参数级佐证 | 说话期 `paramReadback` **70 个不同值 / max 0.872**；静音期恒 `0.000`（证明模型真实参数被写入） |
| 页面日志分类 | `[LIVE2D] tts_start`×5 · `tts_stop reason=completed`×3 · `tts_stop reason=interrupted`×2 |

## 断言全表（15/15 PASS）

```
[PASS] T1 说话期间嘴张开 (max=0.872)          [PASS] T1 说话期间嘴型持续动态 (distinct=66)
[PASS] T1 说话前闭嘴 (max=0)                  [PASS] T1 结束后闭嘴 (max=0)
[PASS] T2 打断前正在说话 (max=0.776)          [PASS] T2 打断后 150ms 内停嘴 (max=0)
[PASS] T2 打断后 150~600ms 无拖尾 (max=0)     [PASS] T2 打断后 0.6~2s 无拖尾 (max=0)
[PASS] T2 页面收到真实 assistant.interrupted  [PASS] T2 tts.speaking(stop) 紧随打断 (10ms)
[PASS] T4 静音期无 TTS 事件                   [PASS] T4 静音期不张嘴 (max=0)
[PASS] 日志含 tts_start×5                     [PASS] 日志含 reason=interrupted×2
[PASS] 日志含 reason=completed×3
```

## 原始文件

- `docs/evidence/live2d-tts-sync/e2e_v5.json` —— 四场景驱动原始记录（含真实 epoch、事件计数、判定）
- `docs/evidence/live2d-tts-sync/report_v5.txt` —— 分析脚本原样输出（含页面 WS 收包顺序）
- `/tmp/live2d_test/probe_v5.json` —— 页面内 11,596 样本 / 263 WS 帧 / 73 截图（体积大，未入库）

## 复跑

```bash
cd /opt/voice-agent && ./scripts/voicectl restart     # 必须先（见 OPERATIONS.md §7 #9）
mkdir -p /tmp/live2d_test
node tools/live2d_probe.mjs --seconds=330 --out=/tmp/live2d_test/probe.json &
sleep 12 && .venv/bin/python tools/live2d_tts_e2e.py --tests 1,2,3,4 --out=/tmp/live2d_test/e2e.json
python3 tools/analyze_live2d_e2e.py /tmp/live2d_test/probe.json /tmp/live2d_test/e2e.json /tmp/live2d_test/report.txt
```
