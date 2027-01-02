# voice-agent 部署与 systemd 说明

> 2027-01-02 工作区收编后：**Core / KWS / Web / Avatar** 统一由 `tianyin.target` 管理；
> **ASR / TTS** 仍由 Core 的 `GpuWorkerSupervisor` 经 facade 拉起（独立进程，**非 systemd**，设计如此）。
> 本目录是 `/etc/systemd/system/` 生效 unit 的仓库源；安装/更新后需 `systemctl daemon-reload`。

## 一、当前生产部署现状

| 组件 | 进程 | 启动方式 | 端口 | systemd? | 谁负责生命周期 |
|---|---|---|---|---|---|
| **Voice Core / Gateway** | `voice_agent_stage2.py` | **systemd** `voice-agent-core.service`（`KillMode=process`） | 8000 | ✅ systemd | systemd（`tianyin.target`）/ `voicectl` |
| **ASR** | `vllm serve`（Qwen3-ASR） | 由 **GpuWorkerSupervisor** 经 facade 拉起（外部 `/opt/vllm-pascal` → `/mnt/1T/vllm-pascal`） | 8010 | ❌ 非 systemd | facade → supervisor（**独立进程，不并入 Core**） |
| **TTS** | `tts-server`（qwentts-cpp Q8） | 由 **GpuWorkerSupervisor** 经 facade 按需拉起（二进制 `runtime/tts`，启动脚本 `deploy/tts/`） | 8021 | ❌ 非 systemd | facade → supervisor（**按需**生命周期） |
| **KWS** | `voice-kws` | **systemd** `voice-kws.service`（源码 `services/kws_daemon`） | 8070 | ✅ systemd | systemd（`tianyin.target`） |
| **Web UI + Live2D** | `node serve_dist.mjs 8090` | **systemd** `voice-web-live2d.service`（`User=neilxu`） | 8090 | ✅ systemd | systemd（`tianyin.target`） |
| **Avatar** | `feathertalk_worker.py` | **systemd** `voice-avatar-feathertalk.service`（`deploy/avatar/start-feathertalk.sh`） | 8099 | ✅ systemd | systemd（`tianyin.target`）；CPU 主 `.venv` / GPU `.venvs/avatar-gpu` |

### 关键点：ASR / TTS / KWS 始终是独立进程
Core 只是它们的编排者：
```
tianyin.target ──Wants──► voice-agent-core.service (:8000)
               ├─────────► voice-kws.service        (:8070, CPU)
               ├─────────► voice-web-live2d.service (:8090)
               └─────────► voice-avatar-feathertalk.service (:8099, CPU/GPU)

voice-agent-core ──facade──► GpuWorkerSupervisor ──spawn──► ASR(:8010) / TTS(:8021)
```
> 禁止「把 ASR/TTS/KWS 合并进一个进程」，也禁止 `voicectl` 直接 kill 它们。

## 二、`tianyin.target` 统一服务组

`tianyin.target` 是四个常驻 systemd 服务的统一入口：

```ini
[Unit]
Description=Tianyin (voice-agent) Unified Service Group
After=network-online.target
Wants=voice-agent-core.service voice-kws.service voice-web-live2d.service voice-avatar-feathertalk.service

[Install]
WantedBy=multi-user.target
```

- 四个子 unit 均设 `PartOf=tianyin.target` 与 `[Install] WantedBy=tianyin.target`；
  `systemctl stop tianyin.target` 会连带停止四个服务，`systemctl start tianyin.target` 会拉起它们。
- 旧的 `multi-user.target.wants/` 独立自启链接已移除，自启统一由 `tianyin.target.wants/` 管理。
- `Wants=` 不保证子服务全成功：`voicectl start` 会逐项校验 4 个服务 `is-active` 与 HTTP 就绪。

```bash
systemctl start tianyin.target
systemctl stop tianyin.target
systemctl status tianyin.target voice-agent-core voice-kws voice-web-live2d voice-avatar-feathertalk
ls -la /etc/systemd/system/tianyin.target.wants/
```

## 三、`voice-agent-core.service`（含 `KillMode=process`）

```ini
[Unit]
Description=voice-agent Voice Core (controller + read-only Gateway)
After=network-online.target
Wants=network-online.target
PartOf=tianyin.target
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
User=neilxu
Group=neilxu
WorkingDirectory=/opt/voice-agent
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=-/opt/voice-agent/.env
ExecStart=/opt/voice-agent/.venv/bin/python -u voice_agent_stage2.py -t webrtc --host 0.0.0.0 --port 8000
# 关键：仅向主进程发信号，防止 systemctl restart voice-agent-core 连坐杀掉受管 ASR(52s冷启)/TTS
KillMode=process
TimeoutStopSec=45
Restart=on-failure
RestartSec=5
StandardOutput=append:/mnt/1T/voice-agent.log
StandardError=append:/mnt/1T/voice-agent.log
SyslogIdentifier=voice-agent-core

[Install]
WantedBy=tianyin.target
```

