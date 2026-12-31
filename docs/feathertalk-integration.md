# FeatherTalk 接入 · 阶段一交付文档（2026-09-12）

需求全文：`docs/tasks/2026-09-12-feathertalk-requirements.md`
执行范围：`docs/tasks/2026-09-12-feathertalk-stage1-scope.md`「二、本轮执行范围」1–6 项。

---

## 0. 结论速览

| 项目 | 结果 |
|---|---|
| 抽象层 | ✅ `AvatarRenderer`（ABC）+ `Live2DRenderer` + `FeatherTalkRenderer`（客户端壳） |
| 开关 | ✅ `AVATAR_BACKEND=live2d|feathertalk`，**默认 live2d**；只改配置即切换 |
| 无权重时 | ✅ `unavailable: missing_person_checkpoint`；主链照常工作（Voice Agent 不启动失败） |
| 未就绪原因 | ❗ 官方仓库**不含人物视觉 checkpoint**（代码见下文），已是硬事实（见任务文档§一） |
| 真 streaming 结论 | ❗ 官方 Python 路线默认**整段音频一次编码**，README 明说"视频推理复用音频特征，可改为流式但默认不是"——非流式，本轮未修改官方核心代码 |
| Live2D 回归 | ✅ Live2D 前端代码未动（`clients/web/src/live2d/*` 0 diff）；默认链路照旧 |
| GPU/CUDA | ✅ FeatherTalk 环境 CPU-only（torch 2.14.0+cpu；FeatherTalk venv 内 `torch.cuda.is_available()==False`）；全程 GPU 显存 4661 MiB 与基线一致（Tesla P4 未受影响） |

## 1. FeatherTalk 官方仓库与环境

- 官方源 clone：`/opt/feathertalk`（main @ `ace1227ec0a367a983101bfc17d7e5fcf2bfb63f`，"修复分段音频对齐并移除输出软融合"）。
- 独立环境：`/opt/feathertalk/.venv`（Python **3.10.21**，uv 管理），**只放 /opt/feathertalk 内**。
- 关键依赖：`torch==2.14.0+cpu`、`torchvision==0.29.0+cpu`（pytorch CPU wheel index）、librosa/onnx/opencv-python-headless/soundfile/tqdm、**无 CUDA 依赖**。
- 启动约束（运维手册）：`CUDA_VISIBLE_DEVICES=""` 已作为运行/安装时的环境变量惯用约定；FeatherTalk venv 内 torch 为 CPU wheel，天然不会创建 CUDA context。
- 磁盘：
  - 仓库（含内置权重）：`feather_hubert.pth` 13 MB，`data_utils/checkpoint_epoch_335.pth.tar` 5 MB，`data_utils/scrfd_2.5g_kps.onnx` 3.3 MB，整目录 ≈ 56 MB。
  - venv：≈ **1.4 GB**（纯 CPU torch 2.14）。
  - 合计 `/opt/feathertalk` ≈ **1.5 GB**。
- 显存：启动前后 `nvidia-smi` 均为 **4661 MiB / 7680 MiB**（未创建 CUDA context，与基线一致）。

## 2. 可用 / 不可用状态与素材阻塞（§4 冲突说明）

**官方仓库目前没有**：
- 任何人物视频素材；
- 任何训练好的视觉/个性化 checkpoint（`checkpoint_epoch_335.pth.tar` 是**人脸检测**器）;
- 没有 GitHub Releases。

FeatherHuBERT 音频编码器**已内置**于仓库根目录（`feather_hubert.pth`，无需下载）。

**结论**：需求 §4「优先官方直接可用的测试人物」当前**无法满足**；需要用户
1. 提供 3–5 分钟 25FPS 单人口播视频（自行训练，训练由用户决策，本轮禁止训练）；
   或
2. 用户提供训练好的个性化 checkpoint（放到 `FEATHERTALK_CHECKPOINT` 路径）。

在此之前，后端选择 `feathertalk` 一定走 fallback。

## 3. 真 / 假 streaming 结论（§8）

- 官方 `inference.py` 把 `OUTPUT_FPS=25`、对**整段音频**先一遍 FeatherHuBERT 编码（`aud_hu.npy`），再生成整段视频——**假 streaming / 离线批式**，不是持久实时帧生成。
- 真正的低延迟增量路线是官方 **C++/MNN**（`FeatherTalk-CPP/README.md`），可直接读 WAV + MNN 推理；下一阶段的架构决策应基于该方向。
- 本阶段**未**为"看起来实时"而改造官方核心模型。

## 4. 后端改动文件清单（不含禁区文件；不改 ASR/LLM/TTS/KWS/Pipecat 主逻辑）

新增（抽象层 `avatar/`）：
- `avatar/__init__.py`、`avatar/base.py`（`AvatarRenderer` + `AvatarStatus`）
- `avatar/live2d.py`（`Live2DRenderer` —— 仅包装现有行为，不改 Live2D 代码）
- `avatar/feathertalk.py`（`FeatherTalkRenderer`客户端壳；CPU/threads/endpoint 可配置）
- `avatar/manager.py`（开关装配 + fallback + EventBus 订阅分发）

