# Stage 5.1 交付报告 —— 修复真实插话事件源 + Live2D 浏览器验收

日期：2026-09-12 · 环境：NAS（192.168.1.3）生产 Core + 真实 WebRTC 语音 + 真实 Gateway
范围：**只修 observer 的帧→事件映射缺口**；不改 Pipecat 真实打断时序、不改 VAD 参数、
不改 Pipeline 结构、不改 TTS stop 逻辑、不改 ASR/KWS/GpuManagerFacade/Supervisor/
ACTIVE-WARM_IDLE-IDLE/Gateway 协议语义。

---

## 1. 根因最终确认（实测，非推断）

### 1.1 修复前的映射指向了一个**线上根本不存在的帧**

observer 原监听 `UserStartedSpeakingFrame`。线上帧普查（12,578 条帧记录）显示：

| 帧 | 线上出现次数 |
|---|---|
| `VADUserStartedSpeakingFrame`（真实来源） | **20** |
| `VADUserStoppedSpeakingFrame`（真实来源） | **20** |
| `UserStartedSpeakingFrame`（原监听的帧） | **0** |
| 任意打断类帧（`InterruptionFrame` 等） | **0** |

→ `user.speech_start` / `user.speech_end` 缺事件源的根因确认：**映射错帧**，已修。

### 1.2 `assistant.interrupted` 的根因**更深**：线上不存在任何打断帧

帧普查覆盖 5 轮真人插话全过程，共 26 种帧类型、12,578 条记录，**打断类帧命中为零**
（`InterruptionFrame` / `StartInterruptionFrame` / `InterruptionWorkerFrame` 均从未出现）。

代码层面复核（Pipecat 1.8.1 安装包内）：
- 打断帧唯一产生路径是 `FrameProcessor.broadcast_interruption()`；
- 该方法的调用者只有 `LLMResponseUniversal`、`UserTurnProcessor`（turn strategies）、
  各外部 LLM 服务与 voicemail/DTMF/RTVI 处理器；
- 本项目 pipeline 实际组成为：
  `transport.input → kws_tap → vad(Silero) → vad_log → stt(Qwen3-ASR) → printer →
   state_gate → user_bridge → llm_processor → llm_printer → WholeRespAgg → tts → transport.output`
  —— **不含任何 UserTurnProcessor / turn strategy**，故无任何组件会广播打断。

**结论：`assistant.interrupted` 在本 pipeline 中没有真实事件源。** 这不是 observer 的缺陷，
observer 的 `InterruptionFrame` 映射保持就绪（一旦后端出现真实打断帧即自动生效）。
按本阶段约束「observer 只观察、禁止制造」，**未做任何伪造或补偿性发射**。

### 1.3 由此带来的真实行为（实测）

用户插话时，VAD 真实检测到、ASR 真实转写、LLM 真实开启新一轮，
但**当前 TTS 播报不会被打断**（`WholeRespAgg` 使一次回复整体合成后播出，无中断机制），
即：`tts.speaking` 会自然播到结束（实测插话后仍继续播放 10.8–15.6s）。

---

## 2. Frame → Event 映射（修复后）

| Pipecat 帧 | 事件 | 说明 |
|---|---|---|
| `VADUserStartedSpeakingFrame` | `user.speech_start` | **线上真实来源**；data: `{source:"vad", frame, start_secs}` |
| `VADUserStoppedSpeakingFrame` | `user.speech_end` | **线上真实来源**；data: `{source:"vad", frame, stop_secs}` |
| `UserStartedSpeakingFrame` | `user.speech_start` | 兼容旧帧，data `source:"pipecat-legacy"` |
| `UserStoppedSpeakingFrame` | `user.speech_end` | 兼容旧帧 |
| `InterruptionFrame` | `assistant.interrupted` | 保留就绪；**线上当前无源**（见 §1.2） |

### 三层去重（对应「不得重复事件」要求）

