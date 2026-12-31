# Stage 5 — Web UI + Live2D 接入（Gateway / Event Protocol v1）

> 状态：**已交付并通过验收**（前端与后端彻底解耦；`clients/web/` 与 `docs/` 为新增，
> 未改动任何后端服务、未触碰 ASR/TTS/KWS/Pipecat/Gateway/EventBus 代码）。
>
> 验收证据目录：`/tmp/stage5/`（最终轮）、`/tmp/stage5-run1/`（首轮，含完整事件序列）

---

## 1. 目标与铁律

```
Web UI / Live2D
      ↓  （唯一通道）
Gateway / WebSocket  ws://<host>:8000/gateway/ws?kind=...
      ↓
Event Protocol v1（只读消费：state.* / user.* / assistant.* / tts.* / session.* / client.*）
      ↓
Voice Core ↓ ASR / LLM / TTS
```

**禁止项（已由机器审计保证，非人工承诺）**

| 禁止 | 状态 |
|---|---|
| UI 直接访问 supervisor | ✅ 0 命中 |
| UI 直接访问 8010 / 8021 / 8070 | ✅ 0 命中 |
| UI 直接读 `nvidia-smi` | ✅ 0 命中 |
| UI 读进程文件 / 操作进程 | ✅ 0 命中 |
| UI 发 HTTP 探测后端 | ✅ 0 命中 |
| Live2D 感知 TTS PID / GPU | ✅ 0 命中 |
| 前端写死后端内部实现 | ✅ 状态/端口/host 全部来自事件与握手 |

审计命令：`node tools/audit_boundary.mjs`（源码层 + 产物层双层扫描，含第三方打包结果）。

---

## 2. 前端 SDK 与产物

```
clients/web/
├── src/voice/            # 协议层（纯前端，不懂后端实现）
│   ├── gateway.ts   397  # WS 连接/握手/心跳/退避重连/请求-应答配对/simulateDrop()
│   ├── protocol.ts  147  # EventType 常量 + 类型 + 三态定义
│   ├── events.ts    103  # 帧解析（脏帧容错）+ describeEvent() 人类可读摘要
│   ├── commands.ts   42  # 命令面：仅 command.get_status / command.ping（白名单硬拦截）
│   └── session.ts   118  # 只读会话跟踪（session_id/client_id/代号/观察到的会话数）
├── src/ui/               # 唯一「解释」层
│   ├── adapter.ts   297  # 全前端唯一的 switch(event.type) 解释点 + 状态派生
│   └── store.ts     182  # 可订阅状态容器（无框架依赖）
├── src/live2d/
│   ├── controller.ts 260 # 渲染循环 + 状态机驱动 + 降级
│   ├── motions.ts    102 # 动作/表情映射表（唯一「动作名」硬编码处）
│   ├── lip_sync.ts   213 # 嘴型：WebAudio RMS+语音带 → 或程序化兜底包络
│   └── adapter.ts    272 # 降级用的 Canvas 角色
├── src/main.ts       202 # 组装 + 顶栏渲染（三态/转写/流式/TTS/会话/客户端/计数）
├── tools/
│   ├── serve_dist.mjs         62 # 静态托管（:8090）
│   ├── build_check.mjs        28 # 把两个 Node 测试打成单文件 ESM
│   ├── audit_boundary.mjs    148 # 边界审计（源码+产物）
│   ├── check_dom_ids.mjs      29 # 渲染字段 ↔ DOM 元素一致性（静默失效检查）
│   ├── sdk_headless_check.ts 298 # 真实 SDK × 真实 Gateway 的无头自检（24 项，含 SKIP 语义）
│   ├── adapter_event_test.ts 190 # UI 层合成输入测试（30 项）
│   └── stage5_acceptance.sh   60 # 端到端验收编排
└── public/
    ├── vendor/live2dcubismcore.min.js  # 207KB，本地化（无 CDN 依赖）
    └── models/haru/                    # 3.2MB / 20 文件，离线自洽（已剔除音频引用）
```

构建：`tsc` 全绿 → `vite build` 产出 **7.3MB**（含模型），其中 JS 共 ≈843KB
（gzip≈243KB：app 36KB / pixi 434KB / cubism 314KB / url 59KB）。

---

## 3. 协议消费面（字段以源码为准，非猜测）

