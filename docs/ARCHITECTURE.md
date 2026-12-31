# 架构（Voice Agent）

## 1. 全链路

```
  麦克风/浏览器 (WebRTC)                        ┌─ KWS (:8070, systemd, CPU, 零显存)
        │                                        │
        ▼                                        │
 ┌──────────────────────────────────────────────┴───────────────┐
 │ Voice Core  /opt/voice-agent  (:8000, 单进程 asyncio)         │
 │                                                              │
 │ Pipecat Pipeline:                                            │
 │   transport.input → kws_tap → vad(Silero) → vad_log          │
 │     → stt(Qwen3-ASR realtime :8010) → printer                │
 │     → 【PipecatUserTurn】← 官方 turn-taking → 原生打断          │
 │     → state_gate → user_bridge → llm(远程 API)               │
 │     → llm_printer → WholeRespAgg → tts(:8021) → output       │
 │                                                              │
 │ 旁路（非侵入）：observer → EventBus → Gateway(WS) → Web UI     │
 │ 生命周期：GpuWorkerSupervisor/facade → 按需启停 ASR/TTS         │
 └──────────────────────────────────────────────────────────────┘
        │                     │                    │
        ▼                     ▼                    ▼
   ASR vLLM :8010        TTS :8021            Gateway WS
   (永不自动卸载)      (IDLE 可卸载省 2.4GB)   ws://:8000/gateway/ws
```

**依赖方向单向强制**：`clients → gateway → core → services`。ASR / TTS / KWS 始终是**独立进程**，
Core 只是编排者（禁止合并进程、禁止 voicectl 直接 kill 它们）。

## 2. 组件职责

| 组件 | 位置 | 职责 |
|---|---|---|
| Voice Core | `voice_agent_stage2.py` | 组装 Pipecat pipeline + 三态机 + 生命周期 |
| 唤醒 KWS | `/opt/voice-kws`（systemd） | 双词唤醒「哈喽哈喽」→ WS 事件；纯 CPU |
| ASR | `qwen_realtime_stt.py` → vLLM `:8010` | 流式转写（`/v1/realtime`）；**永不卸载**（冷启动 52s） |
| TTS | `qwen_tts_service.py` → tts-server `:8021` | 整段文本→音频；IDLE 时卸载（省 ~2.4GB） |
| LLM | `FallbackLLMProcessor` | 远程 API（主 + 备用），流式文本 |
| 聚合器 | `whole_response_aggregator.py` | 收完整段回复再交给 TTS（不做分句流式） |
| 打断 | `core/controller/processors/user_turn.py` | 官方 turn-taking → `broadcast_interruption()` |
| 事件旁路 | `core/events/`（protocol / bus / observer / frame_trace） | 只观察，不改帧时序；observer 异常全吞 |
| Gateway | `gateway/websocket/server.py` | 只读 WS（observer-only）+ `GET /gateway/status` |
| GPU 管理 | `core/gpu_manager/` | 唯一起停入口，互锁防第二套 TTS |
| 三态机 | `voice_state_machine.py` + `voice_state_gate.py` | ACTIVE/WARM_IDLE/IDLE + ASR 结果门控 |
| 前端 | `clients/web/` | SDK（协议层）+ UI 解释层 + Live2D；**禁用后端内部实现** |

## 3. Event Protocol v1

Envelope：`{type, timestamp(unix float), session_id, client_id, data, seq(单调递增,供丢包检测)}`

| 类别 | 事件 |
|---|---|
| 系统/会话 | `system.ready` · `session.started/ended` · `client.connected/disconnected` |
| 三态 | `state.active` · `state.warm_idle` · `state.idle` |
| 唤醒 | `wake.detected` |
| 用户 | `user.speech_start` · `user.speech_end` · `user.transcript.partial` · `user.transcript.final` |
| 助手 | `assistant.thinking` · `assistant.text.delta` · `assistant.text.done` · `assistant.interrupted` |
| TTS | `tts.starting` · `tts.ready` · `tts.speaking{phase:start/stop}` · `tts.stopped` · `tts.error` |
| 错误 | `error` |