1. **同帧实例**：同一 `frame.id` 重复 push 只发一次（原有能力）。
2. **广播兄弟帧**：`broadcast_frame()` 会生成上下行两个实例（互为 `broadcast_sibling_id`）→
   只发先到的那一个。*实测本 pipeline 只有 DOWNSTREAM 一份到达 observer（upstream 共 1 条/12578），
   该层为防御性设计，已由单测证明有效。*
3. **跨帧族兼容窗口**（`SPEECH_COMPAT_WINDOW_MS=750ms`）：VAD 帧与旧帧若描述同一次说话，
   只发一次；**同族重复不抑制**（真实事件，如两次独立唤醒）。
   打断另用 250ms 同族窗口 `INTERRUPT_COALESCE_MS`，保证「一次真实打断只发一次」。

---

## 3. 真人插话验收（真实语音，5 轮）

工具：`tools/stage51_bargein_e2e.py`（真 WebRTC 客户端 + 真 Gateway WS 观察者；
**事件驱动注入**：收到 `tts.speaking{phase:start}` 立即注入真人插话录音）。
音频：真人录音 `/tmp/rec/audio_1043b9ebcaa7.wav`（问句段）+
`/tmp/rec/audio_683115a4d42c.wav`（插话段），增益 ×2。

| 轮 | TTS 开始(注入前 s) | 注入后检测到真人说话(s) | 打断帧 | TTS 自然停(s) |
|---|---|---|---|---|
| 1 | 6.07 | **0.114** | 无 | 10.780 |
| 2 | 7.50 | **2.714** | 无 | 12.068 |
| 3 | 6.55 | **2.739** | 无 | 15.618 |
| 4 | 6.58 | **2.784** | 无 | 11.558 |
| 5 | 6.99 | **2.852** | 无 | 13.106 |

- **真人插话被真实检测到：5/5** ✅（`user.speech_start` 线上真实出现，来源帧 `VADUserStartedSpeakingFrame`）
- `assistant.interrupted` 线上出现：**0/5** ❌ —— 原因是后端无打断源（§1.2），非前端问题
- 「TTS 播放停止/被打断」：**未发生**（自然播完）；这是当前后端的真实行为，未做掩盖

### 去重硬证据（帧 ↔ 事件 1:1）

| 帧（去重后） | 事件 | 数量 |
|---|---|---|
| `VADUserStartedSpeakingFrame` | `user.speech_start` | 20 → **20** |
| `VADUserStoppedSpeakingFrame` | `user.speech_end` | 20 → **20** |
| `BotStartedSpeakingFrame` | `tts.speaking` | 20 → 40（20 start + 20 stop） |
| 打断类帧 | `assistant.interrupted` | 0 → 0 |

→ **无重复、无漏发**；`user.speech_start` 由修复前的「0 次」变为「与真实 VAD 事件严格 1:1」。

---

## 4. 修改文件

| 文件 | 变更 |
|---|---|
| `core/events/observer.py` | 帧映射修复（VAD 帧为真实来源 + 旧帧兼容）+ 三层去重 + 计数器 |
| `core/events/frame_trace.py` | **新增** 帧普查仪器（诊断用，默认不启用） |
| `core/controller/bootstrap.py` | 仅在 `VOICE_FRAME_TRACE` 设置时挂载普查观察者；默认行为不变 |
| `tools/stage51_observer_test.py` | **新增** 映射/去重自检（12 项，用真实 `broadcast_frame` 生成兄弟帧） |
| `tools/stage51_bargein_e2e.py` | **新增** 真人插话验收工具（事件驱动注入） |

未改动：前端 `clients/web/**`、Gateway、VAD 参数、Pipeline 结构、TTS/ASR/KWS、
GpuManagerFacade、Supervisor、状态机、协议语义。

---

## 5. 回归结果

| 项 | 结果 |
|---|---|
| `stage51_observer_test.py`（映射+去重） | **12/12 PASS** |
| `stage2_selftest.py`（Stage 2 老自检，向后兼容） | **43/43 PASS** |
| ASR PID | **324052 不变**（`launch_count.asr=0`，全程未重启） |
| KWS PID | **362291 不变** |
| TTS 实例 | **单进程 580027**（`launch_count.tts=1`，无第二套 TTS） |
| EventBus | `published=372  dropped=0  errors=0` |
| 状态机 | ACTIVE → WARM_IDLE 正常迁移；KWS queue `dropped=0 reconnects=a0/e0` |
| ASR/TTS 健康 | `:8010 → 200`、`:8021 → 200` |