握手（首帧 `system.ready`）：`client_id` / `session_id` / `role=observer`（服务端强制）/
`capabilities.commands=[command.get_status, command.ping]` / `capabilities.reserved_commands`
（7 条高风险命令）/ `status` 快照。

命令应答线格式：`type: "command.reply"`，载荷在 `data.{ok, error?, data?}`。

| 事件 | 真实 `data` 字段 | UI 用途 |
|---|---|---|
| `state.active/warm_idle/idle` | `{from,to,reason}` | 三态（**事件为准**） |
| `wake.detected` | `{keyword,score,provider,source}` | 唤醒动作 |
| `user.transcript.partial/final` | `{text}` | 转写流式/归档 |
| `assistant.thinking` | — | 思考动作 |
| `assistant.text.delta` | `{text}` | 流式拼接 |
| `assistant.text.done` | `{chars}` | 定稿归档 |
| `tts.speaking` | `{phase: start/stop}` | 说话状态 + 嘴型开关 |
| `assistant.interrupted` | `{source,mechanism,note}` | 立即闭嘴上动作 |
| `session.started/ended` | `{source,client}` | 会话跟踪（**只读**） |
| `client.connected/disconnected` | `{client_id,role,kind,observers_total}` | 客户端计数 |
| `tts.starting/ready/stopped` | — | 顶栏 TTS 生命周期 |

**三态策略**：快照仅作粗粒度兜底（`core.state` 只有 ACTIVE/非 ACTIVE），且 UI 明确标注
`source=snapshot`；一旦收到 `state.*` 事件即切换为 `source=event` 并永久以事件为准。

---

## 4. 动作映射（`motions.ts` 唯一硬编码处）

| 后端信号 | `live2dState` | 动作 |
|---|---|---|
| 无事件（深待机） | `deep_idle` | 低幅呼吸 |
| `state.idle` | `deep_idle` | 低幅呼吸 |
| `state.warm_idle` | `warm_idle` | 轻待机 |
| `state.active` / 兜底 ACTIVE | `idle` | 待机 |
| `wake.detected` | `wake` | 唤醒（抬头） |
| `user.speech_start` | `listening` | 倾听 |
| `assistant.thinking` | `thinking` | 思考 |
| `tts.speaking(start)` | `speaking` | 说话 + 嘴型开合 |
| `assistant.interrupted` | `interrupted` | **同帧闭嘴** + 中断动作（600ms 余韵，被任何 `state.*` 立即终止） |

职责分离：三态 = 环境态（`ambient`），说话/倾听/思考 = 活动态（`activity`），
`live2dState = activity ?? ambient`。嘴型由前端 WebAudio 驱动（后端零参与）。

---

## 5. 验收结果

### 5.1 无头 SDK 自检（真实模块 × 真实 Gateway）
`node .tmp/sdk_check.mjs --seconds=… --drop-at=…` → **24 项（C1–C23）**：
真握手 / 命令白名单（`command.wake` 被拒）/ 心跳 / **断线重连实测 512ms、代号 1→2** /
EventBus 健康 / 多客户端互见。其中 C19–C21 只由**承担断线注入**的 observer 断言，
未承担的 observer 记 **SKIP**（既不冒充通过、也不算失败）。

### 5.2 UI 层合成输入测试
`node .tmp/adapter_test.mjs` → **30/30 PASS**
覆盖：快照兜底 / 三态事件覆盖 / 唤醒 / 倾听 / 思考 / 说话 / 插话即时闭嘴 /
warm_idle / idle / 会话归档 / 观察者计数 / 未知事件容错 / 脏帧容错 / 错误计数 /
嘴型包络 / 禁用降级。

> ⚠️ 说明：该测试把事件**直接喂给** `ui/adapter.ts`，用于证明**前端解读**正确
> （含后端当前不发的分支）；它**不**代表后端会发这些事件。

### 5.3 边界审计与字段一致性
`node tools/audit_boundary.mjs` → **✅ 无违规**（源码层 + 产物层 0 命中）。
`node tools/check_dom_ids.mjs` → **✅ 全部命中**（`main.ts` 的 22 处 `set()` + 6 处 `el()`
与 `index.html` 的 33 个元素一一对应；`set()` 找不到元素是静默失败，施工中踩过一次）。

