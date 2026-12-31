# SPEC — FeatherTalk 多人物 Avatar Profile 架构（Stage FeatherTalk-2）

- 需求全文：用户 2026-09-13 指令（本文件即其工程化展开）
- 前置：`docs/feathertalk-integration.md`（Stage FeatherTalk-1 抽象层）
- 审计事实：本文件 §1 全部为 2026-09-13 只读审计实测结果，非推测
- 执行者：外部编码 harness（opencode）。本文件是**唯一**需求来源，不得自由发挥架构。

---

## 0. 硬约束（违反即视为失败）

1. **禁止**修改 ASR / TTS / LLM / KWS / Pipecat 三方包 / Gateway 事件协议语义。
2. **禁止**修改 `clients/web/src/live2d/**`（Live2D 前端控制器 0 diff）。
3. **禁止**修改 `/etc/systemd/system/voice-web-live2d.service` 的 User/Group/ExecStart/端口。
4. **禁止**代码中出现任何 `lang` / `avatar02` / 具体模型文件名 / 具体 epoch 的**特判分支**。
   代码只允许认识：`backend`、`avatar_id`、`manifest`。
5. **禁止**把 FeatherTalk 推理写进 controller / Pipecat processor / WebSocket gateway / TTS service。
6. 任何新增能力失败都必须**降级**（try/except + 日志），绝不能让 Voice Agent 启动失败或语音链路中断。
7. 不得 kill -9 现有服务；不得 `systemctl --user` 操作 `voice-web-live2d`。

### 本轮禁止重启（PID 必须保持不变）
| 服务 | 基线 PID | 端口 |
|---|---|---|
| voice-kws | 1229 | 127.0.0.1:8070 |
| vllm ASR | 42704 | 0.0.0.0:8010 |
| Core (python) | 47821（父 bash 47818） | 0.0.0.0:8000 |
| Web (node serve_dist) | 284535 | 0.0.0.0:8090 |
| hermes gateway | 1215 / 39290 | 127.0.0.1:8642 |

> Core（47818/47821）**本轮允许也只需要重启一次**（新增音频 tap 必须重启 Core 生效）。
> 其余一律不动。TTS（:8021）是按需拉起的，未运行属正常。

---

## 1. 已审计现状（实测事实，直接依赖）

### 1.1 项目
- 根目录 `/opt/voice-agent`，**不是 git 仓库**（无 .git）。owner `neilxu`。
- 主入口 `voice_agent_stage2.py`：Pipecat `PipelineWorker` + `SmallWebRTCTransport`。
- 关键 pipeline 组装位置：`voice_agent_stage2.py` 第 625–647 行 `pipeline_components`，
  顺序为 `transport.input() → kws_tap → vad → vad_log → stt → printer → [user_turn] →
  state_gate → user_bridge → llm_processor → llm_printer → [WholeRespAgg → tts_service] → transport.output()`。
- 第 704–780 行 `__main__`：`from pipecat.runner.run import app`，已用
  `app.router.lifespan_context` 组合 lifespan、`app.include_router(build_router(...))` 挂 GPU 控制路由。
  **新增路由必须复用同一 `app.include_router` 扩展点，不得改 pipecat 包。**

### 1.2 Avatar 抽象层现状（Stage-1 脚手架）
`/opt/voice-agent/avatar/`：
- `base.py`：`AvatarStatus` dataclass（backend/state/available/reason）+ `AvatarRenderer`
  基类（start/stop/speak/interrupt/idle/status/set_unavailable/on_event/_set_state/_log）。
- `live2d.py`：`Live2DRenderer` —— 纯状态镜像（Live2D 实际渲染在浏览器）。
- `feathertalk.py`：`FeatherTalkRenderer` —— HTTP 客户端壳，可用性 = checkpoint 文件存在 + `/health` 通；
  `speak()` 只入 deque，`interrupt()` 清空 deque + POST `/ctrl/interrupt`。
- `manager.py`：`AvatarManager`（`AVATAR_BACKEND` 选路 + fallback + EventBus 订阅 `run_subscription`），
  模块级单例 `get_avatar_renderer()`、`avatar_snapshot()`、事件名 `AVATAR_STATUS_EVENT="avatar.status"`。
- **缺口**：无 registry、无 profile、无 avatar_id、无 worker、无音频输入、无视频输出、无法切换。

### 1.3 前端现状
`clients/web/src/avatar/`：
- `AvatarView.ts`：按 `backend` 选 `Live2DView`/`FeatherTalkVideoView`；`initFromUrl()` 读 `?avatar=`；
  `applyAvatarStatus()` 消费 gateway `avatar.status` 事件。
- `Live2DView.ts`：仅控制 canvas 可见性（14 行，不动）。
- `FeatherTalkVideoView.ts`：idle 占位画面 + 状态角标；**`setFrameUrl()` 只创建 `<img>` 却从不设 `src`**（缺陷），
  `draw()` 里 `this.img.naturalWidth` 永远为 0 → 永远走占位画面。
- `main.ts`：第 53–54 行消费 `avatar.status`；第 92–101 行构造 AvatarView 并
  `setFrameUrl(new URLSearchParams(location.search).get('fturl'))`；第 141 行 `setSpeaking()`。
