# FeatherTalk 接入 · 阶段一本轮范围（Hermes 规范，opencode 执行）

需求全文（必读）：`docs/tasks/2026-09-12-feathertalk-requirements.md`

## 一、我已核实的硬事实（不要再花时间探测/不要推翻）

官方源：**https://github.com/anliyuan/FeatherTalk**（main，最后推送 2026-09-04，★87；同作者 Ultralight-Digital-Human ★2639）

- 仓库仅 38 个文件：`feather_hubert.pth`（音频编码器，**已内置**）、`data_utils/checkpoint_epoch_335.pth.tar`（人脸检测）、`data_utils/scrfd_2.5g_kps.onnx`、`demo/feathertalk_comparison_144.mp4`。
- **无任何人物视频素材、无训练好的视觉 checkpoint、无 GitHub Releases。**
- README 原文：*"这是个性化模型：每个人物需要单独训练一份视觉权重…个性化 checkpoint、ONNX 和 MNN 模型不直接提交。"*
  → 需求 §4「优先使用官方可直接使用的测试人物素材」**当前官方仓库无法满足**（既无康辉也无女性角色素材）。
- README 原文：*"FeatherHuBERT 对整段音频只计算一次，视频推理直接复用音频特征。当然，根据需要，也可以改为流式推理。"*
  → 官方 Python 路线**默认非流式**（整段音频一次编码）；流式需走 C++/MNN 或自行改造 → §8 要按「先定位真/假 streaming」如实汇报。
- 视觉模型：输入 **144×144**、约 **5.46M** 参数；音频编码器 FeatherHuBERT；训练素材要求 3–5 分钟 **25FPS** 单人口播视频；Python **3.10** + FFmpeg；提供 Python 与 C++/MNN 两条路线，官方称**可纯 CPU 运行**。
- 因此：**视觉权重必须"训练"或由用户提供** → 与 §4/§17「第一阶段禁止自己训练人物、禁止第三方 checkpoint」**存在硬冲突，需用户决策**。本轮**不得**自行训练、不得下载第三方权重。

## 二、本轮（不阻塞部分）执行范围 —— 只做这些

1. **独立环境**：`/opt/feathertalk/`（`git clone` 官方仓库 + `uv` 建独立 venv）。约束：
   `CUDA_VISIBLE_DEVICES=""`、**不装** torch-cuda / 无关 CUDA 依赖、**绝不动** `/opt/voice-agent` 的 venv、不动系统 Python、不动 NVIDIA 驱动。装完记录磁盘占用与 `nvidia-smi` 对比基线。
2. **§2 抽象层**（新目录建议 `avatar/`，命名贴合现有风格）：
   `AvatarRenderer`（`start/stop/speak/interrupt/idle/status`）＋ `Live2DRenderer`（**仅包装现有行为，不改 Live2D 代码**）＋ `FeatherTalkRenderer`（子进程/HTTP/WS 客户端壳）。
   权重缺失或服务未起时：`status=unavailable`，**绝不抛异常中断主流程**。
3. **§13 开关**：`AVATAR_BACKEND=live2d|feathertalk`，**默认 live2d**；切换只靠配置，不改代码；FeatherTalk 失败 → 日志 `[avatar] fallback=live2d`，ASR/LLM/TTS/KWS/Pipecat 继续工作。
4. **§14 日志**：`[avatar] backend=…`、`[feathertalk] backend=CPU threads=4`、`fps=`、`audio_queue=`、`interrupt`、`idle`、`RAM=`、`[avatar] fallback=live2d`。**不要每帧打印**。
5. **§11 前端**：`AvatarView` ＋ `Live2DView`（现有 Live2D 原样保留）＋ `FeatherTalkVideoView`（视频接收通道 + idle 占位画面）。前端不跑推理。
6. 交付：`docs/feathertalk-integration.md`（含：可用/不可用状态、素材阻塞说明、真/假 streaming 结论、下一阶段需用户提供的输入）。

## 三、本轮严禁

删除/重构 Live2D、自行训练、下载第三方 checkpoint、改 ASR/LLM/TTS/KWS/Pipecat 主逻辑、占 GPU、1080p/美颜/插帧/GFPGAN/CodeFormer、大规模重构前端。

## 四、Hermes 验收标准（本轮）

- Live2D 回归：`AVATAR_BACKEND=live2d` 时页面/TTS/barge-in 与现在完全一致
- 切 `feathertalk` 时（无权重）：主链路仍可用，日志出现 `unavailable` + `fallback=live2d`
- `/opt/voice-agent` 环境与 CUDA 未受影响（`nvidia-smi` 显存基线不变）
- 改动文件清单（不得含禁区文件）；FeatherTalk 未就绪原因在文档中写明
