# 运维手册（Voice Agent）

> 主机：NAS `192.168.1.3`（Debian 13）｜ 项目：`/opt/voice-agent` ｜ 采集方式：对运行中主机实测
> **本文 = 当前状态 + 操作方式的唯一权威**。与其它文档冲突时以本文为准。
> 最近更新：2027-01-02 工作区收编（KWS/TTS/Avatar 迁入仓库与 `/opt/voice-agent-data`，Core 等改由 `tianyin.target` 管理）。

---

## 1. 服务清单

| 服务 | 端口 | 用户 | 管理方式 | 谁负责生命周期 |
|---|---|---|---|---|
| **Voice Core / Gateway** | 8000（`0.0.0.0`） | neilxu | **systemd** `voice-agent-core.service`（`KillMode=process`） | systemd（`tianyin.target`）/ `voicectl` |
| **ASR**（vLLM Qwen3-ASR） | 8010（`0.0.0.0`，历史遗留未收紧） | neilxu | **非 systemd**（外部部署 `/opt/vllm-pascal` → `/mnt/1T/vllm-pascal`） | Core 的 GpuWorkerSupervisor（**永不自动卸载**） |
| **TTS**（qwentts-cpp Q8） | 8021（`127.0.0.1`） | neilxu | **非 systemd**（二进制 `runtime/tts`，启动脚本 `deploy/tts/`） | 同上（**IDLE 时卸载**） |
| **KWS**（唤醒词） | 8070（`127.0.0.1`） | voicekws | **systemd** `voice-kws.service` | systemd（`tianyin.target`） |
| **Web UI + Live2D** | 8090（`0.0.0.0`） | neilxu | **systemd** `voice-web-live2d.service` | systemd（`tianyin.target`） |
| **Avatar**（FeatherTalk） | 8099（`127.0.0.1`） | neilxu | **systemd** `voice-avatar-feathertalk.service` | systemd（`tianyin.target`），CPU/GPU 由 `inference.avatar.device` 决定 |

> `tianyin.target` 统一管理 Core / KWS / Web / Avatar（`Wants=` + 各 unit `PartOf=tianyin.target`）；
> ASR / TTS 仍是由 Core 的 GpuWorkerSupervisor 经 facade 拉起的独立 GPU worker 进程，**不并入 Core**，也不在 `tianyin.target` 内。
> 旧目录 `/opt/{voice-kws,qwentts-cpp,feathertalk}.disabled` 仅为 Phase 5.3 退场前保留，生产路径已不引用。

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
./scripts/voicectl status              # 一屏：三态/Core/Gateway/ASR/TTS/KWS/Web/Avatar/GPU/EventBus
./scripts/voicectl doctor              # 体检（含 web/avatar 设备态）
./scripts/voicectl start               # systemctl start tianyin.target 并逐项校验 4 个 systemd 服务
./scripts/voicectl restart             # 只重启 Core（systemctl restart voice-agent-core，不动 ASR/TTS/KWS/Web/Avatar）
./scripts/voicectl stop --yes          # 普通停止：停 TTS + Core，默认保留 ASR/KWS
./scripts/voicectl stop --all --yes    # 整套停机：park=all → 停 TTS/ASR → stop tianyin.target → 校验 6 端口与 GPU 清零
./scripts/voicectl logs <core|tts|asr|kws|web|avatar|launch|all> [-n N] [-f]

systemctl status tianyin.target voice-agent-core voice-kws voice-web-live2d voice-avatar-feathertalk
systemctl restart voice-avatar-feathertalk   # 切换 Avatar CPU/GPU 后生效
systemctl restart voice-agent-core           # KillMode=process：不会连坐杀掉受管 ASR/TTS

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
TTS `/opt/voice-agent-data/logs/tts/main-8021.log` ｜ KWS `/opt/voice-agent-data/logs/kws/voice-kws.log`
（`journalctl -u voice-kws`）｜ Web/Avatar `journalctl -u voice-web-live2d` / `journalctl -u voice-avatar-feathertalk` ｜
GPU 启动 `/mnt/1T/gpu-worker-launch.log`（轮转配置 `/etc/logrotate.d/voice-agent`）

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
| 8090 打不开 | ⚠️ UI 托管进程掉了：`systemctl status voice-web-live2d` → `systemctl restart voice-web-live2d` |
| `Avatar actual_device=pending_load` | ✅ 尚未加载人物时的正常态（加载后变为 `CPUExecutionProvider` / `CUDAExecutionProvider`）；`degraded=true` 才是 GPU 降级信号 |

**异常信号**（要查）：出现 **2 个同类 GPU 进程**（重复实例）/ `tts_state=STOPPING` 长期不收敛 /
`sigkill_used>0` 增长 / `settle_timeout_count>0` 增长 / EventBus `dropped>0`。

