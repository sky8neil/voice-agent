# 运维手册（Voice Agent）

> 主机：NAS `192.168.1.3`（Debian 13）｜ 项目：`/opt/voice-agent` ｜ 采集方式：对运行中主机实测
> **本文 = 当前状态 + 操作方式的唯一权威**。与其它文档冲突时以本文为准。

---

## 1. 服务清单

| 服务 | 端口 | 用户 | 管理方式 | 谁负责生命周期 |
|---|---|---|---|---|
| **Voice Core / Gateway** | 8000（`0.0.0.0`） | neilxu（root 经 `su` 包装） | **非 systemd** | `voicectl start/stop/restart` |
| **ASR**（vLLM Qwen3-ASR） | 8010（`0.0.0.0`，历史遗留未收紧） | neilxu | **非 systemd** | Core 的 GpuWorkerSupervisor（**永不自动卸载**） |
| **TTS**（qwentts-cpp Q8） | 8021（`127.0.0.1`） | neilxu | **非 systemd** | 同上（**IDLE 时卸载**） |
| **KWS**（唤醒词） | 8070（`127.0.0.1`） | voicekws | **systemd**（enabled） | systemd |
| Web UI 静态托管 | 8090（`0.0.0.0`） | root | 手工 node 进程 | 人工（`node tools/serve_dist.mjs 8090`） |

**控制入口**（loopback-only，非本机来源 `403`）：
```
GET  /control/gpu-worker/health | /control/gpu-worker/status
POST /control/gpu-worker/start/{asr|tts} | /control/gpu-worker/stop/{asr|tts}
```
⚠️ GPU worker 启停**只能由 Core 发起**（跨进程会被 auto_recover 撤销）。

---

## 2. 访问地址（局域网）

| 用途 | 地址 |
|---|---|
| 语音对话 | `http://192.168.1.3:8000/client/`（点 Connect → 说「哈喽哈喽」→ 提问） |
| 数字人 / 状态 | `http://192.168.1.3:8090/`（观察端；URL 参数 `?kind=live2d`、`?live2d=0` 降级） |
| 只读状态 JSON | `http://192.168.1.3:8000/gateway/status` |
| 外网（tailnet） | 同上，IP 换 `10.243.131.107`（WireGuard 侧 `10.77.0.2`） |

---

## 3. 常用命令

```bash
cd /opt/voice-agent
./scripts/voicectl status              # 一屏：三态/Core/Gateway/ASR/TTS/KWS/Session/GPU/EventBus
./scripts/voicectl doctor              # 体检
./scripts/voicectl restart             # 只重启 Core（不动 ASR/KWS/TTS）
./scripts/voicectl start | stop        # 整套启停（stop --kws --yes 才停 KWS）
./scripts/voicectl logs <core|tts|asr|kws|launch|all> [-n N] [-f]

systemctl status voice-kws             # KWS（唯一 systemd 组件）
systemctl restart voice-kws

# 自检（不连生产）
.venv/bin/python tools/stage2_selftest.py            # 43 项
.venv/bin/python tools/stage51_observer_test.py      # 13 项
.venv/bin/python tools/stage52_turn_interruption_test.py  # 10 项（隔离 pipeline）

# 插话验收（真实 WebRTC + Gateway）
.venv/bin/python tools/stage51_bargein_e2e.py --rounds 5 \
  --question-wav /tmp/rec/audio_1043b9ebcaa7.wav --question-dur 12 \
  --barge-wav /tmp/rec/audio_683115a4d42c.wav --barge-from 26 --barge-dur 8 \
  --gain 2 --out /tmp/stage51/bargein.json

# 前端构建/审计
cd clients/web && npm run typecheck && npm run build && node tools/audit_boundary.mjs
```

**日志位置**：Core `/mnt/1T/voice-agent.log` ｜ ASR `/mnt/1T/vllm-serve.log` ｜
TTS `/opt/qwentts-cpp/logs/main-8021.log` ｜ KWS `journalctl -u voice-kws` ｜ GPU 启动 `/mnt/1T/gpu-worker-launch.log`

---

## 4. 三态与"看着像坏了其实正常"

```
ACTIVE ──60s 无语音──► WARM_IDLE ──再 600s──► IDLE
```
| 现象 | 真相 |
|---|---|
| `Voice 状态 IDLE` | ✅ 正常休眠（不是宕机）。说唤醒词自动回 ACTIVE |
| `TTS STOPPED`、8021 未监听 | ✅ IDLE 已卸载 TTS（省 ~2.4GB）；下次唤醒自动拉起（≈3s 内可听见回复） |
| GPU free ≈3.1–4.1GB | ✅ IDLE 基线；ACTIVE 时 free 仅 ~800MiB |
| `sessions_total` 比预期多、`turn_count=0` | ✅ 无开启会话时新连接会铸一条空记录（已知行为，见 CHANGELOG Stage 5 §7.2） |
| 说话没反应 | ❓ 90% 是**没说唤醒词**「哈喽哈喽」（没说 → ASR 结果被 state_gate 挡在 LLM 外） |
| 8090 打不开 | ⚠️ UI 托管进程掉了：`cd /opt/voice-agent/clients/web && node tools/serve_dist.mjs 8090 &` |

**异常信号**（要查）：出现 **2 个同类 GPU 进程**（重复实例）/ `tts_state=STOPPING` 长期不收敛 /
`sigkill_used>0` 增长 / `settle_timeout_count>0` 增长 / EventBus `dropped>0`。

---

## 5. 配置（`/opt/voice-agent/.env` 关键项）