- `clients/web/index.html`：已有 `#feather-canvas`、`#tts-audio`；`<script type="module" src="/src/main.ts">`。
- 构建：`clients/web/package.json` → `npm run build`（= `vite build` → `clients/web/dist/`）；
  另有 `npm run typecheck`（tsc）、`npm run check:dom`、`npm run audit`。
- 托管：`clients/web/tools/serve_dist.mjs`（Node 静态托管，:`8090`）。

### 1.4 TTS 音频路径（FeatherTalk 的**唯一**音频来源）
`sent TTS` → `Qwen3TTSService`（Pipecat TTSService）→ 产出 `TTSAudioRawFrame`
（**24 kHz / 单声道 / PCM16**）→ 经 pipeline 下游 → `transport.output()` → WebRTC 给浏览器。
- **结论**：音频 tap 点 = `transport.output()` **紧前一个** FrameProcessor 位置。
  （不得改 `services/tts/**`，不得改 `WholeResponseTextAggregator`。）

### 1.5 barge-in 现状
- 官方链路：`VADUserStartedSpeakingFrame → UserTurnProcessor(VADUserTurnStartStrategy +
  ExternalUserTurnStopStrategy) → broadcast_interruption() → InterruptionFrame`；
  Pipecat 自行清空输出缓冲、丢弃 TTS 当前上下文。
- `core/controller/processors/user_turn.py::build_user_turn_processor()` 已装配（失败降级 None）。
- EventBus 上已有：`assistant.interrupted`、`tts.speaking`、`tts.stopped`、`tts.error`
  （由 `core/events/observer.py` 见证并广播）。
- **结论**：FeatherTalk 只需**监听既有 `InterruptionFrame` 帧**（tap 位置能看到）→ 调 `interrupt()`。
  **禁止**新建第二套 turn-taking 状态机。

### 1.6 配置
- `core/config/loader.py`：优先级 `ENV(.env) > config/voice.yaml > DEFAULTS`，导出 `get()`。
  已有 `avatar.backend`（默认 live2d）、`feathertalk.endpoint/.checkpoint/.threads/.queue_max`、`AVATAR_BACKEND` 映射。
- `.env` 中目前**没有**任何 `AVATAR_*` / `FEATHERTALK_*` 键。

### 1.7 归档资产（已只读核对，未解压覆盖任何项目目录）
`/home/neilxu/downloads/feathertalk/feathertalk_lang_200ep.tar.zst`（887,101,292 B，owner neilxu）
顶层唯一目录 `feathertalk_export/`，13697 个条目：

| 文件 | 大小 | 说明 |
|---|---|---|
| `feathertalk_144.onnx` | 21,856,192 | 视觉模型，输入 `input`[1,6,144,144] + `audio`[1,40,1024]，输出 `output`[1,3,144,144]，opset 17 |
| `feather_hubert.onnx` | 13,513,426 | 音频编码器，输入 `waveform`[1,samples] **需已归一化**，输出 `hidden`[1,tokens,1024] |
| `199.pth` / `last.pth` | 65,992,891 / 65,994,162 | 训练 checkpoint（保留供将来转换/回归，**推理不使用**） |
| `feather_hubert.pth` | 13,480,913 | FeatherHuBERT 权重（公共，应放 `common/`） |
| `full_body_img/*.jpg` | 6843 个 | 全身体资源帧 1278x720 |
| `landmarks/*.lms` | 6843 个 | **文本格式**关键点，每行 `x y`（不是二进制！） |
| `MODEL_INFO.txt` | 1137 | 见下 |
| `SHA256SUMS` | 1,216,429 | 路径形如 `./landmarks/2509.lms` |
| `train_25fps.mp4` | — | 训练素材（43 MB 级） |
| `result_onnx_test.mp4(.silent.mp4)` | 929,894 / 258 | ONNX 自测产物（不参与推理） |

`MODEL_INFO.txt` 关键字段：FPS **25**，Target **1278x720**，`Face ROI 144x144 / Inner 96x96`（**该行与代码不符，以代码为准：crop 152 → inner 144**），
训练集 `lang-zhong.mp4` 6842 帧 / 273.68s，FeatherTalk commit `ace1227e…`。

