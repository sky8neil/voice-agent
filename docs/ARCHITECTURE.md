# 架构（Voice Agent）

## 1. 全链路

```
  麦克风/浏览器 (WebRTC)                        ┌─ KWS (:8070, systemd voice-kws, CPU, 零显存)
        │                                        │   源码 services/kws_daemon
        ▼                                        │
 ┌──────────────────────────────────────────────┴───────────────┐
 │ Voice Core  /opt/voice-agent  (:8000, 单进程 asyncio)         │
 │ systemd: voice-agent-core.service (KillMode=process)         │
 │                                                              │
 │ Pipecat Pipeline:                                            │
 │   transport.input → kws_tap → vad(Silero) → vad_log          │
 │     → stt(Qwen3-ASR realtime :8010) → printer                │
 │     → 【PipecatUserTurn】← 官方 turn-taking → 原生打断          │
 │     → state_gate → user_bridge → llm(Hermes :8642)           │
 │     → llm_printer → WholeRespAgg → tts(:8021) → output       │
 │                                                              │
 │ 旁路（非侵入）：observer → EventBus → Gateway(WS) → Web UI     │
 │ 生命周期：GpuWorkerSupervisor/facade → 按需启停 ASR/TTS         │
 └──────────────────────────────────────────────────────────────┘
        │                     │                    │
        ▼                     ▼                    ▼
   ASR vLLM :8010        TTS :8021            Gateway WS
   (永不自动卸载)      (IDLE 可卸载省 2.4GB)   ws://:8000/gateway/ws
   外部 /opt/vllm-pascal   runtime/tts + deploy/tts
```

**部署结构（2027-01-02 收编后）**：

```
tianyin.target ──Wants──► voice-agent-core.service       (:8000, User=neilxu)
               ├─────────► voice-kws.service             (:8070, User=voicekws, CPU)
               ├─────────► voice-web-live2d.service      (:8090, User=neilxu, clients/web)
               └─────────► voice-avatar-feathertalk.service (:8099, User=neilxu, CPU/GPU)

voice-agent-core ──GpuWorkerSupervisor/facade──► ASR (:8010, 外部 vLLM)
                                               └► TTS (:8021, runtime/tts)
voice-agent-core ──HTTP──► Hermes 网关 (:8642, 127.0.0.1, profile=chat, 外部本机服务)
```

- **单仓库**：代码、配置、systemd unit、启动脚本、venv 全部在 `/opt/voice-agent`；
  **大资产与日志根目录**：`/opt/voice-agent-data`（模型 / 日志 / avatars，非 Git）。
- 四个 systemd unit 均 `PartOf=tianyin.target`、`WantedBy=tianyin.target`；`tianyin.target` 自身 `WantedBy=multi-user.target`。
- `voice-agent-core.service` 设 `KillMode=process`：重启 Core 只向主进程发信号，不连坐杀掉受管 ASR（52s 冷启）/TTS；
  整套停机走 `voicectl stop --all --yes`（park=all → 停 ASR/TTS → `systemctl stop tianyin.target`）。
- **外部依赖**：ASR vLLM 部署在 `/opt/vllm-pascal`（→ `/mnt/1T/vllm-pascal`，不在仓库内）；
  LLM 走本机 Hermes 网关 `http://127.0.0.1:8642`（官方 `api_server`，profile=chat，非本地权重）。
- 旧目录 `/opt/{voice-kws,qwentts-cpp,feathertalk}.disabled` 仅为 Phase 5.3 退场前保留，生产路径已全部指向
  `/opt/voice-agent/{services/kws_daemon,runtime/tts,deploy/tts,deploy/avatar}` 与 `/opt/voice-agent-data/`。

**依赖方向单向强制**：`clients → gateway → core → services`。ASR / TTS / KWS 始终是**独立进程**，
Core 只是编排者（禁止合并进程、禁止 voicectl 直接 kill 它们）。

## 2. 组件职责

