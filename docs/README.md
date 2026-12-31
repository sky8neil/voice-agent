# Voice Agent（语音对话 Agent）

> **项目代号：天音（skyvoice / sv）** —— 说「天音」「skyvoice」「sv」都指本项目。

NAS 上的中文语音对话系统：唤醒词 → 本地 ASR → LLM → 本地 TTS，
带三态节能（ACTIVE / WARM_IDLE / IDLE）与**真 barge-in（插话打断）**，外加 Web UI + 数字人（Live2D / FeatherTalk）。
语音链路（KWS / ASR / TTS）全部在本机；LLM 走本机 Hermes 网关（`api_server` :8642，profile=chat），非本地权重。

主机：NAS（`192.168.1.3`，Debian 13，Tesla P4 8GB）｜ 语音服务全部监听在本机。

**当前状态：整套已停放（维护模式，不是故障）** —— 8000 / 8010 / 8021 / 8070 / 8090 / 8099 均未监听，
`voice-kws` / `voice-web-live2d` / `voice-avatar-feathertalk` 均 `inactive`，
`gpu_supervisor.park: all`，GPU 占用 5 MiB。恢复步骤见 `OPERATIONS.md` / 知识库 `天音-总览.md` §3.2。

---

## 一、怎么用（局域网）

| 用途 | 地址 |
|---|---|
| **语音对话**（正式入口） | `http://192.168.1.3:8000/client/` → 点 Connect → 先说唤醒词「**哈喽哈喽**」再提问 |
| **数字人 / 状态面板** | `http://192.168.1.3:8090/`（纯观察端，无麦克风；数字人可切 Live2D / FeatherTalk） |
| 健康检查（只读 JSON） | `http://192.168.1.3:8000/gateway/status` |
| 外网（tailnet 内） | 把 IP 换成 `100.122.95.15` |

---

## 二、三条最常用命令

```bash
cd /opt/voice-agent
./scripts/voicectl status      # 服务/端口/PID/三态/GPU 一屏
./scripts/voicectl doctor      # 体检（出问题先跑）
./scripts/voicectl logs core -f # 实时日志（Ctrl+C 退出）
```

排障三连：`voicectl status && voicectl doctor && voicectl logs core -n 80`

> `Voice 状态 IDLE` / `TTS STOPPED` / 8021 未监听 = **正常休眠**（三态机自动卸 TTS 省显存），不是宕机。
> 说唤醒词会自动拉起。详见 `OPERATIONS.md` §4。
> 但若 8000 本身未监听、`park: all` = 整套已停放，需先按 §3.2 解除停放。

---

## 三、文档地图（只读这 4 份就够）

| 文档 | 内容 | 什么时候读 |
|---|---|---|
| **`README.md`**（本文） | 入口：是什么、怎么访问、最常用命令 | 第一次接触 |
| **`OPERATIONS.md`** | 服务/端口/进程、配置全表、访问方式、排障、回滚、体检命令 | 日常运维、出问题 |
| **`ARCHITECTURE.md`** | 管线结构、组件职责、Event Protocol v1、三态生命周期、GPU 管理、前端边界 | 改代码、理解设计 |
| **`CHANGELOG.md`** | Stage 1→5.3 每阶段 4–6 行（改了什么/为什么/关键实测数字） | 想知道"为什么是这样" |

其他：
- `clients/web/README.md` — 前端 SDK / Live2D 细节（FeatherTalk 数字人见 `docs/feathertalk-integration.md`、`docs/feathertalk-avatar-profiles.md`）
- `tools/live2d_tts_e2e.py` + `tools/live2d_probe.mjs` + `tools/analyze_live2d_e2e.py` — Live2D×TTS 四场景验收（说话/停嘴/插话/静音）
- `deploy/systemd/README.md` — 部署方式与 systemd 单元（`voice-kws` / `voice-web-live2d` / `voice-avatar-feathertalk`；Core 仍由 `voicectl` 管）
- `docs/SPEC-hermes-backend.md`、`docs/feathertalk-*.md`、`docs/gpu-supervisor-hot-policy.md` — Hermes 后端 / FeatherTalk / GPU supervisor 细节
- `docs/archive/` — **历史交付报告（Stage 2 / 5 / 5.1 / 5.2 全文）**，只作证据留存，日常不必读
- `docs/evidence/` — 验收证据文件（帧普查、事件 JSON 等）
- 知识库（跨机 agent 共享，`04-AI-大模型/01-debian13nas-共享知识/`）：`天音-总览.md`（权威状态）、`天音-部署手册.md`（重装/恢复）

---

## 四、维护约定（防止文档再次膨胀）

1. **状态**只写在 `OPERATIONS.md` + 知识库 `天音-总览.md`；**历史**只写 `CHANGELOG.md`；**架构**只写 `ARCHITECTURE.md`。
2. 状态文档**不留历史**：变更时**替换**旧内容，不追加 "§N"。
3. **大段验收数据不入正文** → 存 `docs/evidence/<日期>.md`，正文只引路径。
4. 知识库只放**自足的运维最小集 + 指针**，不复制仓库正文。
5. **不再新建「STAGE X.Y 交付报告」**，一律在 `CHANGELOG.md` 追加 4–6 行。