### 1.8 FeatherTalk 官方几何协议（必须逐字复刻，来源 `/opt/feathertalk/face_utils.py` + `inference.py`）
```
FACE_CROP_SIZE = 152 ; FACE_INNER_SIZE = 144 ; FACE_BORDER = 4 ; GEOMETRY_BASE_SIZE = 160
MASK_RECT = (5, 5, 150, 145)          # 在 160 基准下涂黑嘴部
AUDIO_HALF_WINDOW = 10                # 取 [i-10, i+9] 共 20 视频帧 = 40 音频 token
read_landmarks(path)   : 文本逐行 np.fromstring(line, sep=' ') → int32 [N,2]
compute_face_bbox(lms) : xmin=lms[1][0], ymin=lms[52][1], xmax=lms[31][0], width=xmax-xmin, ymax=ymin+width
crop_face(img,bbox)    : img[ymin:ymax, xmin:xmax] → cv2.resize 到 152x152 (INTER_AREA)
extract_inner(crop)    : 中心 144x144（border=(152-144)//2=4，等价 FACE_BORDER）
mask_mouth(inner144)   : scale=144/160，rect=(round(5*s),round(5*s),round(150*s),round(145*s)) 实心黑矩形
gather_audio_window(feat, i) : feat[i-10:i+10]，越界补 0 → [20,1024]
reshape_audio_feat(w)  : reshape(-1,1024) → [40,1024]
模型输入               : torch.cat([reference(3ch), masked(3ch)]) → [1,6,144,144]，值域 0..1
模型输出               : [1,3,144,144] float 0..1 → *255 → uint8
回贴                   : face_crop[4:148, 4:148] = prediction → cv2.resize 回 bbox 原始尺寸 (INTER 默认) → image[ymin:ymax, xmin:xmax] = face_crop
FramePicker            : 索引 0..N-1 往复（到顶 step=-1，到底 step=+1），next() 返回**移动后**的 index
```
**音频归一化**：`normalize_waveform(speech) = (x - mean) / sqrt(var + 1e-7)`，
在官方代码里**位于模块之外**（`get_feather_hubert_from_16k_speech` 内），
故 `feather_hubert.onnx` 期望**已归一化**波形 —— worker 必须在送入前自行归一化。

**官方分块编码公式（必须沿用，保证与离线一致）**：
```
chunk_samples = 320 * frames_per_chunk          # 官方用 320*1000
index == 0 : start=0, end = chunk_samples - 320 + 400 = chunk_samples + 80
index >  0 : start = chunk_samples*index, end = start + chunk_samples + 80
尾部        : speech[chunk_samples*num_iter:]（len>=400 才编码）
帧数        : expected = (n - 80) // 320     # 不足则 0 填充，超出则截断
```

### 1.9 运行环境事实
- `/opt/feathertalk/.venv`（Python 3.10.21，uv 管理，owner root）已装：
  `numpy 2.2.6`、`onnx 1.22.0`、`cv2 5.0.0`、`scipy 1.15.3`、`torch 2.14.0+cpu`、
  `soundfile 0.14.0`、`librosa 0.11.0`、`PIL 12.3.0`、`requests 2.34.2`；
  **缺**：`onnxruntime`、`yaml`、`fastapi/uvicorn/starlette`、`aiohttp`。
- 机器：4 核 / 16 GB（可用约 9 GB）。GPU = Tesla P4，基线占用 **4057 MiB / 7680 MiB**（ASR 在用）。
- 端口 8099 **空闲**（作为 FeatherTalk worker 端口）。
- `/opt/voice-agent/.venv` 是语音主链 venv（Pipecat）。**不要**在里面装 ML 依赖。

---

## 2. 目标架构

```
                      ┌──────────── Core (voice_agent_stage2.py, :8000) ────────────┐
  浏览器 :8090  ◄─WS──┤ Gateway(只读事件)   EventBus   AvatarManager ── AvatarRegistry │
   (UI/Live2D)        │                                  │            (registry.yaml) │
                      │     pipeline …→ TTS → AvatarAudioTap → transport.output()      │
                      └──────────────────────┬──────────────────────────────────────┘
                                             │ push_audio(pcm24k) / interrupt()（HTTP, 非阻塞）
                                             ▼
                       voice-avatar-feathertalk.service  :8099 （User=neilxu，独立进程/独立 venv）
                       FeatherTalkWorker: profile spec → ONNX(hubert+144) → 帧 → MJPEG
                                             │
                        浏览器 FeatherTalkVideoView ◄─ HTTP MJPEG (/mjpeg)
```
- **一个 worker 进程 = 一个已加载 profile**；切换 = worker `POST /load {profile}`（不必重启服务）。
- Core 只做：注册表解析、profile 解析、音频转发、打断转发、状态广播、切换编排与回滚。

---

## 3. 数据目录 / registry / manifest

### 3.1 数据根
`/opt/voice-agent-data/avatars/`（可被 `VOICE_AVATAR_DATA_DIR` 覆盖；默认值写在代码常量里，仅此一处）

```
/opt/voice-agent-data/avatars/
├── registry.yaml                  # 人物注册表（唯一权威）
├── common/
│   └── feathertalk/
│       ├── feather_hubert.onnx    # 公共音频编码器（多人物共享，硬链接到 profile）
│       └── feather_hubert.pth
└── profiles/
    ├── live2d_haru/               # builtin（无资产，仅 manifest）
    │   └── manifest.yaml
    └── lang/
        ├── manifest.yaml
        ├── model/
        │   ├── feathertalk_144.onnx   → 重命名 model.onnx
        │   ├── feather_hubert.onnx     → 硬链接 ../common/feathertalk/feather_hubert.onnx
        │   └── model.pth               ← 199.pth（保留，推理不用）
        ├── full_body_img/*.jpg
        ├── landmarks/*.lms
        └── source/
            ├── MODEL_INFO.txt
            ├── SHA256SUMS
            └── import.log
```