接入：`ws://<host>:8000/gateway/ws?kind=<ui>&role=observer` ｜ HTTP `GET /gateway/health|status`。
命令面刻意收窄：仅 `command.get_status` / `command.ping`；高风险命令（wake/interrupt/…）**一律拒绝**。

**事件源真相（踩过的坑）**：本 pipeline 的说话事件源是
`VADUserStartedSpeakingFrame` / `VADUserStoppedSpeakingFrame`，**不是** `UserStartedSpeakingFrame`；
打断帧源是官方 `UserTurnProcessor.broadcast_interruption()`（Stage 5.2 接入前为 0）。
Pipecat 的 `UserTurnProcessor` 自己广播的 `UserStarted/StoppedSpeakingFrame` 是**回声**，
observer 用 `_vad_seen` 单源规则丢弃（否则会产生重复的 `user.speech_end`）。

**Live2D 嘴型跟随 TTS（Stage 5.3）**：`:8090` 观察端只读消费三个事件 —— `tts.speaking{phase:start}` 张嘴、
播放中持续动态、`tts.speaking{phase:stop}` 闭嘴、`assistant.interrupted` **同步**闭嘴（不等下一帧）。
两个必须知道的约束：
①嘴型参数必须在 SDK 官方 **`beforeModelUpdate`** 钩子里写 —— 写在渲染前会被 motion/physics 每帧覆写，
症状是「状态、时间戳全对，只有嘴不动」；
②停嘴原因**不能**靠微任务判定（同一批后续 patch 会抢先 → 插话被误报成 `completed`）→ controller 用
「`stopPending` + 250ms 窗口」在打断事件到达时定因。
观察端**无音频流** → 口型用 procedural 包络 fallback；接真实振幅的接口已备：
`clients/web/src/live2d/lip_sync.ts: attachStream()/attachMediaElement()`（AnalyserNode + 人声频段 RMS）。

## 4. 三态生命周期与显存

```
ACTIVE ──60s 无语音──► WARM_IDLE ──再 600s──► IDLE
  ▲                                            │
  └──── 唤醒词「哈喽哈喽」/ PTT / WARM_IDLE 下直接说话 ┘
```
| 状态 | ASR | TTS | 合计显存 | 空闲 |
|---|---|---|---|---|
| ACTIVE / WARM_IDLE | 3446 MiB | ~2400 MiB | ~5860 | ~1800 |
| IDLE | 3446 | 0（已卸） | ~3450 | ~4150 |

- **进入 IDLE** → 自动 `stop("tts")`；**离开 IDLE** → 自动 `start("tts")`（先过显存沉降互锁）
- `auto_recover` 只在 worker **未经 stop 而崩溃**时兜底；人为 stop（含 IDLE 卸载）永久跳过 auto_recover
- TTS 未就绪**不丢回复**：等最多 40s（`TTS_WAKE_WAIT_S`）→ 超时降级纯文本，会话不断
- 互锁超时（>5s 显存未沉降）→ **拒绝启动**，绝不启动第二个 TTS

## 5. 前端边界（机器审计，非人工承诺）

`clients/web/tools/audit_boundary.mjs` 对源码层 + 产物层扫描，当前 **0 命中**：
UI 不直连 supervisor、不直连 8010/8021/8070、不读 `nvidia-smi`、不读进程文件、不感知 TTS PID/显存、
不写死后端实现（状态/端口/host 全部来自事件与握手）。换 Live2D SDK 只改 `live2d/adapter.ts`；
协议升级只改 `voice/protocol.ts` + `ui/adapter.ts`。

## 6. 目录

```
/opt/voice-agent/
├── voice_agent_stage2.py      # Core 入口（pipeline 组装）
├── qwen_realtime_stt.py qwen_tts_service.py whole_response_aggregator.py
├── kws_audio_tap.py kws_events_client.py voice_state_machine.py voice_state_gate.py
├── core/        events/ session/ gpu_manager/ controller/{bootstrap,processors}
├── gateway/     api/ websocket/ protocol/ adapters/
├── clients/     web/（UI+Live2D） test_client/
├── config/      voice.yaml        scripts/  voicectl
├── deploy/systemd/  docs/（README/OPERATIONS/ARCHITECTURE/CHANGELOG + archive/ + evidence/）
└── 旧路径垫片（gpu_worker_supervisor 等，与 core 同一单例）
```