### 5.4 端到端验收（真语音）
`bash tools/stage5_acceptance.sh`（观察窗口 820s / 断线注入 @780s / 真语音 55s /
三客户端 A=web、B=live2d、prod_e2e，全部共享同一 session）

| observer | 结果 |
|---|---|
| **A**（`kind=web`，承担断线注入） | **23/24 PASS** —— 唯一失败 = C15 插话（§7.1 后端缺口） |
| **B**（`kind=live2d`，不注入断线） | **20/24 PASS + 3 SKIP**（C19–C21 不适用，明确标 SKIP） |

真实事件序列（A 侧，秒为窗口内相对时间）：

- `+0.0s client.connected`（`observers_total=1`）→ `+10.0s` **2**（B）→ `+18.4s` **3**（prod_e2e）
- `+21.3s wake.detected keyword=哈喽哈喽 provider=voice-kws`（全程 **7** 次）+
  **同刻** `state.active IDLE→ACTIVE (wake_kws)`
- `+18.6s session.started (pipecat_transport)` → `user.transcript.partial`×16 / `final`×19 /
  `assistant.thinking`×12 / **`assistant.text.delta`×73** / `text.done`×11 / `tts.speaking`×38
- `+73.6s session.ended` + `client.disconnected`（prod_e2e 下线，A 侧可见 → **互见**）
- `+125.5s state.warm_idle (user_idle_60s)`
- `+665.1s state.idle (user_idle_600s)` → `+665.8s tts.stopped (idle:user_idle_600s)`（**TTS 引擎卸载**）
- `+780.1s 强制断线（第 1 代）` → `+780.7s 重连成功 用时=512ms 新代次=2`
- B 侧同时证明：**A 的掉线/重连没有影响 B**（B `reconnects=0`；B 观测到 A 旧 client 下线、新 client 上线）

后端现场（`voicectl status` 验收前 → 后）：

| 项 | 验收前 | 验收后 | 结论 |
|---|---|---|---|
| TTS `launch_count` | 4 | **5** | 仅本次会话 +1 |
| ASR / KWS PID | 324052 / 362291 | **完全不变** | 未被 UI 触碰 |
| Voice Core | pid=412424 uptime 3.6h | pid=412424 uptime 3.8h | 未重启 |
| GPU used | 4463 MiB | **4463 MiB** | IDLE 后回落基线，无泄漏 |
| EventBus | dropped=0 errors=0 | **dropped=0 errors=0**（published=949） | 全程健康 |
| Voice 三态 | — | **IDLE** | 走完 IDLE→ACTIVE→WARM_IDLE→IDLE |

证据目录：`/tmp/stage5/`（最终轮）、`/tmp/stage5-run1..run3/`（历史轮次）。

---

## 6. 修复的真实缺陷（均由测试而非人工发现）

| # | 缺陷 | 影响 | 修法 |
|---|---|---|---|
| 1 | `simulateDrop` 写了不存在的字段（`intentionalClose`），`manualClose` 仍为 true | **断线不自动重连** | 改为 `manualClose=false` |
| 2 | 心跳 RTT 只在心跳路径统计 | 显式 ping 后 `lastRttMs` 不刷新 | 所有应答统一统计 |
| 3 | store 缺 `observers` 字段 | 多客户端数无法展示 | 补字段 + 写入 |
| 4 | session 视图从不写回 store | **UI 永远看不到 `session_id`** | adapter 内回写 |
| 5 | 三态 `ambient` 晚于 `sync()` 赋值 | UI 三态**慢一拍**（warm_idle 显示成 idle） | 先 ambient 再 setState |
| 6 | `fromSnapshot` 读不存在的 `gateway.session_id` | 重连后无法恢复 session_id | 改读 `sessions.active_session_id` |
| 7 | store 的 `generation/reconnects` 自指（把旧值回传给自己） | **UI「第 N 代 / 重连 N 次」永远是 0** | 由 Gateway 注入真实值 |
| 8 | `counters.observers` 有值但顶栏没有渲染 | 多客户端数看不到 | 补 DOM + 渲染 |
| 9 | `counters.errors` **没有任何写入点** | UI「错误」计数恒为 0，等于没有 | 协议外类型/脏帧计入 errors（协议内未映射不计），并接 gateway 解析失败告警 |

仪器侧修正：心跳断言位置（早于首个心跳，恒误判 0）、C21 断线基线采样过早
（把窗口内真实对话算到重连头上，必然误判）、自检 onState 未接线（store 代号恒 0 → C19 永远失败）、
以及若干断言字段名/类型错误。