### 3.2 `registry.yaml` 格式（v1）
```yaml
version: 1
defaults:
  feathertalk:
    fps: 25
    device: auto          # auto | cpu | cuda
    threads: 2
    endpoint: http://127.0.0.1:8099
    video_port: 8099
avatars:
  live2d_haru:
    backend: live2d
    enabled: true
    builtin: true
    display_name: Haru
    assets:
      model_root: /models/haru     # 浏览器侧路径（Live2D 由前端负责）
  lang:
    backend: feathertalk
    enabled: true
    display_name: Lang
    fps: 25
    profile_dir: profiles/lang
    audio_encoder: common/feathertalk/feather_hubert.onnx
```
**代码只认识 `backend` / `avatar_id` / `manifest`**；不得出现任何 id 特判。

### 3.3 `manifest.yaml`（importer 生成，worker/Core 的输入契约）
```yaml
version: 1
avatar_id: lang
backend: feathertalk
display_name: Lang
fps: 25
resolution: { width: 1278, height: 720, face_crop: 152, face_inner: 144, face_border: 4 }
model:
  format: onnx
  path: model/model.onnx
  inputs: { image: input, audio: audio }     # 名字来自 ONNX，禁止硬编码到代码逻辑里做特判
  output: output
  pth: model/model.pth                        # 保留
audio_encoder:
  type: feather_hubert
  path: model/feather_hubert.onnx
  sample_rate: 16000
  normalize: true                             # 必须归一化（见 §1.8）
  frames_per_chunk: 25
full_body_img: { path: full_body_img, count: 6843, ext: jpg }
landmarks:     { path: landmarks, count: 6843, ext: lms, format: text }
source:
  archive: feathertalk_lang_200ep.tar.zst
  archive_sha256: <sha256>
  sha256sums_verified: true
  model_info: source/MODEL_INFO.txt
  imported_at: <ISO8601>
  importer: tools/avatar_import.py
```

---

## 4. `tools/avatar_import.py`（新增）

CLI：
```bash
python tools/avatar_import.py --archive /path/x.tar.zst --id lang \
    [--data-dir /opt/voice-agent-data/avatars] [--replace] [--keep-video] [--dry-run]
```
步骤（**每步失败必须非零退出并保留 staging 供排查**）：
1. 参数校验：`--id` 必须匹配 `^[a-z0-9][a-z0-9_-]{1,31}$`；archive 必须存在且是 `.tar.zst`。
2. 已存在 `profiles/<id>/` 且未给 `--replace` → **报错退出**（绝不静默覆盖）。给 `--replace` 时先备份旧 profile 到 `<data>/backups/<id>-<ts>/`。
3. 解压到 staging `<data>/.staging/<id>-<ts>/`（`tar --zstd -xf`，subprocess）。
4. 判定导出根：staging 下若只有一个目录则进入之（本包为 `feathertalk_export/`）。
5. 校验 SHA256：若有 `SHA256SUMS` → 用 `sha256sum -c`（cwd=导出根，`--quiet`）；同时**逐条统计**并记录通过/失败数。失败 → 报错退出（`--allow-checksum-fail` 不给，不提供该逃生口）。
6. 解析 `MODEL_INFO.txt` → fps / 分辨率 / 输入输出名 / opset（**不要**相信任何 epoch 名；`MODEL_INFO.txt` 缺失才允许回退到 ONNX 内省）。
7. 发现最终模型：
   - ONNX：优先 `*_144.onnx`；否则用 `onnx` 库内省所有 `*.onnx`，选 输入含 6ch 图像的那个。
   - pth：**不得**假定 `199.pth` 是最终权重；用 `MODEL_INFO.txt` 里出现的 checkpoint 名，否则取 `last.pth`（保留全部 pth 到 `model/`，但 `model.pth` 指向解析结果）。
   - FeatherHuBERT：`feather_hubert.onnx` + `feather_hubert.pth`。
8. 校验资产：`full_body_img/` 与 `landmarks/` 必须存在、数量一致（允许 ±1）、且存在 `0.jpg`/`0.lms`；随机抽样 5 个 `.lms` 验证文本格式（每行两个 float）。
9. 落盘：把 assets 用 `os.rename`（同 fs）移动进 `profiles/<id>/`；公共模型硬链接到 `common/feathertalk/`（`os.link`，失败回退 `shutil.copy2`，并记录方式）。
10. 生成 `manifest.yaml`（§3.3）与 `source/import.log`（记录：archive sha256、条目数、校验通过数、解析出的 fps/输入名/文件尺寸）。
11. 更新 `registry.yaml`：`ensure_registry()` 后 upsert `avatars.<id>`；**保留注释与既有条目**，使用 `yaml.safe_dump(..., allow_unicode=True, sort_keys=False)`。
12. 清理 staging；打印最终摘要（人间可读 + `--json` 可选）。

要求：
- 纯标准库 + `yaml`（PLAN：新增依赖 `pyyaml` 到**项目主 venv**，见 §12）。
- 幂等：重复执行同一 id 且未 `--replace` → 立即报错，不做任何写操作。
- 任何"猜文件名"的地方都必须来自 `MODEL_INFO.txt` 或 ONNX 内省，不得硬编码。

---

## 5. `avatar/registry.py`（新增）

