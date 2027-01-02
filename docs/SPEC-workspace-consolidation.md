# SPEC — 天音项目工作区与子服务收编需求规格（定稿）

- **文档状态**：定稿（口径已统一，作为开发唯一依据）
- **配套开发文档**：[DEV-workspace-consolidation.md](file:///opt/voice-agent/docs/DEV-workspace-consolidation.md)
- **日期**：2027-01-02
- **适用项目**：天音（Voice Agent / skyvoice），主机 Debian 13 NAS（Tesla P4 8GB / i5-8500 3C / 16GB RAM）

---

## 1. 背景与目的

### 1.1 现状痛点
天音项目的代码、运行环境、模型与历史备份分散在 `/opt` 下多个目录中：
- `/opt/voice-agent`（916 MB）：唯一自研主 Git 仓库（`sky8neil/voice-agent`），但 `.venv` 软链依赖 `/home/neilxu/.local/share/uv/...`。
- `/opt/voice-kws`（244 MB）：984 行自研唤醒词代码，**无 Git 版本控制**，自带独立 Python 3.13.5 venv（172 MB）与模型（71 MB）；工具脚本硬编码了 `/opt/voice-kws`。
- `/opt/qwentts-cpp`（1.5 GB）：上游 `ServeurpersoCom/qwentts.cpp@6cb8a29`（零本地代码改动）+ 2 个自研启动脚本 + 编译产物（181 MB）+ GGUF 模型（1.2 GB）。
- `/opt/feathertalk`（579 MB）：上游 `anliyuan/FeatherTalk`（零本地改动）+ 自带 Py3.10 运行时与 `.venv`。**运行期 `avatar/feathertalk_worker.py` 不 import 该目录内任何源码**，自训人物模型位于 `/opt/voice-agent-data/avatars/`（2.3 GB）。
- `/opt/voice-agent-backup-*` 等 **14 个历史备份目录**（约 1.06 GB），在仓库入 Git 后已冗余。
- 运维入口割裂：Core 非 systemd，ASR/TTS 由 Core 内 `GpuWorkerSupervisor` 启停，KWS / Web UI / FeatherTalk 分散在 3 个 systemd unit；FeatherTalk 切换 CPU/GPU 需手工修改两份 systemd unit。

### 1.2 核心目的
在推进后续业务开发前，完成一次**口径统一、可复现、可回滚**的工程收编：
1. **代码归一**：所有自研代码、配置、脚本、依赖锁文件收编进 `/opt/voice-agent` 唯一 Git 仓库。
2. **资产归一**：所有大体积模型、人物素材与运行日志统一归口至 `/opt/voice-agent-data/`（不进 Git）。
3. **环境收口与可切换**：主 `.venv` 去家目录化并覆盖 Core + KWS + Avatar（CPU）；同步预置独立 `.venvs/avatar-gpu`，通过 `config/voice.yaml` 统一配置一键切换 Avatar CPU / GPU，永不手工改 unit。
4. **运维归一**：Core 经测试端口验证后正式 systemd 化，与 KWS / Web UI / Avatar 统一纳入 `tianyin.target`，`voicectl` 全量委托 systemd 管理并补齐整套停机编排。

---

## 2. 范围与硬约束（统一口径）

### 2.1 本次必须完成（In Scope）
1. **停机核查与安全备份**：核查所有服务、端口、GPU 进程；对未入库的 `.env`、生效 unit 限权备份（`chmod 600`）；归档 14 个历史备份目录并验证压缩包可解压；清理仓库废文件与 `.gitignore`。
2. **主 `.venv` 自包含化与依赖收口**：在 `/opt/voice-agent/runtime/python/cpython-3.12.3`（权限 `755`）上重建主 `.venv`，纳入 Core + KWS + Avatar CPU 所需依赖；导出锁定文件入 Git。
3. **收编 `voice-kws`**：迁移源码/配置/测试/工具至 `/opt/voice-agent/services/kws_daemon/`，修复 3 个唤醒词脚本硬编码路径，模型迁至 `/opt/voice-agent-data/models/kws/`，复用主 `.venv`（保持独立进程与 `User=voicekws`）。
4. **迁移 `qwentts-cpp` 运行文件**：提取 5 个运行二进制/库至 `/opt/voice-agent/runtime/tts/`（利用 `LD_LIBRARY_PATH` 优先于 `RUNPATH` 免重编），模型迁至 `/opt/voice-agent-data/models/tts/`，脚本与 `build.sh` 入 `deploy/tts/`，联动更新配置与代码默认值。
5. **FeatherTalk 解耦与配置化 CPU/GPU 切换**：
   - 两套环境并存：CPU 复用主 `.venv`，GPU 使用 `/opt/voice-agent/.venvs/avatar-gpu`（Python 3.10.21 + `onnxruntime-gpu==1.23.2` + CUDA 12.8 / cuDNN 9.1），均导出锁定文件入 Git；
   - 统一配置项收口为 `config/voice.yaml` 的 `inference.avatar.{device,gpu_id,fallback}`；
   - `voice-avatar-feathertalk.service` 固定调用 `/opt/voice-agent/deploy/avatar/start-feathertalk.sh`，并收紧 `StartLimitIntervalSec=60` / `StartLimitBurst=3`；
   - `avatar/feathertalk_worker.py` 增加 `--fallback {error,cpu}`、`--requested-device`、`--fallback-reason`，严禁 `fallback: error` 时静默回退 CPU，并在 `/health` 暴露请求设备、实际设备与降级状态。
6. **Core systemd 化与统一运维入口**：验证并安装 `voice-agent-core.service` 与 `tianyin.target`；改造 `scripts/voicectl` 全面委托 systemd 管理 Core，补齐 `:8090` / `:8099` 体检与日志，实现“先停受管 ASR/TTS → 再停 `tianyin.target`”的整套停机编排。
7. **可复现日志策略、盲测验收与文档同步**：配置日志轮转上限；采用“旧目录改名 + 撤软链 + 冷启动 + 主机重启”盲测验收；同步更新运维/架构文档。

### 2.2 硬约束（严禁违反）
1. **保持多进程隔离，禁止将任何子服务合并进 Core 单进程**：
   - **TTS（`:8021`）**：C++/CUDA 原生进程，IDLE 需杀进程释放 P4（8GB）显存与 CUDA Context，隔离偶发 OOM/`SIGABRT`。
   - **ASR（`:8010`）**：`/opt/vllm-pascal -> /mnt/1T/vllm-pascal`，冷启动 ~52s，本次不改动。
   - **Avatar（`:8099`）**：重推理进程，需独立 CPU/GPU 运行环境与故障隔离。
   - **KWS（`:8070`）**：**严禁进程内化**。`sherpa-onnx` 自带私有 `libonnxruntime.so`，Core 的 Silero VAD 加载 `onnxruntime/capi/libonnxruntime.so.1.24.4`，同进程双 `.so` 存在 C++ 符号冲突与段错误风险；保持“同仓、同 `.venv`、独立进程”，Core 禁止 import `services.kws_daemon`，KWS 禁止 import `onnxruntime`。
   - **Web UI（`:8090`）**：保持独立 Node 静态托管与同源反代。
2. **不改动外部系统与核心业务协议**：不改 ASR、不改 Hermes（`:8642`）、不改 Pipecat 管线、不改 Event Protocol v1、不改前端源码（`clients/web/src/**` 0 diff）。
3. **KWS / VAD / ASR / TTS 暂不开放 GPU/CPU 动态切换**：本期仅 FeatherTalk 开放 `inference.avatar.device`（`cpu | cuda`），其余组件保持现状（KWS/VAD 固定 CPU，ASR/TTS 保持现役模式）。

---

## 3. 目标目录与环境规范（唯一口径）

```text
/opt/voice-agent/                         ← 唯一 Git 仓库
├── core/ gateway/ avatar/ clients/
├── services/
│   ├── kws/                              # Core 侧音频 tap（audio_tap.py，不变）
│   └── kws_daemon/                       # 原 /opt/voice-kws 源码/配置/测试/工具
│       ├── app/ config/ tests/ tools/
├── deploy/
│   ├── systemd/                          # tianyin.target + 4 个 .service
│   ├── tts/                              # start-q8.sh, start-q8-logged.sh, build.sh
│   ├── avatar/                           # start-feathertalk.sh
│   ├── requirements/                     # core-lock.txt, avatar-gpu-lock.txt
│   └── logrotate/                        # voice-agent.logrotate
├── config/voice.yaml                     # 唯一策略与推理设备配置源
├── scripts/voicectl                      # 统一运维 CLI（委托 systemd）
├── .venv/                                # [gitignore] 主 Py3.12 环境（Core + KWS + Avatar CPU）
├── .venvs/avatar-gpu/                    # [gitignore] Avatar GPU 独立 Py3.10 环境
└── runtime/                              # [gitignore] 非 Git 二进制与解释器
    ├── python/cpython-3.12.3/            #   主 Python 3.12 运行时（755）
    ├── python/cpython-3.10.21/           #   Avatar GPU Python 3.10 运行时（755）
    └── tts/                              #   tts-server + 4 组 libggml*.so*

/opt/voice-agent-data/                    ← 唯一大资产与日志目录（不进 Git）
├── avatars/                              # 已有（2.3 GB）：registry.yaml, common/, profiles/
├── models/
│   ├── kws/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20/
│   └── tts/qwen3-tts-0.6b-customvoice-q8/
└── logs/
    ├── kws/voice-kws.log                 # 属主 voicekws:voicekws，内置 10MB×5 轮转
    └── tts/main-8021.log                 # 属主 neilxu:neilxu，脚本轮转 10MB×5
```

---

## 4. 关键设计口径

### 4.1 统一推理设备配置（`config/voice.yaml`）
```yaml
inference:
  avatar:
    device: cpu       # cpu | cuda
    gpu_id: 0         # 仅 cuda 模式生效
    fallback: error   # error（报错退出） | cpu（回退 CPU 重试一次并透出降级状态）
```
- 配置键唯一收口为 `inference.avatar.{device,gpu_id,fallback}`；`core/config/loader.py` 中旧键 `avatar.feathertalk.device` 降级为兼容别名（优先级低于 `inference.avatar.device`），移除指向 `/opt/feathertalk/checkpoints/feathertalk.pth` 的无效默认路径（置为 `""`）。
- 环境变量覆写规则保持不变：`ENV > config/voice.yaml > 默认值`（对应 `AVATAR_INFERENCE_DEVICE`、`AVATAR_INFERENCE_GPU_ID`、`AVATAR_INFERENCE_FALLBACK`）。

### 4.2 FeatherTalk 启动脚本与设备校验分工
- **启动脚本 `/opt/voice-agent/deploy/avatar/start-feathertalk.sh`**（由 `voice-avatar-feathertalk.service` 固定调用，unit 配置 `StartLimitIntervalSec=60`、`StartLimitBurst=3`、`RestartPreventExitStatus=2`）：
  1. 读取 `config/voice.yaml`（及环境变量覆写）获取 `device`、`gpu_id`、`fallback`；配置缺失默认 `cpu`/`0`/`error`，非法值直接报错退出（exit 2）。
  2. `device=cpu`：设 `CUDA_VISIBLE_DEVICES=""`、`FEATHERTALK_ALLOW_CUDA=0`，以 `/opt/voice-agent/.venv/bin/python` `exec` 启动 `avatar/feathertalk_worker.py --device cpu --fallback error --requested-device cpu`。
  3. `device=cuda`：设 `CUDA_VISIBLE_DEVICES="${gpu_id}"`、`FEATHERTALK_ALLOW_CUDA=1` 与 pip `nvidia/{cudnn,cublas}/lib` 的 `LD_LIBRARY_PATH`；先用 `.venvs/avatar-gpu/bin/python` 执行轻量预检（解释器存在、`onnxruntime` 含 `CUDAExecutionProvider`、`nvidia-smi` 可见目标卡且空闲显存 ≥ 800 MiB）。
     - 预检通过：`exec` 以 `.venvs/avatar-gpu/bin/python` 启动 `avatar/feathertalk_worker.py --device cuda --fallback "${fallback}" --requested-device cuda`。
     - 预检失败且 `fallback=error`：写错误日志并 `exit 1`（由 systemd `StartLimitBurst=3` 兜底，禁止无限重启）。
     - 预检失败且 `fallback=cpu`：记录降级原因，切回主 `.venv` 以 `--device cpu --requested-device cuda --fallback-reason "<reason>"` 启动一次（不改写 `config/voice.yaml`）。
- **Worker 内部校验（`avatar/feathertalk_worker.py`）**：
  - 因为 worker 启动时为空载（`_ready=False`），真正创建 `InferenceSession` 发生在 `POST /load`：
    - `device=cuda` 且 `fallback=error` 时，`_providers()` 仅返回 `["CUDAExecutionProvider"]`（禁止静默附带或回退 `CPUExecutionProvider`）；`load()` 内核对 `video_sess.get_providers()[0]` 与 `audio_sess.get_providers()[0]` 均为 `CUDAExecutionProvider`，否则视为 load 失败并保留错误原因；
    - `device=cuda` 且 `fallback=cpu` 时，若 CUDA session 创建或预热失败，允许回退 `CPUExecutionProvider` 并标记 `degraded=True` 与 `fallback_reason`。
  - `/health` 新增并返回明确字段：`requested_device`、`actual_device`（未加载模型时为 `"pending_load"`，加载后返回真实 provider）、`degraded`、`fallback_reason`。
  - ONNX Runtime 算子分布与性能 profiling（`enable_profiling=True`）放在独立验收脚本中执行，不放进生产启动路径。

### 4.3 统一运维与整套停机编排
- **`tianyin.target`** 包含 4 个 `Wants=` 单元：`voice-agent-core.service`（配置 `KillMode=process` 防止重启连坐受管 ASR/TTS）、`voice-kws.service`、`voice-web-live2d.service`、`voice-avatar-feathertalk.service`；各单元设 `PartOf=tianyin.target`，互不设 `Requires=`，自启统一由 `tianyin.target` 管理。
- **`voicectl` 职责收口**：
  - Core 的 `start/stop/restart` 全部委托 `systemctl`，严禁再手工 `su - neilxu` 拉起第二个 Core；
  - 区分 4 种动作：
    1. **日常休眠**：三态机自动进入 `IDLE` 卸载 TTS，不动任何 systemd 服务；
    2. **单服务重启**：`voicectl restart`（仅重启 `voice-agent-core`，保留 ASR/TTS）或 `systemctl restart <unit>`；
    3. **普通停止**：`voicectl stop --yes`（保留原语义：先停 TTS，再停 `voice-agent-core`，默认保留 ASR/KWS）；
    4. **整套停机**：`voicectl stop --all --yes` → 先设 `park: all` 并经 Core 控制 API 停止受管 ASR/TTS（核验响应体 `ok`、进程与端口），再执行 `systemctl stop tianyin.target`，最后校验 Avatar 及全部进程/端口清零（有残留则返回非零）。
  - `voicectl status / doctor / logs` 补齐对 `:8090`（Web UI）与 `:8099`（Avatar，含 `requested_device / actual_device / degraded`）的展示。

---

## 5. 分批实施路线与退场策略

- **第一批（工作区收编与统一运维，Phase 0 ~ Phase 3）**：
  - Phase 0：停机核查、限权备份 `.env`/unit、归档 14 个历史 backup、清理仓库废文件并打 tag `pre-consolidation`。
  - Phase 1：主 `.venv` 去家目录化（`runtime/python/cpython-3.12.3`），安装 KWS 与 Avatar CPU 依赖，导出 `core-lock.txt`。
  - Phase 2：收编 `services/kws_daemon/`（含修复 3 个唤醒词脚本）、迁移 `runtime/tts/` 与 `/opt/voice-agent-data/models/{kws,tts}/`、部署 `deploy/avatar/start-feathertalk.sh`（默认 `device: cpu`）。
  - Phase 3：测试端口验证 `voice-agent-core.service`、安装 `tianyin.target`、升级 `voicectl`、配置日志轮转。
- **第二批（Avatar GPU 切换与同卡联测，Phase 4）**：
  - 搭建 `/opt/voice-agent/.venvs/avatar-gpu`（导出 `avatar-gpu-lock.txt`）；
  - 实施 `feathertalk_worker.py` 的 `--fallback` 严格校验与 `/health` 设备字段；
  - 按 `CPU → GPU → CPU` 顺序完成单机与“ASR 常驻 + TTS 唤醒 + Avatar GPU”同卡 8 GB 显存联合压测及故障注入（`fallback: error` 与 `fallback: cpu`）。
- **第三批（盲测验收、文档同步与旧目录退场，Phase 5）**：
  - 临时将旧目录改名（`*.disabled`）并撤掉兼容软链，完成冷启动、完整对话与**主机重启验收**；
  - 更新 `OPERATIONS.md`、`ARCHITECTURE.md`、`deploy/systemd/README.md`、`CHANGELOG.md`；
  - 稳定运行满 **7 天**后删除旧运行目录，`/opt/feathertalk` 离线训练工具单独打包归档至 `/mnt/1T/archive/`。

---

## 6. 核心验收标准

1. **目录与版本控制**：`/opt` 下天音运行目录仅剩 `/opt/voice-agent` 与 `/opt/voice-agent-data`；旧目录改名后整套冷启动与完整对话零报错。
2. **进程与隔离**：Core、KWS、Web UI、Avatar、ASR、TTS 各自独立进程；KWS 日志与 `/proc/<pid>/maps` 确认未加载双份 `libonnxruntime.so`；`nvidia-smi` 确认 KWS 零显存占用。
3. **CPU/GPU 配置切换**：仅改 `config/voice.yaml` 的 `inference.avatar.device` + `systemctl restart voice-avatar-feathertalk` 即可在 `cpu`/`cuda` 间切换；`fallback: error` 在模拟 GPU 不可用时明确失败且不无限重启；`fallback: cpu` 正确降级并在 `/health` 与 `voicectl status` 透出原因；ASR + TTS + Avatar GPU 并发不发生 P4 8GB OOM。
4. **统一启停与重启**：`systemctl start tianyin.target` 与 `voicectl stop --all --yes` 行为准确且无孤儿 GPU 进程；主机重启后各服务开机策略、权限与健康检查全部正常。
