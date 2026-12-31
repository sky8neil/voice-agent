# Stage 5.2 交付报告 —— 接入 Pipecat 原生插话链路（真 barge-in）

日期：2026-09-12 · 环境：NAS（192.168.1.3）生产 Core + 真实 WebRTC + 真实 Gateway
目标：用 Pipecat 1.8.1 **官方 turn-taking / interruption 机制**接通真 barge-in；
**禁止** observer 自造打断、禁止自己调 TTS stop。

---

## 0. 结论摘要

| 验收项 | 结果 |
|---|---|
| InterruptionFrame 真实出现 | ✅ 5/5（本轮验收连接 15 次，全部 `src=PipecatUserTurn`） |
| assistant.interrupted 5/5 | ✅ 5/5 |
| VAD 起点 → InterruptionFrame | ✅ **2–5ms（均值 2ms）** |
| TTS 被打断后继续播 | ✅ **0 帧音频**（打断后 3s 内），旧回复不再续播 |
| 用户新话进入 ASR/LLM → 新回复 | ✅ 5/5（每轮 new_transcript=1, new_reply=1） |
| 重复 emit | ✅ 无（20 VAD 起点 ↔ 20 speech_start ↔ 20 speech_end；15 打断 ↔ 15 interrupted） |
| 第二套 TTS | ✅ 无（单进程单端口；本轮按需唤醒 1 次） |
| ASR / KWS PID | ✅ 不变（324052 / 362291） |
| EventBus dropped/errors | ✅ 0 / 0 |
| IDLE 生命周期 | ✅ 正常（ACTIVE → WARM_IDLE `user_idle_60s`；TTS 休眠后 GPU 回落 3137MiB free） |

未使用已废弃的 `PipelineParams.allow_interruptions`（全仓仅我的注释里出现该字符串，代码未使用）。

---

## 1. 修改文件

| 文件 | 变更 | 说明 |
|---|---|---|
| `core/controller/processors/user_turn.py` | **新增** | `build_user_turn_processor()`：装配官方 UserTurnProcessor + start/stop 策略；失败返回 None 自动降级 |
| `voice_agent_stage2.py` | +2 行 | import + `user_turn = build_user_turn_processor()`；pipeline 列表 `stt, printer` 之后插入 |
| `core/events/observer.py` | 单源规则 | 新增 `_vad_seen` / `suppressed_legacy`：见过 VAD 帧后，旧 `User*` 帧一律视为**回声**丢弃 |
| `tools/stage52_turn_interruption_test.py` | **新增** | 隔离 Pipeline 测试（合成注入 VAD 帧） |
| `tools/stage51_observer_test.py` | +S8d | 证明「迟到的 turn 回声帧」不产生额外事件；S4 前加 `reset_dedup()` 代表无 VAD 的会话 |
| `tools/stage51_bargein_e2e.py` | 修归因 | `wait_for(..., since=)`：打断帧可能早于 speech_start 抵达，顺序等待会漏事件 |

未触碰：VAD 参数、ASR、KWS、TTS 服务、state_gate、user_bridge、LLM 处理器、Facade、Supervisor、Gateway/Event Protocol、三态机。

---

## 2. 实际采用的 Pipecat API（1.8.1）

```python
from pipecat.turns.user_turn_processor import UserTurnProcessor
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.turns.user_start import VADUserTurnStartStrategy
from pipecat.turns.user_stop import ExternalUserTurnStopStrategy

UserTurnProcessor(
    user_turn_strategies=UserTurnStrategies(
        start=[VADUserTurnStartStrategy()],        # enable_interruptions 默认 True
        stop=[ExternalUserTurnStopStrategy()],     # timeout=0.5, wait_for_transcript=True
    ),
    name="PipecatUserTurn",
)
```

官方内部链路（源码核对）：
`VADUserTurnStartStrategy.process_frame` → `trigger_user_turn_started()`
→ `UserTurnController._trigger_user_turn_start()`（若 `_user_turn` 已开则**跳过**，天然去重）
→ `UserTurnProcessor._on_user_turn_started()` → `params.enable_interruptions` 为真
→ **`broadcast_interruption()`** → `InterruptionFrame`（双向广播）
→ `BaseOutputTransport`：`sender.handle_interruptions()` 清空播放缓冲
→ `TTSService._handle_interruption()` 丢弃当前音频上下文。