```python
DEFAULT_DATA_DIR = "/opt/voice-agent-data/avatars"
REGISTRY_ENV = "VOICE_AVATAR_DATA_DIR"

@dataclass(frozen=True)
class AvatarProfile:            # 解析后的完整档案（registry 条目 + manifest 合并）
    avatar_id: str
    backend: str                # live2d | feathertalk
    display_name: str
    enabled: bool
    builtin: bool
    fps: int
    profile_dir: str            # 绝对路径
    manifest_path: str
    manifest: dict              # 原样保留
    # feathertalk 专用（由 manifest 解析；live2d 为 None）
    model_path: str | None
    model_format: str | None
    audio_encoder_path: str | None
    full_body_img_dir: str | None
    landmarks_dir: str | None
    available: bool
    reason: str                 # "" | missing_manifest | missing_model | missing_assets | disabled | bad_backend …
    def to_wire(self) -> dict   # 给前端的公开字段：avatar_id/backend/display_name/fps/capabilities（不含绝对路径或仅含相对路径）

class AvatarRegistry:
    def __init__(self, data_dir: str | None = None)
    def ensure(self) -> None                       # 目录 + registry.yaml + builtin 条目（缺失时创建，不覆盖已有）
    def list(self, enabled_only=False) -> list[AvatarProfile]
    def get(self, avatar_id) -> AvatarProfile | None
    def upsert(self, avatar_id, entry: dict) -> None
    def default_for(self, backend: str) -> str | None
    def bind(...)  # 见下
```
- `ensure()` 内置种子（**唯一**允许出现的具名常量，且只用于 live2d builtin）：
  `live2d_haru`（backend=live2d, builtin=True, assets.model_root=/models/haru）。
  `ensure()` 必须 **同时创建** `profiles/live2d_haru/manifest.yaml`（builtin live2d manifest，
  含 `version/avatar_id/backend/display_name/assets`），使 `list()` 对 live2d 也能返回
  `manifest_path` 存在的完整档案。`ensure()` 幂等：已存在则不覆盖（除非文件损坏）。
- 所有解析失败 → `available=False` + `reason`，**不抛异常**。
- registry 缺失/损坏 → `ensure()` 重建，并日志警告。

`bind(profile_id) -> dict`：**这是 Core → worker 的 profile spec 契约**（worker 不读 yaml）：
```json
{"avatar_id":"lang","backend":"feathertalk","fps":25,
 "device":"auto","threads":2,
 "resolution":{"width":1278,"height":720,"face_crop":152,"face_inner":144,"face_border":4},
 "model":{"path":"<abs>/profiles/lang/model/model.onnx","format":"onnx",
          "inputs":{"image":"input","audio":"audio"},"output":"output"},
 "audio_encoder":{"type":"feather_hubert","path":"<abs>/common/feathertalk/feather_hubert.onnx",
                  "sample_rate":16000,"normalize":true,"frames_per_chunk":25},
 "full_body_img":{"path":"<abs>/profiles/lang/full_body_img","count":6843,"ext":"jpg"},
 "landmarks":{"path":"<abs>/profiles/lang/landmarks","count":6843,"ext":"lms","format":"text"}}
```
（Core 侧用绝对路径；worker 侧只接受自己 `--allowed-data-root` 下的路径，越界拒载 → 安全。）

---

## 6. `avatar/base.py` 接口扩展

新增（保留既有方法与 `AvatarStatus`，向后兼容 `AvatarRenderer = AvatarBackend` 别名）：
```python
class AvatarBackend:
    name: str
    capabilities: dict          # {"render":"browser|server","video":"none|mjpeg","audio_in":"tts_tap"}
    async def load(self, profile) -> bool          # 载入/切换人物；幂等；失败返回 False（不抛）
    async def unload(self) -> None
    async def start(self) -> None
    async def stop(self) -> None
    def push_audio(self, pcm: bytes, sample_rate: int) -> None   # ★同步、非阻塞（只入队）
    async def interrupt(self) -> None
    async def idle(self) -> None
    async def health(self) -> dict                 # {"ok":bool,"reason":str, ...}
    def get_state(self) -> dict                    # 含 avatar_id/backend/state/available/reason/capabilities/fps
    async def refresh(self) -> None                # 可用性复评（保留旧名）
    async def speak(self, audio=None) -> bool      # 兼容旧调用，可等价于 push_audio(None)
```
`AvatarStatus` 增加字段：`avatar_id: str = ""`、`capabilities: dict = field(default_factory=dict)`、`fps: int = 0`。

---

## 7. `avatar/feathertalk_worker.py`（新增，独立进程）

**运行环境**：`/opt/feathertalk/.venv/bin/python`（该 venv 内新增 `onnxruntime`，见 §12）。
**依赖白名单**：stdlib + `numpy` + `cv2` + `scipy.signal.resample_poly` + `onnxruntime`。
**禁止** import：`torch`、`librosa`、`fastapi`、`pipecat`、`core.*`、`avatar.*`（保持进程完全独立）。

CLI：`--port 8099 --host 0.0.0.0 --allowed-data-root /opt/voice-agent-data/avatars [--device cpu] [--threads 2]`

HTTP（stdlib `http.server.ThreadingHTTPServer`，全部 JSON + `Access-Control-Allow-Origin: *`）：