---

## 5. 配置（`/opt/voice-agent/.env` 关键项 + `config/voice.yaml`）

```
# GPU / 生命周期（.env 仅保留环境项；策略键已收口到 config/voice.yaml: gpu_supervisor）
GPU_SUPERVISOR_ENABLED=1
GPU_SUPERVISOR_CONTROL_API=1
TTS_IDLE_SLEEP=1           TTS_WAKE_WAIT_ENABLED=1  TTS_WAKE_WAIT_S=40
TTS_SETTLE_BEFORE_START=1  TTS_SETTLE_MAX_WAIT_S=5  TTS_SIGKILL_ONCE=1
ASR_SIGKILL_ONCE=0         # ASR 永不被 SIGKILL（只等，超时置 STOPPING 软失败）
# 端口 / 进程 / 收编后路径
ASR_PORT=8010  TTS_PORT=8021  KWS_ENABLED=1
ASR_LAUNCH_CMD=bash /home/neilxu/vllm-serve.sh     # 外部 vLLM（/opt/vllm-pascal → /mnt/1T/vllm-pascal）
ASR_LAUNCH_CWD=/opt/vllm-pascal
TTS_LAUNCH_CMD=bash /opt/voice-agent/deploy/tts/start-q8-logged.sh
TTS_LAUNCH_CWD=/opt/voice-agent/runtime/tts
TTS_LOG=/opt/voice-agent-data/logs/tts/main-8021.log
# 状态机
KWS_ACTIVE_IDLE_SECONDS=60   KWS_WARM_IDLE_SECONDS=600
# LLM（远程，Key 见 .env 本体）
LLM_BASE_URL=https://opencode.ai/zen/go/v1   LLM_MODEL=qwen3.7-plus   LLM_DISABLE_THINKING=true
```
- `config/voice.yaml` 的 `gpu_supervisor`：`control_allow: [asr, tts]`、`auto_recover: false`、
  `park: all`（当前初始策略：停放全部 GPU worker，改 `none` 后 ≤10s 生效，无需重启 Core）。
- `config/voice.yaml` 的 `inference.avatar`：`device: cpu`（当前默认）、`gpu_id: 0`、`fallback: error`。

**唤醒词**：`哈喽哈喽`（双词整句，必须连说两遍）｜ `keywords_score=2.0`（工作区间 1.5–3.5，**默认 1.0 会漏检**）
｜ `keywords_threshold=0.25` ｜ 配置 `/opt/voice-agent/services/kws_daemon/config/config.yaml`
（模型 `/opt/voice-agent-data/models/kws/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`，
日志 `/opt/voice-agent-data/logs/kws/voice-kws.log`）。

### Avatar CPU / GPU 切换（`inference.avatar`）

```yaml
# /opt/voice-agent/config/voice.yaml
inference:
  avatar:
    device: cpu       # cpu | cuda（改完 systemctl restart voice-avatar-feathertalk 生效）
    gpu_id: 0         # 仅 cuda 模式使用
    fallback: error   # error（预检失败报错退出） | cpu（CUDA 失败时回退 CPU 并标记 degraded）
```

```bash
# CPU → GPU
# 1) 编辑 config/voice.yaml：inference.avatar.device: cuda（按需调整 gpu_id / fallback）
# 2) 重启 Avatar（只影响 8099，不动 Core/ASR/TTS/KWS/Web）
systemctl restart voice-avatar-feathertalk
# 3) 验证（未加载人物时 actual_device=pending_load；加载后应为 CUDAExecutionProvider）
curl -fsS http://127.0.0.1:8099/health | python3 -m json.tool
./scripts/voicectl status   # 展示 requested_device / actual_device / degraded / fallback_reason

# GPU → CPU
# 将 inference.avatar.device 改回 cpu 后重启 voice-avatar-feathertalk，
# 再用 nvidia-smi 确认 Avatar 显存归零；当前初始策略即 device: cpu + park: all。
```
- 启动包装脚本 `/opt/voice-agent/deploy/avatar/start-feathertalk.sh` 的解析优先级：
  `AVATAR_INFERENCE_DEVICE` / `AVATAR_INFERENCE_GPU_ID` / `AVATAR_INFERENCE_FALLBACK` 环境变量
  > `config/voice.yaml` > 内置默认值；非法值直接 `exit 2`（systemd `RestartPreventExitStatus=2` 不刷屏重启）。
- CPU 走主 `/opt/voice-agent/.venv`（不占显存）；GPU 走 `/opt/voice-agent/.venvs/avatar-gpu`
  （`onnxruntime-gpu==1.23.2`，启动前预检 `CUDAExecutionProvider`、`nvidia-smi -i <gpu_id>` 与空闲显存 ≥ 800 MiB）。