**stop 侧为什么不省**：只给 start 策略时，turn 只能靠 5s watchdog 关闭，而 controller 在 turn 未关时**拒绝新的打断** → 5s 内的连续插话不会被打断。`ExternalUserTurnStopStrategy` 是官方「外部信号」实现，只读既有转写帧（不引入新检测模型、不改 VAD），把 turn 在转写后约 0.5–1s 正常关闭，插话才可重复生效（隔离测试场景 2 已验证）。

---

## 3. Pipeline 新旧结构

**Stage 5.1（旧）**
```
input → kws_tap → vad → vad_log → stt → printer → state_gate → user_bridge
      → llm_processor → llm_printer → WholeRespAgg → tts → output
（无任何 turn processor ⇒ 无人 broadcast_interruption ⇒ 打断帧恒为 0）
```

**Stage 5.2（新）**
```
input → kws_tap → vad → vad_log → stt → printer
      → 【PipecatUserTurn】← 新增（官方 UserTurnProcessor）
      → state_gate → user_bridge → llm_processor → llm_printer → WholeRespAgg → tts → output
                              ↑ 打断帧双向广播，下游 output/TTS 原生响应
```
放置理由：必须同时看到上游 VAD 帧（VADProcessor 发起、STTService 基类继续下发）与 STT 的 `TranscriptionFrame`。

---

## 4. 隔离测试（上线前）

`tools/stage52_turn_interruption_test.py` —— 合成 Pipeline（不连生产、不碰外部服务）：**10/10 PASS**

- 一次 VAD 起点 → 恰好 1 个 InterruptionFrame（同时广播 UserStartedSpeakingFrame）
- 转写后 turn 正常关闭 → 下一次 VAD 起点 → 第 2 个 InterruptionFrame
- turn 未关时的连续 VAD 起点 → 只有 1 个打断（官方 controller 去重）
- 无 VAD 帧 → 0 个打断
- 帧不被吞：TextFrame/TranscriptionFrame 原样透传，无意外帧类型（introduced=[]）

回归：`stage2_selftest` **43/43 PASS**、`stage51_observer_test` **13/13 PASS**。

---

## 5. 五次真人插话结果（生产真实语音）

| 轮 | 用户插话检测 | assistant.interrupted | 打断后新转写 | 新回复 | 判定 |
|---|---|---|---|---|---|
| 1 | 2.728s | 2.730s | 1 | 1 | ✅ OK |
| 2 | 2.708s | 2.710s | 1 | 1 | ✅ OK |
| 3 | 2.733s | 2.736s | 1 | 1 | ✅ OK |
| 4 | 2.761s | 2.763s | 1 | 1 | ✅ OK |
| 5 | 2.753s | 2.755s | 1 | 1 | ✅ OK |

（时间为「注入插话音频后」的秒数；`OK=5 检测到真人说话=5 观测到打断=5`）

单轮事件链（实测事件序列）：
`user.speech_start → assistant.interrupted → tts.speaking(stop) → user.speech_end → user.transcript.final → assistant.thinking → text.delta… → assistant.text.done → tts.speaking(start/新回复)`

---

## 6. 打断延迟（帧级硬证据）

本轮验收连接：20 个 VAD 起点 → 15 次 InterruptionFrame（5 次被官方 controller 在 turn 内去重）。

- **VAD 起点 → InterruptionFrame：最小 2ms / 最大 5ms / 均值 2ms**
- 打断前音频活跃的 5 次（真实「说话中插话」）：最后音频帧在打断前 15–30ms，之后**3 秒内 0 帧音频**
- 打断后下一帧音频出现在 **+3.58s ~ +8.06s**，且属于**新一轮播报**（不是旧回复续播）
- 全程 15 次打断的「打断后 3s 内音频帧总数 = 0」→ **TTS 不再继续播 10–15 秒**（对比 5.1：插话后仍继续播 10.78–15.62s）

伴生正向证据：本连接 `assistant.thinking` 29 / `assistant.text.done` 21 → 8 条回复在流式中被放弃，即被打断的回复**不再合成播出**。

---

## 7. 是否影响原 ASR / LLM / TTS 时序

**结论：无结构性影响。**

| 指标 | 5.1（无处理器） | 5.2（含处理器） |
|---|---|---|
| 派发延迟 ASR final → LLM req | **0.00s**（n=19） | **0.00s**（n=8） |
| LLM 首 token | 1.62s 均值（0.17–3.27s） | 2.29s 均值（1.80–2.51s） |