**为什么必须 `KillMode=process`**：
- ASR / TTS 由 Core 的 `GpuWorkerSupervisor` 拉起，虽然不在同一个 systemd unit 里，但 systemd 默认
  `KillMode=control-group` 会向整个 cgroup 发信号；设为 `process` 后 `systemctl restart voice-agent-core`
  只向 Core 主进程发信号，不会连坐杀掉受管的 ASR（冷启约 52s）/ TTS。
- `voicectl restart` 等价于 `systemctl restart voice-agent-core`，只重启 Core，保留 ASR/TTS/KWS/Web/Avatar。
- 整套停机必须用 `voicectl stop --all --yes`：先 `park=all` → 经控制接口停 TTS/ASR → `systemctl stop tianyin.target`
  → 校验 8000/8010/8021/8070/8090/8099 端口与 GPU 计算进程清零。
- 日志由 `/etc/logrotate.d/voice-agent` 轮转（源 `deploy/logrotate/voice-agent`，覆盖
  `/mnt/1T/voice-agent.log` 与 `/mnt/1T/gpu-worker-launch.log`，daily / rotate 7 / maxsize 50M / copytruncate）。

## 四、已收编服务路径说明

| 服务 | 收编后路径 | 关键配置 / 说明 |
|---|---|---|
| **Core** | 仓库根 `/opt/voice-agent`；解释器 `.venv/bin/python` | 日志 `/mnt/1T/voice-agent.log`；环境 `/opt/voice-agent/.env` |
| **KWS** | 源码 `/opt/voice-agent/services/kws_daemon`；模型 `/opt/voice-agent-data/models/kws/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`；日志 `/opt/voice-agent-data/logs/kws/voice-kws.log` | unit `User/Group=voicekws`，`WorkingDirectory=/opt/voice-agent/services/kws_daemon`，解释器 `/opt/voice-agent/.venv/bin/python`，配置 `services/kws_daemon/config/config.yaml` |
| **TTS** | 二进制/动态库 `/opt/voice-agent/runtime/tts`；模型 `/opt/voice-agent-data/models/tts/qwen3-tts-0.6b-customvoice-q8`；日志 `/opt/voice-agent-data/logs/tts/main-8021.log`；启动脚本 `/opt/voice-agent/deploy/tts/{start-q8.sh,start-q8-logged.sh,build.sh}` | `.env`：`TTS_LAUNCH_CMD=bash /opt/voice-agent/deploy/tts/start-q8-logged.sh`、`TTS_LAUNCH_CWD=/opt/voice-agent/runtime/tts`、`TTS_LOG=/opt/voice-agent-data/logs/tts/main-8021.log` |
| **Avatar** | 脚本 `/opt/voice-agent/deploy/avatar/start-feathertalk.sh`；代码 `avatar/feathertalk_worker.py`；数据 `/opt/voice-agent-data/avatars` | CPU 用主 `.venv`；GPU 用 `.venvs/avatar-gpu`（`onnxruntime-gpu==1.23.2`）；配置 `config/voice.yaml: inference.avatar.{device,gpu_id,fallback}`；环境覆写 `AVATAR_INFERENCE_{DEVICE,GPU_ID,FALLBACK}` |
| **Web UI** | 静态产物 `/opt/voice-agent/clients/web/dist`；服务脚本 `clients/web/tools/serve_dist.mjs` | unit `WorkingDirectory=/opt/voice-agent/clients/web`，`User=neilxu`，只读托管，`:8090` |

> 旧目录 `/opt/voice-kws`、`/opt/qwentts-cpp`、`/opt/feathertalk` 已在 2027-01-02 改名为
> `/opt/*.disabled` 仅作退场前保留；生产 unit 与启动脚本不再引用它们（Phase 5.3 稳定运行 7 天后清理）。

## 五、文件清单

| 文件 | 作用 | 是否生效 |
|---|---|---|
| `tianyin.target` | 统一服务组（`WantedBy=multi-user.target`） | ✅ enabled |
| `voice-agent-core.service` | Core / Gateway（`:8000`，`KillMode=process`） | ✅ enabled |
| `voice-kws.service` | 独立 CPU 唤醒词服务（`:8070`，`User=voicekws`） | ✅ enabled |
| `voice-web-live2d.service` | Web UI + Live2D 静态托管（`:8090`，`User=neilxu`） | ✅ enabled |
| `voice-avatar-feathertalk.service` | FeatherTalk Avatar worker（`:8099`，CPU/GPU） | ✅ enabled |
| `voice-web-live2d.user.service` | 用户级 unit（无 root 时退路） | ⏹ 已 `disable --now`，保留备查 |
| `install-voice-web-live2d-system.sh` | Web 系统级 unit 安装脚本 | 历史安装脚本 |
| `voice-agent-controller.service.example` | 旧模板（已被 `voice-agent-core.service` 取代） | 仅参考 |

## 六、常用运维命令