- `fallback: cpu` 时预检失败会降级到 CPU，`/health` 显示 `degraded=true` 与非空 `fallback_reason`，**不改写** `config/voice.yaml`。
- 人物数据只读写 `/opt/voice-agent-data/avatars`。

**排障**：
- 启动即失败且 `journalctl -u voice-avatar-feathertalk` 打印配置非法 → 检查 `device`（仅 `cpu|cuda`）、`fallback`（仅 `error|cpu`）、`gpu_id`（非负整数）；脚本非法值 `exit 2`，systemd 因 `RestartPreventExitStatus=2` 不重启。修正配置后直接 `systemctl restart voice-avatar-feathertalk`。
- `device: cuda` + `fallback: error` 预检失败（解释器 / `CUDAExecutionProvider` / `nvidia-smi -i <gpu_id>` / 空闲显存 < 800 MiB）→ 服务退出并按 `StartLimitBurst=3` 停止重试；修正配置或释放显存后执行 `systemctl reset-failed voice-avatar-feathertalk && systemctl restart voice-avatar-feathertalk`。
- `/health` 显示 `degraded=true` → 已按 `fallback: cpu` 降级（看 `fallback_reason`）；排查 GPU/显存后重启即可恢复 CUDA，降级不会回写配置文件。
- `actual_device=pending_load` 是尚未加载人物的正常态；若加载后仍非 `CUDAExecutionProvider`，先看 `/health` 的 `requested_device`/`actual_device` 与 journal 中的最终生效配置来源（`AVATAR_INFERENCE_*` 环境变量优先于 `config/voice.yaml`）。
- `gpu_supervisor.park: all` 只停放 ASR/TTS，不会停 Avatar；整套停机请用 `voicectl stop --all --yes`。

---

## 6. 回滚 / 开关

**关功能（只改 `.env` / `config/voice.yaml`，不动代码）**
```
TTS_IDLE_SLEEP=0              # 关 IDLE 自动卸 TTS
TTS_SETTLE_BEFORE_START=0     # 关启动前显存沉降互锁
TTS_SIGKILL_ONCE=0            # 关单次 SIGKILL 兜底
KWS_ENABLED=0                 # 关 KWS（完全恢复接入前行为）
# config/voice.yaml: gpu_supervisor.control_allow: []   → 禁止启停任何 GPU worker（≤10s 热生效）
# config/voice.yaml: gpu_supervisor.park: all           → 停放全部 GPU worker（当前初始策略）
```
**整套停机**：`./scripts/voicectl stop --all --yes`（park=all → 停 TTS/ASR → `systemctl stop tianyin.target` → 校验 6 端口与 GPU 清零）。
**代码/环境回滚**：收编前备份 `/mnt/1T/archive/consolidation-20270102-154000/`（含 `.env`、`voice.yaml.orig`、原 unit 与脚本快照）；
旧目录 `/opt/{voice-kws,qwentts-cpp,feathertalk}.disabled` 与 `/opt/voice-agent/.venv.pre-consolidation` 保留至 Phase 5.3
（稳定运行 7 天后按 `docs/DEV-workspace-consolidation.md` §5.3 清理）。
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
| 6 | ASR/TTS 由 Core GpuWorkerSupervisor 经 facade 管理（非 systemd，设计如此）；Core/KWS/Web/Avatar 已由 `tianyin.target` 统一 systemd 管理 | 已完成（2027-01-02 收编） |
| 7 | Live2D 渲染已在**真实浏览器引擎**验收（headless Chromium + WebGL 2.0 + 参数回读 + 73 张截图，2026-09-12） | 基本完成，仅差人工肉眼观感 |
| 8 | 空 session 记录 | 已知行为，未修 |
| 9 | **已修（Stage 5.4）**：Pipecat `_idle_watcher` 空闲 ≥2s 会把 aiortc audio receiver 置 `_enabled=False`，aiortc 随即**丢弃入站 RTP 包** → 长静默后第一句开头若干包被静默丢掉 | 改为 receiver 常驻（`core/audio_receiver.py`）；实测 5s/60s 完全空档后首帧 0 延迟 |
| 10 | ASR 仍为外部部署（`/opt/vllm-pascal` → `/mnt/1T/vllm-pascal` + `/home/neilxu/vllm-serve.sh`），不在工作区收编范围 | 外部依赖缺失/未启动时 `voicectl doctor` 的 ASR health/进程项 FAIL，其余 4 服务不受影响 |

---

## 8. 证据与文档

- 工作区收编规格与执行手册：`docs/SPEC-workspace-consolidation.md`、`docs/DEV-workspace-consolidation.md`；
  收编前备份 `/mnt/1T/archive/consolidation-20270102-154000/`。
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
