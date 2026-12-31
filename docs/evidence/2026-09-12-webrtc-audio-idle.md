# WebRTC 音频「长静默后第一句」修复验收（Stage 5.4，2026-09-12）

## 1. 根因（源码级）

1. **谁打印** `Disabling receiver for audio track after 2.56s idle` →
   `pipecat/transports/smallwebrtc/connection.py:205`，类内方法 `SmallWebRTCTrack._idle_watcher`。
   阈值是**常量 2.0s**（`self._idle_timeout = 2.0`），日志里的 2.56s 是**检查时刻实测的空闲时长**
   （watcher 每 2.0s 醒一次，历史 253 条记录的实测值为 2.00–4.00s）。
2. watcher 命中后做两件事：`receiver._enabled = False` + `discard_old_frames()`（丢弃队列旧帧）。
   这里的 `receiver` 是 **aiortc 的 `RTCRtpReceiver`**。
3. **丢音频发生在 aiortc 包处理层**：`aiortc/rtcrtpreceiver.py:458`
   `if not self._enabled: return` —— receiver 被禁用期间，**入站 RTP 包被直接丢弃**，
   不进解码、不进轨道队列。重新打开只发生在下一次 `SmallWebRTCTrack.recv()`（transport 每 2s 轮询一次；
   静默期 `wait_for(...,timeout=2.0)` 会超时并重入）。
4. 结论：静默（对端停发）≥2s 后，**下一句话开头的若干包被静默丢掉**，直到 receiver 被重新打开
   —— 这就是「第一次说话只是唤醒链路、第二次才成功 / 唤醒词开头丢失」。
   与 KWS 灵敏度、唤醒词、ASR 算法**无关**；与 ACTIVE/WARM_IDLE/IDLE 语义**无关**。

历史证据：Core 日志 `Disabling receiver` 253 次、`No audio frame received` 87 次
（其中 **43 次发生在活跃会话内**、成串每 2s 一条 = 对端停发时段）。

## 2. 修复

| 文件 | 改动 |
|---|---|
| `core/audio_receiver.py`（新增） | monkey-patch `SmallWebRTCTrack`（不改 site-packages）：音频轨道 `_idle_timeout=∞` + 停用 `_idle_watcher` → **receiver 常驻**；每轨一个 10Hz watchdog 兜底（外部若 disable，≤100ms 内重新打开）；状态日志 |
| `voice_agent_stage2.py` | 启动即 `install_audio_receiver_guard()`（`AUDIO_RECEIVER_GUARD=0` 可关） |
| `services/kws/audio_tap.py` | 重连加固：首重试 1.0s→**0.2s**；新增 `[KWS] audio resumed` 日志（断线期间音频留在队列，恢复越快越不会挤掉唤醒词开头） |

## 3. 诊断日志（只打状态变化，不逐帧）

`[AUDIO] receiver guard installed (audio track)` / `receiver active` / `receiver idle (no audio for N s)` /
`receiver disabled (external) → re-enabling` / `receiver resumed (n=…)` / `first_audio_after_idle gap=…s` / `receiver closed`
`[KWS] audio resumed (reconnects=…)`

## 4. 实测

**A/B 单元（`tools/audio_receiver_ab.py`，确定性）**
```
无守卫: receiver=DISABLED      ← 库 _idle_watcher 在 2.00s 后关掉
有守卫: receiver=enabled
PASS —— 守卫确实阻止了 idle-disable
```

**真实会话 + 完全停发 RTP（`tools/audio_idle_probe.py`）**

| 用例 | 空档 | 结果 |
|---|---|---|
| T1 | 5s | `[AUDIO] first_audio_after_idle gap=5.03s`（首帧 0 延迟）；随后正常转写并回答 |
| T2 | 60s | `gap=60.03s`（首帧 0 延迟）；正常转写并回答 |
| T3 | 600s | 空档全程 receiver **保持 enabled**（仅 `receiver idle`，无 disable）；但**连接本身**在静默 ~5min 时被关闭（`Connection state changed to: closed`）→ 会话结束，之后无音频属定义如此；真实浏览器保持麦克风上行时不会出现「零 RTP 5 分钟」 |
| T4 | — | 连续 3 轮对话（T1 + T3×2）verdict 全 OK |
| T5 | — | barge-in：speech_start→interrupted→tts_stop **636ms**，verdict OK |

> 注：本机唤醒词为 `小酒馆`；探针用的录音片段不一定含该词，故 T1/T2 是经 WARM_IDLE/ACTIVE 直接派发回答，
> T3 处于 IDLE 时按三态设计被抑制（属状态机语义，本阶段不改）。音频链路本身均有 `first_audio_after_idle` 证据。

## 5. 开销 / 回滚

- 开销：每音频轨 1 个 10Hz watchdog 任务（轨道关闭即退出）；**不产生额外网络流量**、不发送假音频、
  不重连、不改采样；receiver 常驻 = 与修复前「非空闲期」完全相同的包处理路径。
- 回滚：`AUDIO_RECEIVER_GUARD=0` 重启 Core；或删除 `voice_agent_stage2.py` 的 install 调用与 `core/audio_receiver.py`。
