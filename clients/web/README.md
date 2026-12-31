# Voice Agent Web UI + Live2D（clients/web）

Stage 5 产物。**纯 UI 客户端**：只通过 Gateway 的 WebSocket + Event Protocol v1
观察后端，不接触任何内部服务。

## 1. 通信边界（铁律）

```
Web UI / Live2D
   ↓  （唯一通道：ws://<host>:8000/gateway/ws?kind=web|live2d，只读观察者）
Gateway / WebSocket
   ↓
Event Protocol v1（事件 + 极少数安全命令）
   ↓
Voice Core（三态 / KWS / ASR / LLM / TTS 编排）
```

前端**禁止**（`tools/audit_boundary.mjs` 机器审计，当前 0 命中）：

| 禁止项 | 说明 |
|---|---|
| supervisor | 不感知进程管理 |
| 8010 / 8021 / 8070 | 不直连 ASR / TTS / KWS |
| `nvidia-smi` | 不读 GPU |
| PID / GPU 状态 | Live2D 不感知 TTS PID、不感知显存 |
| 进程内文件 | 不读 `/tmp/voice-agent-kws-status.json` 之类 |
| 写死后端实现 | 只依赖协议里公开的事件与字段 |

## 2. 目录

```
src/voice/            前端 SDK（协议层，与 UI 无关，可独立复用）
  protocol.ts         Event Protocol v1 的前端镜像（唯一放事件字面量的地方）
  events.ts           帧解析 / 校验（脏帧不崩）
  gateway.ts          连接 · 自动重连（指数退避+抖动）· 心跳 · 命令应答配对
  commands.ts         command.get_status / command.ping（其余本地硬拦截）
  session.ts          session_id / client_id 只读跟踪（绝不创建会话）
src/ui/
  adapter.ts          Event → Store 的**唯一**解释点（全前端只有这里 switch 事件类型）
  store.ts            UI 状态真相 + 订阅
src/live2d/
  controller.ts       加载 · 降级 · 渲染循环（只读 store）
  motions.ts          状态 → 语义动作/表情（纯数据）
  lip_sync.ts         WebAudio 嘴型包络（前端本地分析，后端零参与）
  adapter.ts          SDK 边界（换 SDK 只改这里）
src/main.ts           装配 + DOM 渲染
tools/                服务/构建/审计/自检/验收脚本
public/vendor/        live2dcubismcore.min.js（本地化，运行时不联网）
public/models/haru/   Live2D 模型（本地化，已剔除 Sound 引用）
```

## 3. 命令面（刻意收窄）

只开放：

- `command.get_status` —— 手动拉取快照（握手已自动带一次）
- `command.ping` —— 心跳

以下命令在 `commands.ts` 里**本地硬拦截，调用即抛错、绝不上网**：
`command.wake`、`command.interrupt`、`command.end_session`、`command.send_text`、
`command.set_character`、`command.set_voice`、`command.set_mode`。
（Stage 5 不开放高风险控制，UI 只观察。）

## 4. 状态映射（用户映射表的落点）

| 后端事件 | UI / Live2D 表现 |
|---|---|
| `state.idle` | 深待机动作 |
| `state.warm_idle` | 轻待机 |
| `state.active` | Voice 状态 = ACTIVE（对话中） |
| `wake.detected` | 唤醒动作 |
| `user.speech_start` | 倾听动作 |
| `assistant.thinking` | 思考动作 |
| `tts.speaking{phase:start}` | 说话动作 + **嘴型驱动开** |
| `tts.speaking{phase:stop}` | 嘴型停 |
| `assistant.interrupted` | **立刻闭嘴** + 中断动作 → 倾听 |
| `user.transcript.partial/final` | 转写流式显示 |
| `assistant.text.delta` | 助手文本流式显示 |
| `session.started/ended` | session_id 更新 |
| `client.connected/disconnected` | 客户端计数 |

三态显示优先级：**`state.*` 事件为权威**；握手/重连快照里的 `core.state` 是
粗粒度兜底（只会是 ACTIVE/IDLE，标 `snapshot` 来源）。因为状态机只在**迁移**时发事件，
重连后若一直无迁移，UI 会短暂显示粗粒度值，等下一次 `state.*` 自动纠正。

## 5. 嘴型（关键约束：后端不参与）

- 后端**不**为嘴型跑任何音频分析、不新增事件、不改协议 —— 前端零额外请求。
- 前端用 WebAudio `AnalyserNode` 分析**自己正在播放的** TTS 音频（RMS + 谱质心），
  经 attack/release 平滑得到 0..1 开口量。
- 当前 Gateway 不向浏览器转发音频，所以暂无真实音频源可接：`LipSync` 会走
  **程序化包络**（确定性音节起伏）作为兜底。真实音频可用时调用
  `lipSync.attachStream(mediaStream)` / `attachAudioElement(el)` 即自动切换，UI 无需改动。
- **没有用后端音频做二次分析**的方案，这是刻意的。

## 6. 构建与运行

```bash
cd clients/web
npm install
npm run typecheck          # tsc -p tsconfig.json
npm run build              # tsc + vite build → dist/
node tools/serve_dist.mjs 8090     # 静态托管（默认 8080，注意别撞占用端口）
```

浏览器打开 `http://<host>:8090/`，URL 参数：

- `?gateway=ws://127.0.0.1:8000/gateway/ws`（默认自动按当前 host 推导）
- `?kind=web|live2d`（默认 `web`，只影响握手时的标签）
- `?live2d=0` 关闭 Live2D（降级/排障），聊天链路不受影响
- `?model=models/haru/haru_greeter_t03.model3.json`

## 7. 验证工具

```bash
node tools/audit_boundary.mjs        # 边界审计：源码层 + 产物层，0 命中即通过
node tools/build_check.mjs           # 把自检脚本打成 Node 单文件
node .tmp/sdk_check.mjs --seconds=75 --kind=web --out=/tmp/report.json
bash tools/stage5_acceptance.sh      # 端到端编排：双客户端 + 真语音 + 断线重连
```

`tools/sdk_headless_check.ts` 在 Node 里跑**真实 SDK 模块**（gateway/events/adapter/store）
去打**真实 Gateway**，逐条断言连接、握手身份、capabilities、命令拦截、心跳 RTT、
事件映射、三态派生、断线重连、observer 不建管线。

## 8. 换 SDK / 换模型

- 换 Live2D SDK：只改 `src/live2d/adapter.ts`（实现同一个 `AvatarAdapter` 接口）。
- 换模型：放 `public/models/<name>/`，改 `?model=` 或 `controller.ts` 的默认值；
  动作/表情用**语义别名**（`motions.ts` 的 `MOTION_ALIASES` / `EXPRESSION_ALIASES`）解析，
  模型没有的动作会自动退化，不会报错。
- 模型/SDK 加载失败或超时 → 自动降级为 Canvas 角色，**聊天不受影响**。
- 协议升级（v2）：只改 `voice/protocol.ts` + `ui/adapter.ts`，UI 组件与 Live2D 不动。
