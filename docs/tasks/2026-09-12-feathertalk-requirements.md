在现有 天音 项目中新增 FeatherTalk 数字人支持。

目标：
- 不删除、不重构现有 Live2D 代码。
- Live2D 必须继续保持可用。
- 新增 FeatherTalk，作为第二套 Avatar Renderer。
- 第一阶段只做工程验证，不追求最终画质。
- FeatherTalk 必须纯 CPU + RAM 运行，禁止使用 NVIDIA GPU。
- 第一阶段目标 20fps。
- FeatherTalk 测试稳定后，后续再考虑删除 Live2D。
- 不修改目前已经稳定工作的 ASR、LLM、TTS、KWS、Pipecat barge-in 主逻辑，除非接入数字人确实必须增加接口。

如果需要编程，使用opencode+opencode go的glm 5.3 flash执行，你做审核。
## 1. 先扫描现有项目

先检查当前项目结构并确认：

- Live2D 前端代码位置
- Voice Agent / Pipecat 主入口
- TTS 音频从哪里产生、以什么格式传输
- 当前浏览器前端与后端的通信方式
- barge-in / UserTurnProcessor / interrupt 当前实现位置
- Connect / Disconnect / session 生命周期
- 当前 Live2D 与 TTS 如何关联

只做分析后再实施，不要删除已有功能。

## 2. 架构要求

不要把 FeatherTalk 逻辑直接硬编码进 Pipecat 主流程。

增加统一数字人抽象层，类似：

AvatarRenderer
├── Live2DRenderer
└── FeatherTalkRenderer

上层至少提供统一能力：

- start()
- stop()
- speak(audio)
- interrupt()
- idle()
- status()

具体命名可以根据现有项目风格调整。

增加配置开关，例如：

AVATAR_BACKEND=live2d
AVATAR_BACKEND=feathertalk

默认先保持 live2d。

切换成 feathertalk 后，不应该需要修改 ASR / LLM / TTS 代码。

以后增加 VRM、MuseTalk、Ultralight 等也应该可以复用这个接口。

## 3. FeatherTalk 安装

优先使用 FeatherTalk 官方仓库和官方依赖方式。

要求：

- 不覆盖系统现有 Python 环境
- 使用独立 venv / uv 环境
- 不破坏现有 Voice Agent 环境
- 不修改现有 CUDA / NVIDIA 驱动
- 不安装没有必要的 CUDA 依赖

强制 CPU：

CUDA_VISIBLE_DEVICES=""

如果 FeatherTalk/MNN 有 backend 参数：

backend=cpu

第一阶段线程：

threads=4

后续测试：

4线程
6线程
8线程

记录各自：
- inference fps
- 总 CPU 占用
- 单核/多核占用
- RAM
- 最终输出 fps

## 4. 角色素材

优先使用 FeatherTalk 官方仓库能够直接使用或官方明确提供的测试人物素材。

如果官方只有男性角色，例如康辉素材，就先使用官方男性角色。

不要为了寻找女性角色阻塞第一阶段测试。

如果官方仓库当前已经存在可直接使用的女性角色，则优先使用女性角色，并在报告里说明素材来源。

禁止：
- 随便从第三方下载不明 checkpoint
- 随便使用未经验证的人物模型
- 第一阶段自己训练人物

## 5. 帧率

第一阶段目标：

20fps

不要为了实现 20fps 强行修改 FeatherTalk 核心模型内部时序。

如果所选官方推理路线天然是 20fps，则直接使用。

如果官方当前推荐路线只能稳定工作在 25fps，而且强制改成 20fps 会破坏音画同步，则：

1. 不修改核心算法。
2. 保持内部 25fps。
3. 浏览器展示层可以限制到接近 20fps。
4. 在报告中明确说明原因。

工程目标优先级：

音画同步 > 稳定性 > 20fps 数字严格一致。

## 6. CPU-only 验证

FeatherTalk 运行后必须确认：

nvidia-smi

与启动 FeatherTalk 之前相比：

