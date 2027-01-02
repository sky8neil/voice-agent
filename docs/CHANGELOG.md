# 变更日志（Voice Agent）

> 约定：每阶段 **4–6 行**（改了什么 / 为什么 / 关键实测数字 / 影响）。详细推理与完整验收数据见
> `docs/archive/`。**两套阶段编号**并存，勿混淆：
> - **KWS 项目编号**（原 `/opt/voice-kws`，现 `services/kws_daemon`，Stage 1–6）：唤醒词服务与 GPU worker 生命周期
> - **voice-agent 编号**（`/opt/voice-agent`，Stage 2–5.2）：Core 重构、Gateway、UI

---

## 2027-01-02 · 工作区收编 + Avatar CPU/GPU 切换

- **改**：KWS / TTS / Avatar 收编至 `/opt/voice-agent/{services/kws_daemon,runtime/tts,deploy/tts,deploy/avatar}`，
  模型与日志迁至 `/opt/voice-agent-data/{models,logs}`；旧目录 `/opt/{voice-kws,qwentts-cpp,feathertalk}` 统一改名
  `*.disabled`（保留至 Phase 5.3，不删除）。
- **部署**：新增 `voice-agent-core.service`（`KillMode=process`，重启 Core 不连坐受管 ASR/TTS）与 `tianyin.target`，
  统一管理 Core/KWS/Web/Avatar；`voicectl` 增加 web/avatar 观测与 `stop --all --yes` 整套停机，配置日志轮转。
- **Avatar**：新增 `inference.avatar.{device,gpu_id,fallback}` 与 `deploy/avatar/start-feathertalk.sh`；CPU 用主 `.venv`，
  GPU 用 `.venvs/avatar-gpu`（`onnxruntime-gpu==1.23.2`），支持 `fallback=cpu` 严格降级；初始策略 `device: cpu`。
- **实测**：`*.disabled` 状态下 `tianyin.target` 冷启动成功，KWS `:8070/health` OK、Web `:8090` HTTP 200、
  TTS `:8021` 合成 WAV 可解码（2.0s / 24kHz）、Avatar `:8099` 加载 `lang` → `/frame.jpg` 200 → `/unload` 通过；
  P4 8GB 同卡联测 ASR+TTS+Avatar 三进程共存无 OOM，显存峰值 **6221/7680 MiB**；
  `audit_boundary.mjs` 0 命中；`voicectl stop --all --yes` 后 6 端口与 GPU 计算进程清零；doctor 仅外部 ASR 项 FAIL。
- **影响**：生产不再依赖 `/opt/{voice-kws,qwentts-cpp,feathertalk}`；`clients/web/src/**` 与 `.env` 未改；
  收编备份 `/mnt/1T/archive/consolidation-20270102-154000/`。

---

## 2026-09-12 · Stage 5.4 —— WebRTC 音频接收器常驻（修「长静默后第一句丢音频」）

- **根因**：Pipecat `SmallWebRTCTrack._idle_watcher` 在「≥2s 没 recv() 调用」时把 aiortc
  `RTCRtpReceiver._enabled` 置 False 并丢弃队列旧帧；aiortc `_handle_rtp_packet()` 对 disabled
  receiver **直接丢弃 RTP 包** → 静默后说出的第一句话开头若干包在 RTP 层被静默丢掉
  （表现为「第一次说话只是唤醒链路、第二次才成功」；历史日志 253 次 disable、43 次活跃会话内 2s 空档）。
- **改**：新增 `core/audio_receiver.py`（monkey-patch，不改 site-packages）：音频轨道 idle 阈值置 ∞
  → receiver **常驻**；兜底 ≤100ms 自动恢复；`voice_agent_stage2.py` 启动即安装（`AUDIO_RECEIVER_GUARD=0` 可关）。
  KWS tap 重连加固：首重试 1s→0.2s、新增 `[KWS] audio resumed` 日志。
- **验证**：真实会话内**完全停发 RTP** 5s / 60s 后首帧到达延迟为 0（`[AUDIO] first_audio_after_idle
  gap=5.03s / 60.03s`），首句被正常转写并触发回答；回归 T1 正常回答 / T2 插话 636ms / T3 连续两轮全 OK。

---