---

## 7. 后端观测层的既有缺口（**只报告，Stage 5 未改**）

### 7.1 `user.speech_start` / `user.speech_end` / `assistant.interrupted` 线上**无源**

- `core/events/observer.py` 监听 `UserStartedSpeakingFrame` / `UserStoppedSpeakingFrame` /
  `InterruptionFrame`。
- 实际运行的管线发出的是 **`VADUserStartedSpeakingFrame` / `VADUserStoppedSpeakingFrame`**
  （`voice_agent_stage2.py` 自身即按此分支判断）。
- 实证：一次完整真语音对话（55s，含连续说话与打字机式播报）中，
  上述三类事件 **0 次**；而转写/流式/TTS 事件正常。
- 后果：UI 的「倾听」「插话立即闭嘴」两条映射在当前后端配置下**无法被真实触发**。
  代码路径已就绪（合成输入已验证正确），后端一旦补齐发出即自动生效。
- 另注：`InterruptionFrame` 在较新 Pipecat 中已改名为 `StartInterruptionFrame`，
  仅有合成注入的旧版测试能"通过"，这可能是历史上该分支被误判为可用的原因。

### 7.2 会话记录的铸造语义（实测，比 Stage 4 记录更准）

`register_client()` 在**没有开启中的会话**时才会 `begin_session()` 新铸一条记录；
若已有 `ended=false` 的会话，新连接（含 observer、含重连）只是**加入**它。

受控实验（2026-09-11 22:38 前后）：

| 条件 | 动作 | 结果 |
|---|---|---|
| 当前会话 `ended=false` | 连 3 次 observer（含 1 次强制断线重连） | `sessions_total` 恒为 4、`active_session_id` 不变 → **不铸** |
| 会话已结束（e2e `session.ended` 之后） | 重连 observer | `sessions_total` 3→4，新记录 `started_at`=重连时刻、`audio_client_id=null`、`turn_count=0` → **铸了一条空记录** |

即：**重连本身不建 session；但若那一刻没有开启中的会话，后端会铸一条空记录。**
UI 如实展示（`sessions.active_session_id`），前端 `observedSessions` 只由真实
`session.started` 事件递增 —— 故自检 C21 断言的是「前端不建 session」，
并把后端 `active_session_id` 的前后变化记进 detail 供人工判读。

> 修正 Stage 4 时期的旧结论：当时记录为「每个 WS 连接都 `begin_session()`」，
> 实测应为「仅当无开启会话时」。当初那次 `sessions 1→2` 应是恰好没有开启中的会话。

---

## 8. 复现

```bash
cd /opt/voice-agent/clients/web
node node_modules/typescript/bin/tsc -p tsconfig.json      # 类型检查
node node_modules/vite/bin/vite.js build                   # 打包
node tools/audit_boundary.mjs                              # 边界审计
node tools/check_dom_ids.mjs                               # 渲染字段 ↔ DOM 元素一致性
node tools/build_check.mjs                                 # 打测试包
node .tmp/adapter_test.mjs                                 # UI 合成输入 30 项
node .tmp/sdk_check.mjs --seconds=45 --drop-at=12           # 无头自检（真 Gateway）
node tools/serve_dist.mjs --port 8090                      # 静态托管
bash tools/stage5_acceptance.sh                            # 端到端验收（~14min）
```

> 端口 8080 已被既有 python3 服务占用，UI 使用 **8090**；未改动既有服务。

---

## 9. 未做 / 已知限制

1. **未做真实浏览器（Playwright/Chromium）验收**：下载在 40% 卡住，按用户指示跳过；
   Live2D 的**实际渲染**（模型加载、动作插值、嘴型）仅有类型检查 + 无头代码路径验证，
   未在真实浏览器中肉眼确认。建议后续在有浏览器的环境跑一次。
2. 快照三态是粗粒度的（`core.state` 只有 ACTIVE/非 ACTIVE），WARM_IDLE 只能靠事件；
   首次连接后若后端恰好处于 WARM_IDLE，UI 会先显示 IDLE 直到下一个 `state.*`。
3. 多客户端已实测共享同一 session（3 客户端 → `observers_total=3`），
   但未做「第二个浏览器不产生第二套 TTS/LLM」的浏览器级对照。