- Tesla P4 显存不能因为 FeatherTalk 明显增加
- 不允许 FeatherTalk 创建 CUDA context
- 不允许 FeatherTalk 抢占目前 ASR/TTS 的 GPU

记录 FeatherTalk：

- RSS RAM
- CPU %
- 线程数
- inference fps
- final fps

## 7. 接入现有 TTS

不要增加第二套 TTS。

继续使用现有 Voice Agent 的 TTS 音频。

理想链路：

LLM
↓
现有 TTS
↓
audio stream
├── 用户实际听到的音频
└── FeatherTalk lip-sync input
        ↓
    真人视频
        ↓
    Browser

必须保证：

数字人口型所使用的音频，就是当前真正播放给用户的 TTS 音频。

不要重新合成一遍 TTS。

避免：
- 两套 TTS
- 两份不同音频
- 因重新编码导致明显嘴型错位

## 8. Streaming

不要采用：

整句话 TTS 完成
↓
FeatherTalk 整句推理
↓
生成完整视频
↓
再播放

必须尽量采用实时/增量方式：

TTS audio chunk
↓
FeatherTalk queue
↓
持续生成 frame
↓
持续发送到浏览器

允许第一阶段增加少量 jitter buffer。

优先目标：

首帧尽快出现，而不是整句完成之后才开始说话。

记录：

- TTS 首音频产生时间
- FeatherTalk 收到首 chunk 时间
- 第一张说话帧生成时间
- 浏览器看到嘴动时间

最后计算端到端 lip-sync 启动延迟。

## 9. 打断 / barge-in

必须复用目前已经跑通的 Pipecat UserTurnProcessor / barge-in。

不要增加第二套 VAD。

流程：

用户开始说话
↓
现有 Pipecat barge-in
↓
取消当前 LLM/TTS 输出
↓
停止当前音频播放
↓
调用 FeatherTalkRenderer.interrupt()
↓
清空 FeatherTalk 未处理 audio queue
↓
清空尚未发送的视频 speaking frame
↓
数字人立即恢复 idle

重点：

不能出现：
TTS 已经停止
但数字人的嘴还继续动 1~3 秒。

第一阶段目标：

从 Pipecat 检测到用户开始说话，到数字人停止说话：
尽量 ≤500ms。

记录实测值。

## 10. Idle 状态

FeatherTalk 没有说话时不能：
- 卡在最后一张说话帧
- 黑屏
- 消失

需要有 idle 状态。

优先使用官方素材中的自然 idle 视频/帧。

最低要求：

- 人物持续显示
- 嘴闭合
- 画面稳定

如果官方支持自然眨眼/轻微动作就启用；
如果不支持，第一阶段不要额外做复杂生成。

## 11. 浏览器

现有 Live2D 页面代码保留。

新增 FeatherTalk 显示层。

优先保持前后端解耦。

例如：

前端：
AvatarView
├── Live2DView
└── FeatherTalkVideoView

FeatherTalk 推荐：

WebRTC > WebSocket JPEG/raw frames

如果项目现有架构已经有更合理的视频传输方案，则沿用。

不要在浏览器里运行 FeatherTalk 推理。

浏览器只负责：

- 播放视频
- 播放/同步音频
- Connect
- Disconnect
- UI
- 状态显示

## 12. 分辨率

第一阶段不要做 1080p。

优先：

720p 或更低但视觉可接受的分辨率。

因为目前人物主要用于网页数字人显示，不需要浪费 CPU 做高分辨率推理。

如果 FeatherTalk 实际只对脸部 ROI 推理，则保留官方推荐设置。

## 13. 配置与回退

必须支持类似：

AVATAR_BACKEND=live2d

立即恢复现在的系统。

以及：

AVATAR_BACKEND=feathertalk

切换 FeatherTalk。

不要通过：
- 删除文件
- 注释大量代码
- 手工修改多个源文件

来进行切换。

如果 FeatherTalk 服务启动失败：

Voice Agent 不应该整体启动失败。