## 2026-09-12 · Stage 5.3 —— Live2D 跟随 TTS 状态（嘴型真实跟随，后端零改动）

- **改**：`clients/web` 前端四处 —— `live2d/adapter.ts` 把 `ParamMouthOpenY` 写入挂到 SDK 官方
  `beforeModelUpdate` 钩子（+只读遥测 `applyCount/readback`）；`live2d/controller.ts` 加
  `[LIVE2D] tts_start` / `tts_stop reason=completed|interrupted` 三条日志 + 打断**同步**闭嘴 + 事件驱动定因；
  `ui/store.ts` 加 `lastInterruptAt`；`ui/adapter.ts` 在 `ASSISTANT_INTERRUPTED` 时先记该字段。新增 `tools/live2d_tts_e2e.py`。
- **为什么**：两个真实根因 —— ①参数写入晚于 motion/physics 更新 → 每帧被覆写（状态时间戳都对，只有嘴不动）；
  ②停嘴原因用微任务判定会被同批后续 patch 抢先 → 插话误报 `completed`（实测复现）。
- **实测**：真实链路四场景 **15/15 PASS** —— T1 说话期 `max=0.872`、66 个不同值、前后闭嘴；
  T2 收到 `assistant.interrupted` 后 **+66ms** 首个闭嘴样本、2s 内无拖尾；T4 静音 12s 全 0；
  模型参数级佐证 `paramReadback` 70 个不同值（静音恒 0）；日志 `tts_start`×5 / `completed`×3 / `interrupted`×2 分类正确。
- **影响**：后端一行未改（observer/Gateway/协议均未动）；口型为 procedural fallback（观察端无音频），
  真振幅接口 `attachStream()/attachMediaElement()` 已备。机制详见 `ARCHITECTURE.md` §3，验收证据 `docs/evidence/2026-09-12-live2d-tts-sync.md`。

## 2026-09-12 · Stage 5.2 —— Pipecat 原生插话链路（真 barge-in）

- **改**：新增 `core/controller/processors/user_turn.py`，装配官方
  `UserTurnProcessor(UserTurnStrategies(start=[VADUserTurnStartStrategy()], stop=[ExternalUserTurnStopStrategy()]))`，
  插在 `stt → printer` 之后；`voice_agent_stage2.py` +2 行。observer 增「单源规则」(`_vad_seen`)。
- **为什么**：5.1 证明线上根本没有打断帧源、且禁止伪造 → 只能用 Pipecat 官方 turn-taking 让 `broadcast_interruption()` 生效。
- **实测**：VAD 起点→`InterruptionFrame` **2–5ms（均值 2ms）**；打断后 **3s 内 0 帧音频**（旧回复不再续播）；
  `assistant.interrupted` **5/5**；去重 20 VAD ↔ 20 `user.speech_start`（严格 1:1）；派发延迟 ASR final→LLM **0.00s**（未受影响）。
- **影响**：唯一语义变更 = 官方 turn 在转写后 0.5–1s 关闭（业务 end-of-speech 不变）。
  ASR/KWS PID 不变、TTS 单实例、EventBus `dropped=0 errors=0`、自检 43/43 + 13/13 + 10/10。

## 2026-09-12 · Stage 5.1 —— observer 帧映射修复 + 帧普查

- **改**：`core/events/observer.py` 把 `user.speech_start/end` 的源从 `UserStartedSpeakingFrame`
  改为线上真实的 `VADUserStartedSpeakingFrame`，加三层去重（同帧 id / 广播兄弟帧 / 跨帧族 750ms 窗口）；
  新增 `core/events/frame_trace.py` 帧普查仪器（仅 `VOICE_FRAME_TRACE` 时挂载）。
- **为什么**：Stage 5 遗留缺口 —— 前端「倾听」路径收不到事件。
- **实测**：帧普查 26 种帧 / 12,578 条：`VADUserStarted…` 20、**`UserStartedSpeakingFrame` 0**、
  **打断类帧 0** → `user.speech_start` 修复后 20↔20 严格 1:1；`assistant.interrupted` 仍 **0/5（无源）**。
- **影响**：确认「插话链路不完整」的根因是**没有打断源**而非映射错误（未伪造，下一阶段解决）。

## 2026-09-11 22:0x · Stage 5 —— Web UI + Live2D 接入（后端零改动）