---

## 6. Live2D 真实浏览器验收（需人工肉眼确认 —— **提醒事项**）

服务端已预检通过（可随时开浏览器）：

| 预检项 | 结果 |
|---|---|
| 静态托管 | `:8090` HTTP 200（pid 446488 常驻） |
| Live2D 核心库 | `/vendor/live2dcubismcore.min.js` 200（207 KB） |
| 模型资源 | `models/haru/*.moc3`、`*.model3.json`、`expressions/*.exp3.json` 全部 200 |
| Gateway 通道 | 前端默认 `ws://<当前host>:8000/gateway/ws`，无 Origin 限制 |
| 事件通道（等价验证） | 本阶段验收客户端即以 `kind=web` 观察者身份经真实 Gateway 收到 `user.speech_start` ×20 —— **与浏览器同一条数据通路** |
| 嘴型/动作驱动 | 事件驱动（`tts.speaking` → 说话动作+嘴型），不依赖本地播放音频 |

**打开地址：`http://192.168.1.3:8090/`**（本机/NAS 上亦可 `http://127.0.0.1:8090/`）
（可选参数：`?gateway=ws://192.168.1.3:8000/gateway/ws`）

人工确认清单：
1. 页面正常加载；
2. 自动连接 Gateway（右上/状态区出现 `client.connected` / `system.ready`）；
3. Live2D 模型实际显示（haru）；
4. idle 动作正常；
5. thinking 状态正常（对麦说话 → `assistant.thinking`）；
6. TTS speaking 时嘴型有变化；
7. 插话后嘴型/说话动作**立即停止** ⚠️ **此项当前无法通过事件触发**：后端不发 `assistant.interrupted`
   （§1.2），嘴型会在 `tts.speaking{phase:stop}`（自然播完）时停止；
8. Gateway 断线后 UI 有状态提示并能自动重连（可 `voicectl restart` 制造断线）。

⚠️ 无可用浏览器：本机未安装 Chromium/Playwright/Puppeteer，且先前 Chromium 下载卡在 40%，
故**实际渲染的肉眼验收未完成**，需人工执行（本机无头代码路径 + 类型检查已在 Stage 5 通过）。

---

## 7. session 空记录

按指令**本阶段不修**（避免混入额外变量），仅记录：重连后可能产生 `turn_count=0` 的空 session。
实测本阶段 5 轮结束 `sessions_total=2`。

---

## 8. 封板判断

- Stage 5.1 **目标 1（修映射 + 去重）达成**：`user.speech_start/end` 线上真实、严格 1:1、无重复。
- **目标 2（真实打断）未达成，且非本阶段所能达成**：线上不存在打断帧源；
  在不违反「禁止伪造打断 / 不改 Pipecat 时序」的前提下无法让 `assistant.interrupted` 真实出现。
- 因此：**Stage 5 暂不能以「插话链路完整」封板**。建议下一步（新阶段，需授权改 Pipeline 组成）：
  接入 Pipecat 官方打断路径（`UserTurnProcessor` + turn strategy，令用户说话时广播原生打断），
  而非在 observer 内伪造事件。

## 9. 复现命令

```bash
cd /opt/voice-agent
.venv/bin/python tools/stage51_observer_test.py     # 12/12
.venv/bin/python tools/stage2_selftest.py          # 43/43
# 帧普查（可选）：以 VOICE_FRAME_TRACE=<可写路径> 重启 Core 后
.venv/bin/python tools/stage51_bargein_e2e.py --rounds 5 \
  --question-wav /tmp/rec/audio_1043b9ebcaa7.wav --question-from 0 --question-dur 12 \
  --barge-wav /tmp/rec/audio_683115a4d42c.wav --barge-from 26 --barge-dur 8 --gain 2
```