应：
- 日志显示 FeatherTalk unavailable
- 可以退回 Live2D
或
- Avatar 功能降级，但 ASR/LLM/TTS 继续工作

## 14. 日志

增加清晰但不过量的日志，例如：
[9/12/26 14:02] neil sky: [avatar] backend=feathertalk
[feathertalk] backend=CPU threads=4
[feathertalk] fps=20.3
[feathertalk] audio_queue=...
[feathertalk] interrupt
[feathertalk] idle
[feathertalk] RAM=...
[avatar] fallback=live2d

不要每帧打印日志。

## 15. 测试

完成后至少做这些测试。

### Test 1：Live2D 回归

AVATAR_BACKEND=live2d

确认：
- 页面正常
- TTS 正常
- Live2D 正常
- barge-in 正常

必须 PASS。

### Test 2：FeatherTalk CPU-only

AVATAR_BACKEND=feathertalk

确认：
- FeatherTalk 启动
- 官方角色出现
- P4 显存没有因为 FeatherTalk 增加
- CPU 正常推理

### Test 3：正常聊天

说：

你好，跟我简单介绍一下你自己。

确认：
- ASR
- LLM
- TTS
- FeatherTalk
- 浏览器视频

全部走完整链路。

### Test 4：连续长句

让助手连续说至少 20 秒。

确认：
- 不崩溃
- fps 稳定
- RAM 不持续异常增长
- 嘴型持续工作
- 音画不会越来越偏

### Test 5：打断

助手正在连续说话时，用户直接插话。

确认：

- Pipecat 检测 user turn
- TTS 停止
- FeatherTalk audio queue 清空
- 人物嘴停止
- 新一轮用户语音正常识别

统计：

barge-in → 数字人停止嘴动

实际耗时。

### Test 6：多轮

连续聊天至少 10 轮。

确认：
- 无明显 RAM 泄漏
- 无队列堆积
- 无视频越来越延迟
- 无音画漂移持续累积

## 16. 性能测试

分别测试：

threads=4
threads=6
threads=8

每组运行至少一段相同的 30 秒 TTS 音频。

输出表：

threads | inference fps | final fps | CPU | RAM | dropped frames | latency

选择能稳定达到目标帧率、同时 CPU 占用最低的配置。

先不要盲目选择 8 线程。

## 17. 暂时不要做

第一阶段禁止：

- 删除 Live2D
- 自己训练女性人物
- MuseTalk
- Ultralight
- GPU FeatherTalk
- 1080p 优化
- 美颜
- 人脸增强
- 插帧
- GFPGAN
- CodeFormer
- 重写 Pipecat
- 更换 TTS
- 更换 ASR
- 修改 KWS
- 大规模重构前端

先把 FeatherTalk CPU-only 全流程跑通。

## 18. 最终报告

完成后停止修改，给我报告：

1. 修改/新增了哪些文件
2. FeatherTalk 具体版本/commit
3. 使用的是 FeatherHuBERT / Wenet / 其他哪条路线
4. 官方测试角色是谁
5. 是否找到官方女性角色
6. FeatherTalk 模型与素材占用磁盘多少
7. FeatherTalk RAM 占用
8. FeatherTalk GPU 显存占用
9. 4/6/8线程 FPS 测试
10. 最终选择哪个线程数
11. 实际输出分辨率
12. 实际 fps
13. TTS → 嘴开始动延迟
14. barge-in → 嘴停止延迟
15. 连续 20 秒测试结果
16. 10轮聊天测试结果
17. Live2D 是否仍可正常切回
18. 当前已知问题
19. 下一阶段建议

如果过程中发现 FeatherTalk 官方当前代码无法满足真正 streaming，不要为了交差大改核心模型。

先定位原因并实现最小可行方案，明确告诉我：
- 哪部分是真 streaming
- 哪部分是假 streaming / 分块推理
- 当前最低可达到多少延迟

目标是先得到真实可靠的测试结果，不要为了“看起来完成”而造假。