- **改**：新增 `clients/web/`（前端 SDK + UI 解释层 + Live2D），只经
  `ws://<host>:8000/gateway/ws?kind=web|live2d` 消费 Event Protocol v1。
- **为什么**：让 UI/数字人与 ASR/TTS/Core 彻底解耦，禁止直连 8010/8021/8070、supervisor、nvidia-smi。
- **实测**：边界审计 0 命中（源码+产物）；无头自检 24 项、UI 合成输入 30/30；
  端到端真语音 23/24 PASS（唯一失败 = C15 插话，即 5.1 的后端缺口）；
  施工中**修掉 9 个真实缺陷**（断线不重连、UI 永远看不到 session_id、三态慢一拍等，全部由测试发现）。
- **影响**：后端一行未动；UI 静态托管 `:8090`。

## 2026-09-11 · voice-agent Stage 2 —— Core 集合化 + Event Protocol v1

- **改**：新增 `core/`（EventBus / observer / session / gpu_manager facade）、`gateway/`（只读 WS + 4 个 adapter）、
  `clients/test_client/`；生产文件仅 3 处一行 try/except 旁路 emit。
- **实测**：ASR PID 324052 / KWS PID 362291 **未重启**（supervisor 只探测）；真实语音 131 事件全链路；
  无客户端时语音链路照常；EventBus `dropped=0 errors=0`；自检 43/43。
- **影响**：新增能力全部旁路双轨，行为零变化。

## 2026-09-11 · Stage 3.1 / 3.2 / 3.3 —— TTS 生命周期收敛

- 3.1：TTS 生命周期收敛到**唯一入口**（facade），消除 2 个直接发起者。
- 3.2：TTS 偶发自行死亡**只取证不改码**（确认随实例寿命退化，非 D 状态）。
- 3.3：移除就绪探针的**真实合成请求**（探针不再消耗 GPU 合成）。

## 2026-09-11 · Stage 4 —— 统一配置 + voicectl

- **改**：新增 `config/voice.yaml`（启动方式从人脑记忆搬进配置）+ `scripts/voicectl {status,doctor,logs,start,stop,restart}`。
- **为什么**：收口成"一套系统"，但**不改任何运行逻辑**（启动命令逐字不变，只是有人代记）。
- **实测**：`voicectl restart` 后 ASR/KWS PID 不变（只重启 Core）。

## 2026-09-11 · KWS 编号 Stage 4A/4B/4C + P0

- 4A：GpuWorkerSupervisor 控制面（readiness 四级 + T0–T5 埋点 + 白名单 + 护栏），
  `GPU worker 启停只能由 controller 发起`。
- 4B：TTS 独立 stop/start + loopback 控制入口；4C：ASR stop/start（外层重连 + 策略）。
  P0：启动可观测性（launch 日志 / pid / 秒退检测）。ASR 冷启动 **≈52s** → 因此 ASR 永不自动卸载。

## 2026-09-11 · KWS 编号 Stage 5 / 6 / 6.1 / 6.2

- Stage 5：**TTS OOM 修复**（vLLM `gpu-memory-utilization` 0.45→0.38）+ 日志轮转。
- Stage 6：4D 最小化（WAKING）+ **IDLE 只卸 TTS**（省 **2320 MiB**，10 次循环唤醒 P50 1.78s）。
- 6.1：TTS SIGTERM 偶发卡住 → **单次** SIGKILL 兜底（30+30 次循环：正常退出 60、卡住 0、兜底 0）。
- 6.2：TTS 启动生命周期互锁（等显存沉降，P50 1.39s）→ 高频循环 **0 次 OOM、0 重复进程**。

## 2026-09-10 · KWS 编号 Stage 1–3 + ASR 竞态修复

- KWS（sherpa-onnx zipformer，CPU）部署为 systemd 服务；服务端音频 tap 接入 Pipecat；
  三态状态机 ACTIVE/WARM_IDLE/IDLE（60s / 600s）。
- **ASR 尾句丢失竞态修复**：旧版尾句保留 **18/28** → 新版 **27/27**（4 态状态机 + 串行化）。
- 唤醒词 **2026-09-11 由「小酒馆」改为「哈喽哈喽」**（双词整句，`keywords_score=2.0`；真人录音 8/8、单次 0、误触发 0）。