修改（最小侵入，全部加 try/except 不影响语音主链路）：
- `core/config/loader.py`：新增 `avatar.backend`（默认 live2d）+ `feathertalk.endpoint/.checkpoint/.threads` 键与 ENV 映射；
- `core/events/protocol.py`：新增事件 `avatar.status`（只读状态广播）；
- `core/controller/bootstrap.py`：`boot_stage2` 启动 AvatarManager + 后台事件镜像任务（失败只记日志）；
- `gateway/api/status.py`：快照中加 `avatar` 字段（只读，绝不抛异常）。

## 5. 前端改动（不运行推理）

新增：
- `clients/web/src/avatar/AvatarView.ts`（选路：URL `?avatar=` / 事件 `avatar.status`）
- `clients/web/src/avatar/Live2DView.ts`（现有 Live2D 舞台开关，代码未改）
- `clients/web/src/avatar/FeatherTalkVideoView.ts`（idle 占位画面 + 预留 MJPEG/WebRTC 帧源 `?fturl=`；浏览器不跑推理）

修改：
- `clients/web/index.html`：`#feather-canvas` 画布
- `clients/web/src/main.ts`：接线（不碰 Live2D controller）
- `clients/web/dist/*`：vite build 产物

## 6. 配置与切换

- `AVATAR_BACKEND=live2d`（默认） → 行为cimientos 与当前完全一致，只多两条 `[avatar] backend=live2d` 日志与 status 快照。
- `AVATAR_BACKEND=feathertalk` → 首先做可用性探查：
  1. `FEATHERTALK_CHECKPOINT`（默认 `/opt/feathertalk/checkpoints/feathertalk.pth`）是否可读 → 不可用 `missing_person_checkpoint`；
  2. `FEATHERTALK_ENDPOINT`（默认 `http://127.0.0.1:8099`）`/health` 可达。
  任一失败 → 日志 `[avatar] fallback=live2d reason=feathertalk.…`，**ASR/LLM/TTS/KWS/Pipecat 全部继续工作**，快照里保留真实原因。
- `FEATHERTALK_THREADS`（默认 4）、`FEATHERTALK_QUEUE_MAX`（默认 64）——为下一阶段性能测试预留。

## 7. 日志示例（§14，一系列仅在**状态迁移**时打印，不逐帧）

```
[feathertalk] backend=CPU threads=4 endpoint=http://127.0.0.1:8099
[feathertalk] state=unavailable reason=missing_person_checkpoint
[avatar] fallback=live2d reason=feathertalk.missing_person_checkpoint
[avatar] backend=live2d
[avatar] backend=live2d (browser 渲染); note=fallback from feathertalk (missing_person_checkpoint)
[feathertalk] interrupt (清空 audio_queue=0)
[avatar] speak 失败(忽略) / [feathertalk] unavailable reason=... （音频丢弃时只打一次）
```

## 8. 自测结果摘要（2026-09-12，neil 环境）

| 检查 | 结果 |
|---|---|
| `AVATAR_BACKEND=live2d`（默认） | ✅ `backend=live2d, available=True, requested=live2d` |
| `AVATAR_BACKEND=feathertalk`（无 checkpoint） | ✅ `state=unavailable reason=missing_person_checkpoint` → 自动 fallback=live2d，主链不被打断；`speak()` 返回 False、日志一次 unavailable |
| `voice_agent_stage2.py` 导入/编译 | ✅ OK（主链路无副作用） |
| `boot_stage2()` | ✅ `{gateway:False(测试无app), watcher:True, avatar:'live2d', errors:[]}` |
| Live2D 前端代码 diff | ✅ 0 字节（仅通过 Live2DView 包装 DISPLAY 控制） |
| vite typecheck / build / DOM 对齐 | ✅ tsc 无错、build 成功、check_dom_ids 全命中、边界审计 0 违规 |
| `nvidia-smi` 对比基线 | ✅ 4661 MiB（启动前后一致，未创建 CUDA context） |
| FeatherTalk 依赖导入 torch 是 CPU 轮 | ✅ `torch 2.14.0+cpu`；`torch.cuda.is_available() == False` |

## 9. 下一阶段需要用户提供（Stage1 硬阻塞项）

1. **人物视频或已训练 checkpoint**（阻断项，官方没有）；
2. 用户决策「是否允许自行训练」——与需求 §4/§17 的冲突待裁决；
3. 流式化建议走 C++/MNN 路线时，需要用户确认是否接受非 Python 推理栈。

## 10. 已知问题 / 注意

- 需求文件归档于 `docs/tasks/2026-09-12-feathertalk-requirements.md`（§号引用均以该文件为准）。
- 本轮所有可选/降级配置在 FeatherTalk 服务真正起来之前都**不会**影响 live2d；live2d 体验零变化。
- 本轮没有 4/6/8 线程 FPS 测试表（§16）——FeatherTalk 推理需要人物 checkpoint，权重就位前无法跑推理。