```
# GPU / 生命周期
GPU_SUPERVISOR_ENABLED=1   GPU_SUPERVISOR_CONTROL_ALLOW=tts,asr   GPU_SUPERVISOR_AUTO_RECOVER=1
TTS_IDLE_SLEEP=1           TTS_WAKE_WAIT_ENABLED=1  TTS_WAKE_WAIT_S=40
TTS_SETTLE_BEFORE_START=1  TTS_SETTLE_MAX_WAIT_S=5  TTS_SIGKILL_ONCE=1
ASR_SIGKILL_ONCE=0         # ASR 永不被 SIGKILL（只等，超时置 STOPPING 软失败）
# 端口 / 进程
ASR_PORT=8010  TTS_PORT=8021  KWS_ENABLED=1
ASR_LAUNCH_CMD=bash /home/neilxu/vllm-serve.sh     # 真实参数在脚本里
TTS_LAUNCH_CMD=bash /opt/qwentts-cpp/start-q8-logged.sh
# 状态机
KWS_ACTIVE_IDLE_SECONDS=60   KWS_WARM_IDLE_SECONDS=600
# LLM（远程，Key 见 .env 本体）
LLM_BASE_URL=https://opencode.ai/zen/go/v1   LLM_MODEL=qwen3.7-plus   LLM_DISABLE_THINKING=true
```
**唤醒词**：`哈喽哈喽`（双词整句，必须连说两遍）｜ `keywords_score=2.0`（工作区间 1.5–3.5，**默认 1.0 会漏检**）
｜ `keywords_threshold=0.25` ｜ 配置 `/opt/voice-kws/config/config.yaml`

---

## 6. 回滚 / 开关

**关功能（只改 `.env` + `voicectl restart`，不动代码）**
```
TTS_IDLE_SLEEP=0              # 关 IDLE 自动卸 TTS
TTS_SETTLE_BEFORE_START=0     # 关启动前显存沉降互锁
TTS_SIGKILL_ONCE=0            # 关单次 SIGKILL 兜底
KWS_ENABLED=0                 # 关 KWS（完全恢复接入前行为）
GPU_SUPERVISOR_CONTROL_ALLOW= # 清空白名单 → 禁止启停任何 worker
```
**代码回滚**：`/opt/voice-agent-backup-stage*/`（每阶段一份改动前原文件，`ls /opt/voice-agent-backup-*`）。
⚠️ **铁律：任何回滚都不触碰 vLLM(ASR) 与 voice-kws**（除明确要求）。

---

## 7. 已知问题 / 遗留风险

| # | 问题 | 状态 |
|---|---|---|
| 1 | ASR 冷启动 **≈52s**（50.5s 在引擎初始化）→ 故 ASR 永不自动卸载 | 不可优化 |
| 2 | ASR stop 偶发 **>21s 不退出**（vLLM teardown 可能不可中断） | 用「软失败 STOPPING + 不长杀」表达；触发条件未定论 |
| 3 | TTS SIGTERM 随实例寿命退化 | 已加单次 SIGKILL 兜底；根因未定论 |
| 4 | Core RSS/线程随连接数累积（历史 9→301 线程） | 未解；静置不增长，需长稳观察 |
| 5 | ASR 监听 `0.0.0.0:8010`（外部可达） | 未收紧（历史遗留） |
| 6 | ASR/TTS/Core 非 systemd | 未做（见 `deploy/systemd/README.md`） |
| 7 | Live2D 渲染已在**真实浏览器引擎**验收（headless Chromium + WebGL 2.0 + 参数回读 + 73 张截图，2026-09-12） | 基本完成，仅差人工肉眼观感 |
| 8 | 空 session 记录 | 已知行为，未修 |
| 9 | **已修（Stage 5.4）**：Pipecat `_idle_watcher` 空闲 ≥2s 会把 aiortc audio receiver 置 `_enabled=False`，aiortc 随即**丢弃入站 RTP 包** → 长静默后第一句开头若干包被静默丢掉 | 改为 receiver 常驻（`core/audio_receiver.py`）；实测 5s/60s 完全空档后首帧 0 延迟 |

---

## 8. 证据与文档

- 证据文件：`docs/evidence/`、验收轮次目录 `/tmp/stage5*/`、`/tmp/stage51/`
- Live2D 嘴型跟随 TTS 验收（2026-09-12）：`docs/evidence/2026-09-12-live2d-tts-sync.md`（结论+实测数字）、
  原始数据 `docs/evidence/live2d-tts-sync/e2e_v5.json`；复跑 = `tools/live2d_probe.mjs`（页面内 25ms 采样）
  + `tools/live2d_tts_e2e.py`（4 场景真实语音）+ `tools/analyze_live2d_e2e.py`
- WebRTC 音频 idle 恢复验收（Stage 5.4，2026-09-12）：`tools/audio_idle_probe.py --gaps 5,60`
  （真实会话内完全停发 RTP 后说首句）；结果 `/tmp/audio_probe/idle_T12.json`
  A/B 单元证据：`tools/audio_receiver_ab.py`（无守卫 receiver→DISABLED，有守卫→enabled）
  **回滚**：`AUDIO_RECEIVER_GUARD=0` 重启 Core（或删掉 `voice_agent_stage2.py` 里 install 调用与 `core/audio_receiver.py`）
- 历史交付报告全文：`docs/archive/`（Stage 2 / 5 / 5.1 / 5.2）
- 跨机 agent 共享知识库（NAS 本机类，2026-09-12 起统一放 01）：`.../01-debian13nas-共享知识/VoiceAgent-当前部署状态-CURRENT_STATE.md`（状态快照）、
  `VoiceAgent-方案3-架构与运维.md`