| 组件 | 位置 | 职责 |
|---|---|---|
| Voice Core | `voice_agent_stage2.py`（systemd `voice-agent-core`，`KillMode=process`） | 组装 Pipecat pipeline + 三态机 + 生命周期 |
| 唤醒 KWS | `services/kws_daemon/`（systemd `voice-kws`，模型/日志在 `/opt/voice-agent-data`） | 双词唤醒「哈喽哈喽」→ WS 事件；纯 CPU |
| ASR | `qwen_realtime_stt.py` → vLLM `:8010`（外部 `/opt/vllm-pascal` → `/mnt/1T/vllm-pascal`） | 流式转写（`/v1/realtime`）；**永不卸载**（冷启动 52s） |
| TTS | `qwen_tts_service.py` → `runtime/tts/tts-server` `:8021`（启动脚本 `deploy/tts/`） | 整段文本→音频；IDLE 时卸载（省 ~2.4GB）；模型/日志在 `/opt/voice-agent-data` |
| Avatar | `avatar/feathertalk_worker.py` + `deploy/avatar/start-feathertalk.sh` → `:8099`（systemd `voice-avatar-feathertalk`） | 数字人加载/推理/出帧；`inference.avatar.device=cpu`（主 `.venv`）或 `cuda`（`.venvs/avatar-gpu`） |
| LLM | `FallbackLLMProcessor` / Hermes Chat Agent | 本机 Hermes 网关 `http://127.0.0.1:8642`（官方 `api_server`，profile=chat，非本地权重）；`llm.backend` 可回退 original 远程 API |
| 聚合器 | `whole_response_aggregator.py` | 收完整段回复再交给 TTS（不做分句流式） |
| 打断 | `core/controller/processors/user_turn.py` | 官方 turn-taking → `broadcast_interruption()` |
| 事件旁路 | `core/events/`（protocol / bus / observer / frame_trace） | 只观察，不改帧时序；observer 异常全吞 |
| Gateway | `gateway/websocket/server.py` | 只读 WS（observer-only）+ `GET /gateway/status` |
| GPU 管理 | `core/gpu_manager/` + `config/voice.yaml: gpu_supervisor` | 唯一起停入口，互锁防第二套 TTS；`park` 策略维护模式 |
| 三态机 | `voice_state_machine.py` + `voice_state_gate.py` | ACTIVE/WARM_IDLE/IDLE + ASR 结果门控 |
| 前端 / Web 托管 | `clients/web/`（systemd `voice-web-live2d`，`:8090`） | SDK（协议层）+ UI 解释层 + Live2D；**禁用后端内部实现** |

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
- **Avatar CPU/GPU**：默认 `inference.avatar.device: cpu`（主 `.venv`，不占显存）；切 `cuda` 后由
  `deploy/avatar/start-feathertalk.sh` 使用 `.venvs/avatar-gpu`（`onnxruntime-gpu 1.23.2`）并占用 P4 显存，
  `gpu_id` 指定卡、`fallback: error|cpu` 控制预检失败策略（`cpu` 降级时 `/health` 标记 `degraded=true`）。
  `gpu_supervisor.park: all` 只停放 ASR/TTS，不影响 Avatar；整套停机用 `voicectl stop --all --yes`。

## 5. 前端边界（机器审计，非人工承诺）

`clients/web/tools/audit_boundary.mjs` 对源码层 + 产物层扫描，当前 **0 命中**：
UI 不直连 supervisor、不直连 8010/8021/8070、不读 `nvidia-smi`、不读进程文件、不感知 TTS PID/显存、
不写死后端实现（状态/端口/host 全部来自事件与握手）。换 Live2D SDK 只改 `live2d/adapter.ts`；
协议升级只改 `voice/protocol.ts` + `ui/adapter.ts`。

## 6. 目录与数据布局

```
/opt/voice-agent/                       # 主代码仓库（Git）
├── voice_agent_stage2.py               # Core 入口（systemd voice-agent-core，:8000）
├── qwen_realtime_stt.py qwen_tts_service.py whole_response_aggregator.py
├── kws_audio_tap.py kws_events_client.py voice_state_machine.py voice_state_gate.py
├── avatar/          feathertalk_worker.py registry 等（Avatar worker 实现）
├── core/            events/ session/ gpu_manager/ controller/{bootstrap,processors}
├── gateway/         api/ websocket/ protocol/ adapters/
├── clients/         web/（UI+Live2D，systemd voice-web-live2d :8090） test_client/
├── services/        kws_daemon/（收编后的 KWS 源码 + config，systemd voice-kws :8070）
├── runtime/         python/{cpython-3.12.3,cpython-3.10.21}  tts/{tts-server,libggml*.so*}
├── deploy/          systemd/（tianyin.target + 4 个 unit） tts/ avatar/ logrotate/ requirements/
├── config/          voice.yaml（gpu_supervisor.* / inference.avatar.*）
├── scripts/         voicectl 等
├── docs/            README/OPERATIONS/ARCHITECTURE/CHANGELOG + SPEC/DEV + archive/ + evidence/
├── .venv/           # 主 Python 3.12 venv（Core / KWS / Avatar CPU）
├── .venvs/avatar-gpu/          # Avatar GPU Python 3.10 venv（onnxruntime-gpu 1.23.2）
├── .venv.pre-consolidation/    # 旧 venv 备份（Phase 5.3 清理）
└── 旧路径垫片（gpu_worker_supervisor 等，与 core 同一单例）

/opt/voice-agent-data/                  # 大资产与日志根目录（非 Git）
├── models/kws/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20/
├── models/tts/qwen3-tts-0.6b-customvoice-q8/
├── logs/kws/voice-kws.log              # voicekws:voicekws
├── logs/tts/main-8021.log              # neilxu:neilxu
└── avatars/                            # Avatar 数据（unit ReadWritePaths）

/opt/{voice-kws,qwentts-cpp,feathertalk}.disabled   # 旧目录改名保留（Phase 5.3 清理）
/mnt/1T/voice-agent.log /mnt/1T/gpu-worker-launch.log /mnt/1T/vllm-serve.log   # 运行日志（logrotate）
/opt/vllm-pascal -> /mnt/1T/vllm-pascal               # 外部 ASR vLLM 部署（不在仓库内）
Hermes 网关 http://127.0.0.1:8642                     # 外部本机 LLM 服务（profile=chat，不在仓库内）
/mnt/1T/archive/consolidation-20270102-154000/        # 收编前备份（.env / voice.yaml.orig / unit / 脚本快照）
```

**部署单元**：`deploy/systemd/` 下 `tianyin.target` 统一拉起 `voice-agent-core.service`、`voice-kws.service`、
`voice-web-live2d.service`、`voice-avatar-feathertalk.service`；`deploy/tts/` 是 TTS 启动脚本，
`deploy/avatar/` 是 Avatar CPU/GPU 启动包装脚本，`deploy/logrotate/` 提供 `/etc/logrotate.d/voice-agent`。