| 方法 | 路径 | 语义 |
|---|---|---|
| GET | `/health` | `{ok, service:"feathertalk-worker", version, ready, device, loaded:{avatar_id,fps,...}, queue:{audio_bytes,frames}, uptime_s}` |
| POST | `/load` | body = §5 的 profile spec JSON。校验路径在 allowed root 内 → 载 ONNX → 预热 1 帧 → `ready=true`。**失败时回滚到 previous spec**（保持原人物可用），返回 `{ok:false, error, rolled_back:true/false}` |
| POST | `/unload` | 释放 session / 清音频 / 回 idle |
| POST | `/audio` | body = 裸 PCM16LE 单声道；`?sr=24000`（默认按 loaded spec 的输入采样率 24000）。**立即返回 202**，只入队 |
| POST | `/ctrl/interrupt` | 清音频队列 + 停止生成 + 冻结当前帧（回 idle 基准帧）；返回清掉的字节数 |
| POST | `/ctrl/idle` | 回 idle（保留最近帧） |
| GET | `/state` | `{ready, state, avatar_id, frames_generated, fps_actual, dropped_audio_bytes, last_encode_ms, last_infer_ms, queue_depth}` |
| GET | `/mjpeg` | `multipart/x-mixed-replace; boundary=frame` 持续 JPEG 流；idle 时按 2 fps 重发最近帧（保活） |
| GET | `/frame.jpg` | 单帧快照（调试/验收用） |

**运行时算法（严格按 §1.8）**：
1. `feed(pcm_s16le, sr_in=24000)`：`np.frombuffer(int16) / 32768.0` → `resample_poly(x, 2, 3)`（24k→16k，比例精确）→ 追加进 `self._audio`（`collections.deque`，上限 60 s，超限丢最旧并累计 `dropped_audio_bytes`）。
2. 生成线程（daemon）循环：
   - 若 `state != speaking` 且无新音频 → sleep 20 ms。
   - 用 §1.8 官方分块公式（`frames_per_chunk` 默认 **25**，即 8000 samples / 0.5 s）对**尚未编码**的音频跑 `feather_hubert.onnx`；
     归一化用**整段缓冲**的 mean/var（与官方 `get_feather_hubert_from_16k_speech` 语义一致）。
     缓存 `hidden`（[T,1024] float32）与已产出帧数 `T_done`。
   - 生成视频帧条件：`T_done > video_index + AUDIO_HALF_WINDOW`（即已有 +10 帧前瞻，200 ms）。
   - 每帧：`resource_index = picker.next()` → 读 `full_body_img/<i>.jpg`（LRU 缓存 8 张）与 `landmarks/<i>.lms`（复制 §1.8 几何，**不 import /opt/feathertalk**）→ 组装 `input`[1,6,144,144] 与 `audio`[1,40,1024] → `onnxruntime.InferenceSession.run` → 回贴 → `cv2.imencode('.jpg', quality=80)` → 写入 `self._latest_jpeg` + 递增 `self._seq`。
   - 按 `fps` 节拍（`time.perf_counter` 对齐）；落后超过 2 帧时允许跳帧并累计 `skipped_frames`。
3. `interrupt()`：置 `state=idle`、清音频缓冲、丢弃待生成、`_latest_jpeg` 重置为 **idle 基准帧**（= 资源 `0.jpg` 原图 JPEG，启动时预生成）。保证"上一句剩余音频绝不继续驱动人物"。
4. `load(spec)`：全新 Session（`onnxruntime` CPUExecutionProvider，`intra_op_num_threads=threads`）；资源清单排序按数字（`0.jpg,1.jpg,...,6842.jpg`）；预生成 idle 帧；预计算每帧 bbox 是否可懒加载（懒加载 + LRU 即可）。
5. 线程安全：所有共享态用一把 `threading.Lock`；HTTP 线程只做入队/读快照。
6. 设备：`--device auto|cpu|cuda`。`auto` → 若 `onnxruntime.get_available_providers()` 含 CUDA **且**环境变量 `FEATHERTALK_ALLOW_CUDA=1` 才用 CUDA；否则 CPU。**默认 CPU**（保护 P4 上的 ASR）。

---

## 8. `avatar/feathertalk.py`（改写为真实 backend，保留旧类名别名）

- 从 `avatar.registry` 取默认/指定 feathertalk profile（`AVATAR_PROFILE` / `avatar.profile` 优先）。
- `load(profile)`：`POST {endpoint}/load` 带 `registry.bind(profile)`；超时 30 s；失败→`available=False, reason=worker_load_failed:<err>`。
- 可用性链：registry 无 feathertalk profile → `no_feathertalk_profile`；worker `/health` 不通 → `service_down`；profile `available=False` → 其 reason。
- **`push_audio(pcm, sr)` 同步只入队**（`deque(maxlen=QUEUE_MAX)`，默认 256 块），由后台 asyncio 任务 `_pump()` 合批：
  累积到 ≥ 2048 B 或距上次 flush ≥ 40 ms 就 `POST /audio`（`asyncio.to_thread` + `urllib`，超时 1 s，失败只计数）。
  **绝不 await 在 pipeline 里**。队列满 → 丢最旧（计 `dropped`）。