```bash
# 整套启停（systemd 层）
systemctl start tianyin.target
systemctl stop tianyin.target
systemctl status tianyin.target voice-agent-core voice-kws voice-web-live2d voice-avatar-feathertalk
journalctl -u voice-agent-core -f
journalctl -u voice-kws -f
journalctl -u voice-web-live2d -f
journalctl -u voice-avatar-feathertalk -f

# voicectl 封装
cd /opt/voice-agent
./scripts/voicectl start              # start tianyin.target + 逐项校验 4 服务/HTTP
./scripts/voicectl restart            # 仅重启 Core（systemctl restart voice-agent-core）
./scripts/voicectl stop --yes         # 普通停止：停 TTS + Core，默认保留 ASR/KWS
./scripts/voicectl stop --all --yes   # 整套停机：park=all → 停 TTS/ASR → stop tianyin.target → 6 端口/GPU 清零
./scripts/voicectl logs <core|tts|asr|kws|web|avatar|launch|all> [-n N] [-f]
./scripts/voicectl status && ./scripts/voicectl doctor
```

## 七、Web UI + Live2D 静态托管（`:8090`）

2026-09-13 19:32 由用户级升级为系统级；2027-01-02 起 `PartOf=tianyin.target`、`WantedBy=tianyin.target`。
页面是观察端，**不 Requires Core**（Core 挂了仍能开，只是没事件）。

```bash
systemctl status voice-web-live2d
systemctl restart voice-web-live2d
journalctl -u voice-web-live2d -f
curl -sI http://127.0.0.1:8090/ | head -5
```

> **Web 正式服务一律用系统级 `systemctl`**，**禁止** `systemctl --user`（用户级同名单元会抢 8090）。

回滚到用户级：
```bash
systemctl disable --now voice-web-live2d
rm /etc/systemd/system/voice-web-live2d.service && systemctl daemon-reload
sudo -u neilxu XDG_RUNTIME_DIR=/run/user/1000 systemctl --user enable --now voice-web-live2d
```

## 八、FeatherTalk Avatar Worker（`:8099`）

`voice-avatar-feathertalk` 是独立进程 / 独立 venv 的数字人推理 worker，**不并入 Core**、**不碰 ASR/LLM/TTS/KWS 主链路**。

- 启动脚本 `ExecStart=/usr/bin/bash /opt/voice-agent/deploy/avatar/start-feathertalk.sh`；
  配置优先级 `AVATAR_INFERENCE_*` 环境变量 > `config/voice.yaml: inference.avatar.*` > 内置默认值。
- `device: cpu`：使用主 `/opt/voice-agent/.venv`，设置 `CUDA_VISIBLE_DEVICES=""`、`FEATHERTALK_ALLOW_CUDA=0`，不占显存。
- `device: cuda`：使用 `/opt/voice-agent/.venvs/avatar-gpu`（`onnxruntime-gpu 1.23.2`），预检解释器、
  `CUDAExecutionProvider`、`nvidia-smi -i <gpu_id>` 与空闲显存 ≥ 800 MiB；`fallback: error` 失败退出，
  `fallback: cpu` 降级到主 `.venv` 并在 `/health` 标记 `degraded=true` / `fallback_reason`（不改写配置文件）。
- 非法配置值 `exit 2`，unit 设 `RestartPreventExitStatus=2` 防刷屏重启，并设 `StartLimitIntervalSec=60` +
  `StartLimitBurst=3` 限制连续失败重试（触发后修正配置需 `systemctl reset-failed voice-avatar-feathertalk` 再重启）；
  `MemoryMax=4G`；只写 `/opt/voice-agent-data/avatars`（`ReadWritePaths`）；不监听 8090、不 Requires Core。
- 切换步骤：编辑 `config/voice.yaml` 的 `inference.avatar.device`（`cpu`/`cuda`，按需 `gpu_id`/`fallback`）
  → `systemctl restart voice-avatar-feathertalk` → 用 `curl -s http://127.0.0.1:8099/health` 或 `voicectl status`
  确认 `requested_device` / `actual_device` / `degraded` / `fallback_reason`。

```bash
systemctl status voice-avatar-feathertalk
systemctl restart voice-avatar-feathertalk
journalctl -u voice-avatar-feathertalk -f
curl -s http://127.0.0.1:8099/health | python3 -m json.tool
```

详细人物与接口见 `docs/feathertalk-avatar-profiles.md`。

## 九、回滚与延迟退场

- 收编前备份：`/mnt/1T/archive/consolidation-20270102-154000/`（`secrets/.env`、`secrets/voice.yaml.orig`、
  `systemd-orig/`、`git-state/`）。
- 旧目录 `/opt/{voice-kws,qwentts-cpp,feathertalk}.disabled` 与 `/opt/voice-agent/.venv.pre-consolidation`
  **保留至 Phase 5.3**（完整冷启动 + 主机重启 + 稳定运行满 7 天后，按 `docs/DEV-workspace-consolidation.md` §5.3
  归档校验后再清理）。
- 完整回滚步骤见 `docs/DEV-workspace-consolidation.md` §5.1。