- 派发延迟两窗口**精确为 0.00s** → 新增处理器没有给 ASR→LLM 链路加任何延迟。
- LLM 首 token 差异落在 5.1 自身波动区间内（LLM 为外部服务）。
- 帧级「ASR final→LLM start」中位：5.1 = 88ms，5.2 = 12ms（同量级，5.2 更小）。
- 只有 VAD 帧被 STT 消费（`qwen_realtime_stt.py` 仅 isinstance VAD 两帧）；TTS 仅处理 `OutputTransportMessageFrame`；**没有任何处理器消费新增的 `UserStarted/StoppedSpeakingFrame`** → 新帧为纯回声。
- 反向印证：5.1 里「LLM start→首音频」中位仅 24ms，是因为**旧回复一直在播**，所以「下一帧音频」几乎总属于上一轮；5.2 打断清音后出现真实静音段，新音频要等新回复合成（中位 3.5s）——这正是插话生效的表现，不是链路变慢。
- 观察到的差异：问句→TTS 起播 6.1–7.5s（5.1）→ 9.2–10.3s（5.2）。归因：ASR/LLM 服务自身波动（首 token 分布已含）+ 本轮 TTS 曾被 GPU 生命周期休眠后唤醒（首轮合成为冷启动）。派发延迟 0.00s 说明非本次改动引入。

---

## 8. 完整生命周期回归

| 项 | 结果 |
|---|---|
| ASR | pid=324052 **不变**（`launch_count.asr=0`，全程未重启） |
| KWS | pid=362291 **不变**，`kws_events=up`，`wakes=14` |
| TTS | **单实例**（单 8021 监听、单 tts-server 进程）；运行期按需唤醒 1 次；结束后 `user_idle_60s` 正常休眠 `READY→STOPPING→STOPPED`，GPU 回落 3137MiB free |
| EventBus | `published=387 dropped=0 errors=0` |
| 三态机 | `ACTIVE → WARM_IDLE reason=user_idle_60s` ✅；`queue=0/64 dropped=0 reconnects=a0/e0` |
| 事件去重 | 20 VAD 起点 → 20 `user.speech_start` → 20 `user.speech_end`；22 个 `UserStartedSpeakingFrame`（处理器回声）→ **0 个额外事件** |
| 自检 | 43/43、13/13、10/10 全绿 |
| 生产态 | `voicectl restart` → Core 592172，**无 `VOICE_FRAME_TRACE`**（普查仅验收期启用） |

---

## 9. 语义变更说明（唯一需要知悉的变更）

`UserTurnProcessor` 的 turn 开关语义是新增的：**用户说完（转写到达）后约 0.5–1s，turn 关闭**。

- 影响面：仅该处理器内部的 turn 开关 + 广播 `UserStarted/StoppedSpeakingFrame`（回声，observer 已丢弃）。
- **业务 end-of-speech 语义未变**：何时调用 LLM 仍由 `state_gate` / `user_bridge` 决定（派发延迟 0.00s 为证）。
- 该变更不可省：turn 不关闭 → 后续插话不会被官方 controller 放行（隔离测试场景 2 已验证）。

---

## 10. 未做（按指令停止）

- 不处理空 session 记录（`sessions_total` 仍有空会话，仅记录）
- 不做手机 App
- 不动 ASR/KWS/Facade/Supervisor/Gateway/Event Protocol

## 11. 复现

```bash
# 隔离测试（不连生产）
cd /opt/voice-agent && .venv/bin/python tools/stage52_turn_interruption_test.py

# 自检
.venv/bin/python tools/stage2_selftest.py
.venv/bin/python tools/stage51_observer_test.py

# 真人插话 5 轮（真实 WebRTC + Gateway）
.venv/bin/python tools/stage51_bargein_e2e.py --rounds 5 \
  --question-wav /tmp/rec/audio_1043b9ebcaa7.wav --question-dur 12 \
  --barge-wav /tmp/rec/audio_683115a4d42c.wav --barge-from 26 --barge-dur 8 \
  --gain 2 --out /tmp/stage51/bargein_52_5round.json
```
证据：`/tmp/stage51/bargein_52_5round.json`、`frame_trace2.jsonl`（帧普查）、
`analyze_52.py` / `analyze_52_rounds.py` / `timing_compare2.py` / `chain_compare.py`