- `interrupt()`：清本地队列（同步）+ `POST /ctrl/interrupt`（异步 best-effort）。
- `idle()`：`POST /ctrl/idle`。
- `get_state()`：合并本地状态 + worker `/state` 缓存（后台 1 s 轮询一次，超时 0.4 s，失败不影响）。
- 所有 HTTP 用 `urllib.request`（stdlib），不引入新依赖。

## 9. `avatar/manager.py`（扩展）

```python
class AvatarManager:
    registry: AvatarRegistry
    def __init__(self)                     # 读 AVATAR_BACKEND / AVATAR_PROFILE
    async def start(self)                   # registry.ensure() → 选 backend → load profile → 失败 fallback live2d（记原因）
    async def stop(self)
    # 统一能力
    def push_audio(self, pcm, sr) -> None    # ★同步非阻塞，转发 active.push_audio
    async def interrupt(self); async def idle(self); async def speak(audio=None) -> bool
    # 注册表/切换
    def list_profiles(self, enabled_only=True) -> list[dict]
    def get_current(self) -> dict
    async def switch_backend(self, backend: str, profile_id: str | None = None) -> dict
    async def switch_profile(self, avatar_id: str) -> dict
    def status_dict(self) -> dict            # + avatar_id/capabilities/fps/video_port
```
- **切换编排（必须按此序，失败自动回滚）**：
  1. `interrupt()` 当前（停音频消费 + 停口型）
  2. 解析目标 profile；不存在/禁用 → 返回 `{ok:false,error}` 且**不改变现状**
  3. `unload()` 当前 backend
  4. `load(target)`；失败 → `load(previous)` **rollback** 并返回 `{ok:false, rolled_back:true}`
  5. `health()` 通过 → 切换 `self.active`
  6. `_emit_status(trigger="switch")` → 前端收到 `avatar.status`（含 `avatar_changed: true`）
- live2d ↔ feathertalk 双向切换都必须可用。
- `status_dict()` 必须包含：`backend`、`avatar_id`、`available`、`state`、`reason`、`requested`、
  `fps`、`capabilities`、`video_port`、`profiles_enabled`（数量）。
- **`avatar.status` 事件与 `/gateway/status` 的 `avatar` 字段继续走既有通道，不新增协议。**

## 10. 音频 tap + Core 接线

新增 `core/controller/processors/avatar_tap.py`：
```python
class AvatarAudioTap(FrameProcessor):
    """只做转发，不含任何推理/人物逻辑。"""
    # TTSAudioRawFrame          → self._mgr.push_audio(frame.audio, frame.sample_rate)（同步、非阻塞、try/except）
    # InterruptionFrame / StartInterruptionFrame → asyncio.create_task(self._mgr.interrupt())
    # BotStoppedSpeakingFrame / TTSStoppedFrame  → asyncio.create_task(self._mgr.idle())
    # 其它帧一律 pass-through（不修改、不放慢）
    # 构造失败/manager 不可用 → 返回 None，pipeline 照常建立
```
`voice_agent_stage2.py` 修改（**唯一**改动点，最小化）：
- `pipeline_components.append(avatar_tap)` 放在 `transport.output()` **之前**（若 `tts_service is None` 也照样插入，便于将来的 TTS 后端）。
- 构造失败 → 不插入（降级），日志 warn。

## 11. `avatar/api.py`（新增，HTTP 控制面）

仿 `core/gpu_manager/control_api.py` 的 `build_router()` 形态（Starlette `APIRouter`），
在 `voice_agent_stage2.py` 的 `__main__` 里 `app.include_router(build_avatar_router(get_avatar_renderer))`：

| 方法 | 路径 | 语义 |
|---|---|---|
| GET | `/avatar/profiles` | `{ok,data:{profiles:[…],current:{…}}}` |
| GET | `/avatar/current` | 当前状态（= `status_dict()`） |
| POST | `/avatar/switch` | body `{avatar_id}` 或 `{backend, profile_id}` → 执行切换；返回 `{ok, rolled_back, current}` |
| GET | `/avatar/health` | 聚合 `active.health()` |

约束：**仅 loopback 可访问**（逐请求校验 `request.client.host` ∈ {127.0.0.1, ::1}，与 GPU 控制面一致）；
所有 handler 内部 try/except，返回 `{ok:false,error:...}` 而非 500。

## 12. 配置与依赖

`core/config/loader.py` DEFAULTS 增加（并加 ENV 映射）：
```yaml
avatar.backend: live2d            # ENV AVATAR_BACKEND
avatar.profile: ""                # ENV AVATAR_PROFILE
avatar.data_dir: /opt/voice-agent-data/avatars   # ENV VOICE_AVATAR_DATA_DIR
avatar.feathertalk.endpoint: http://127.0.0.1:8099   # ENV FEATHERTALK_ENDPOINT
avatar.feathertalk.video_port: 8099                  # ENV FEATHERTALK_VIDEO_PORT
avatar.feathertalk.device: auto                      # ENV FEATHERTALK_DEVICE
avatar.feathertalk.threads: 2                        # ENV FEATHERTALK_THREADS
avatar.feathertalk.fps: 25                           # ENV FEATHERTALK_FPS
avatar.feathertalk.queue_max: 256                    # ENV FEATHERTALK_QUEUE_MAX
```
`.env.example` 同步补充（**不得**写入真实凭据）。

依赖安装（**必须**）：
- `/opt/voice-agent/.venv`：新增 `pyyaml`（registry/importer 用）。
- `/opt/feathertalk/.venv`：新增 `onnxruntime`（CPU 版）。用 `uv pip install --python <venv> ...`，**不得**安装任何 CUDA/torch 相关新包。

## 13. 前端

- `FeatherTalkVideoView.ts`：修复 `setFrameUrl` —— 真正 `img.src = url`；断流自动重连（`img.onerror` → 1 s 后重试，退避到 5 s）；
  `dispose()` 停流；`draw()` 保留 idle 占位（无帧时）；新增 `setCapabilities({video, video_port})`。
  仍**不跑推理**。
- `AvatarView.ts`：
  - 类型扩展 `avatar_id`、`fps`、`capabilities`、`video_port`、`profiles_enabled`。
  - `applyAvatarStatus()`：按 `backend` 选路；`video=="mjpeg"` 且未显式 `?fturl=` 时，
    自动拼 `http://${location.hostname}:${video_port}/mjpeg`；`avatar_id` 变化 → 重设帧源。
  - **禁止**出现 `if (avatarId === 'lang')` 之类分支。
- `main.ts`：把 status 里的 `capabilities/video_port/avatar_id` 透传；`?fturl=` 仍可覆盖。
- 不改 `live2d/**`；不改 `index.html`（canvas 已存在）。

## 14. systemd

新增 `deploy/systemd/voice-avatar-feathertalk.service`（并安装到 `/etc/systemd/system/`）：
```ini
[Unit]
Description=voice-agent FeatherTalk avatar worker (:8099)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=neilxu
Group=neilxu
WorkingDirectory=/opt/voice-agent
Environment=CUDA_VISIBLE_DEVICES=
Environment=FEATHERTALK_ALLOW_CUDA=0
ExecStart=/opt/feathertalk/.venv/bin/python -u /opt/voice-agent/avatar/feathertalk_worker.py \
  --host 0.0.0.0 --port 8099 --allowed-data-root /opt/voice-agent-data/avatars --device cpu --threads 2
Restart=on-failure
RestartSec=3
StandardOutput=journal
StandardError=journal
SyslogIdentifier=voice-avatar-feathertalk
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectHome=read-only
ReadWritePaths=/opt/voice-agent-data/avatars
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
MemoryMax=4G

[Install]
WantedBy=multi-user.target
```
- 端口 8099 已确认空闲；安装前仍需 `ss -lntup | grep 8099` 复核。
- 不监听 8090；不 Requires Core（Core 挂了 worker 仍在，反之亦然）。
- `voice-web-live2d.service` **不改**（仅当前端改动后重启该服务以加载新 dist）。

## 15. 文档（必须更新）
1. `/opt/voice-agent/deploy/systemd/README.md`：新增 FeatherTalk worker unit 段 + "Web 正式服务用系统级 `systemctl`，**禁止** `systemctl --user`"。
2. `/opt/voice-agent/docs/feathertalk-avatar-profiles.md`（新增）：架构图、registry/manifest 位置与字段、importer 用法、切人物方法、worker 命令、Web 更新方法、回滚方法。
3. `01-debian13nas-共享知识/VoiceAgent-当前部署状态-CURRENT_STATE.md`（NAS 知识库）：补 Avatar 架构 / lang 人物位置 / 切换与回滚命令。

## 16. 自查清单（提交前必须全部通过）
- [ ] `python -c "import avatar, avatar.manager, avatar.registry"` 无错（主 venv）
- [ ] `tools/avatar_import.py --dry-run` 可跑；未 `--replace` 时拒绝覆盖
- [ ] 全仓 grep：`grep -rn "lang" --include=*.py --include=*.ts avatar/ core/ clients/web/src/ tools/` 中**不存在**以人物 id 为条件的分支
- [ ] `cd clients/web && npm run typecheck && npm run build` 通过
- [ ] Core 冷启动日志出现 `[avatar] backend=… avatar_id=…` 且无异常
- [ ] `AVATAR_BACKEND=live2d`（默认）时 Live2D 行为与改造前**完全一致**（前端 dist 除 avatar 文件外 diff 仅限预期）
- [ ] worker `--help`、`/health`、`/load`、`/audio`、`/mjpeg` 手工连通
- [ ] pipeline 中 **不存在** await 阻塞式 HTTP（`grep -n "await.*push_audio" ` 应为 0）

---

## 附：验收（由 Hermes 执行，harness 不负责）
Test1 registry 列出 live2d_haru+lang ／ Test2 lang 校验 PASS ／ Test3 ONNX 加载 ／
Test4 WAV→视频 ／ Test5 网页 Live2D↔lang 来回 3 次 ／ Test6 真实 TTS 驱动人物 ／
Test7 barge-in（TTS stop + interrupt + 下一轮恢复）＋ PID/显存/监听回归 ＋ 回滚验证 ＋ 第二人物架构模拟。
