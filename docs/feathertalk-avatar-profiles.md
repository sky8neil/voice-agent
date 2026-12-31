# FeatherTalk 多人物 Avatar Profile 架构（Stage FeatherTalk-2）

> 需求来源：`docs/tasks/2026-09-13-feathertalk-avatar-profiles-spec.md`。
> 本文描述 **Stage B（后端）+ Stage C（前端/systemd）已实现** 的现状，命令可直接照抄。
> 除特别标注外，所有 HTTP 控制面**仅允许 loopback**（`127.0.0.1` / `::1`）。

## 1. 架构总览

```
                         ┌──────────────── Core (voice_agent_stage2.py, :8000) ────────────────┐
 浏览器 :8090            │  Gateway(只读事件)   EventBus   AvatarManager ── AvatarRegistry     │
  (UI / Live2D)  ◄──WS───┤                                     │              (registry.yaml)  │
                         │  pipeline …→ TTS → AvatarAudioTap → transport.output()             │
                         │  (core/controller/processors/avatar_tap.py，只转发、不推理)         │
                         │  /avatar/{profiles,current,switch,health}  (loopback)             │
                         └───────────────────────────────┬───────────────────────────────────┘
                                                         │ push_audio(pcm24k) / interrupt()
                                                         │ HTTP（非阻塞，urllib）
                                                         ▼
                      voice-avatar-feathertalk.service  :8099 （User=neilxu，独立进程/独立 venv）
                      FeatherTalkWorker: profile spec → ONNX(hubert+144) → 帧 → MJPEG
                                                         │
                      浏览器 FeatherTalkVideoView ◄── HTTP MJPEG (/mjpeg)
                      （只贴帧 + idle 占位，不跑推理）
```

- **一个 worker 进程 = 一个已加载 profile**；切换人物 = worker `POST /load {profile spec}`，无需重启服务。
- Core 只做：注册表/profile 解析、音频转发、打断转发、状态广播、切换编排与回滚。
- 音频来源是 TTS tap（`AvatarAudioTap` 挂在 `transport.output()` 前），24 kHz / 单声道 / PCM16。

## 2. 数据目录 / registry / manifest

数据根：`/opt/voice-agent-data/avatars/`（可用环境变量 `VOICE_AVATAR_DATA_DIR` 覆盖；
代码默认常量仅在 `avatar/registry.py::DEFAULT_DATA_DIR` 一处）。

```
/opt/voice-agent-data/avatars/
├── registry.yaml                  # 人物注册表（唯一权威）
├── common/feathertalk/
│   ├── feather_hubert.onnx        # 公共音频编码器（多人物共享，硬链接到 profile）
│   └── feather_hubert.pth
├── profiles/
│   ├── live2d_haru/manifest.yaml  # builtin（仅 manifest，无资产）
│   └── lang/
│       ├── manifest.yaml
│       ├── model/                 # model.onnx / feather_hubert.onnx / model.pth
│       ├── full_body_img/*.jpg
│       ├── landmarks/*.lms
│       └── source/                # MODEL_INFO.txt / SHA256SUMS / import.log
├── backups/                       # importer --replace 前的旧 profile 备份
└── .staging/                      # importer 解压暂存（失败时保留供排查）
```

### 2.1 `registry.yaml` 字段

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
    assets: { model_root: /models/haru }   # 浏览器侧路径
  lang:
    backend: feathertalk
    enabled: true
    display_name: Lang
    fps: 25
    profile_dir: profiles/lang
    audio_encoder: common/feathertalk/feather_hubert.onnx
```

- 代码只认识 `backend` / `avatar_id` / `manifest`，**不存在任何人物 id 特判**。
- `AvatarRegistry.ensure()` 幂等：缺失时创建目录/`registry.yaml`/builtin live2d 条目，**不覆盖已有**。

### 2.2 `manifest.yaml` 字段（importer 生成，worker/Core 的输入契约）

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
  inputs: { image: input, audio: audio }
  output: output
  pth: model/model.pth
audio_encoder:
  type: feather_hubert
  path: model/feather_hubert.onnx
  sample_rate: 16000
  normalize: true
  frames_per_chunk: 25
full_body_img: { path: full_body_img, count: 6842, ext: jpg }
landmarks:     { path: landmarks, count: 6842, ext: lms, format: text }
source:
  archive: feathertalk_lang_200ep.tar.zst
  archive_sha256: <sha256>
  sha256sums_verified: true
  model_info: source/MODEL_INFO.txt
  import_log: source/import.log
  imported_at: <ISO8601>
  importer: tools/avatar_import.py
```

Core 侧 `AvatarRegistry.bind(profile_id)` 会把这些**合并成绝对路径的 profile spec JSON**，
通过 `POST :8099/load` 交给 worker；worker 只接受自己 `--allowed-data-root` 下的路径（越界拒载）。

## 3. 导入新人物（importer）

```bash
cd /opt/voice-agent
python tools/avatar_import.py --archive /path/to/x.tar.zst --id <name> \
    [--data-dir /opt/voice-agent-data/avatars] [--replace] [--keep-video] [--dry-run] [--json]
```

- `--id` 必须匹配 `^[a-z0-9][a-z0-9_-]{1,31}$`。
- 已存在 `profiles/<id>/` 且未给 `--replace` → **报错退出，绝不静默覆盖**；
  `--replace` 会先把旧 profile 备份到 `backups/<id>-<ts>/`。
- `--dry-run` 只校验并打印计划，不解压/不写盘。
- 流程（SPEC §4，12 步）：解压 staging → 判定导出根 → `sha256sum -c` 校验 →
  解析 `MODEL_INFO.txt` 发现模型/输入输出名（不做文件名硬编码）→ 校验资产数量/文本 landmarks →
  `os.rename` 落盘、公共模型硬链接到 `common/feathertalk/` → 生成 `manifest.yaml` 与 `source/import.log`
  → upsert `registry.yaml`（保留注释与既有条目）→ 清理 staging。
- 依赖：主 venv 的纯标准库 + `pyyaml`。

## 4. 切换人物

### 4.1 运行期热切换（推荐，不重启任何进程）

Core 控制面（**仅 loopback**，默认 `:8000`）：

```bash
# 列出可用 profile + 当前状态
curl -s http://127.0.0.1:8000/avatar/profiles | python3 -m json.tool
curl -s http://127.0.0.1:8000/avatar/current  | python3 -m json.tool

# 切到某人物（id 来自 registry）
curl -s -X POST http://127.0.0.1:8000/avatar/switch \
     -H 'Content-Type: application/json' -d '{"avatar_id":"lang"}'

# 也可按 backend 切（可带 profile_id；不带则用该 backend 默认 profile）
curl -s -X POST http://127.0.0.1:8000/avatar/switch \
     -H 'Content-Type: application/json' -d '{"backend":"live2d"}'

# 聚合健康
curl -s http://127.0.0.1:8000/avatar/health | python3 -m json.tool
```

返回 `{ok, rolled_back, current}`。切换编排：`interrupt → unload → load(target) → health`，
**失败自动回滚到上一个 profile**（`rolled_back:true`），前端通过既有 `avatar.status` 事件
（含 `avatar_changed:true`、`capabilities`、`fps`、`video_port`）自动重设帧源。

前端也可用 URL 预选：`?avatar=feathertalk` / `?avatar=live2d`；`?fturl=` 可显式覆盖 MJPEG 帧源。

### 4.2 冷切换（改默认，需重启 Core 生效）

```bash
# /opt/voice-agent/.env  或 config/voice.yaml
AVATAR_BACKEND=feathertalk      # 默认 live2d
AVATAR_PROFILE=lang             # 可选；留空则取该 backend 默认 profile
```

未显式指定 profile 时：`avatar.profile` / `AVATAR_PROFILE` 优先，否则取该 backend 的第一个 enabled profile。

## 5. FeatherTalk worker（systemd）

独立进程 / 独立 venv（`/opt/feathertalk/.venv`），默认 CPU，`MemoryMax=4G`。

```bash
# 安装（NAS 本机 root；执行前确认 8099 空闲）
ss -lntup | grep 8099
cp /opt/voice-agent/deploy/systemd/voice-avatar-feathertalk.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now voice-avatar-feathertalk
systemctl status voice-avatar-feathertalk
curl -s http://127.0.0.1:8099/health | python3 -m json.tool

# 日常运维
systemctl restart voice-avatar-feathertalk
journalctl -u voice-avatar-feathertalk -f
```

worker HTTP 接口（全部 CORS `*`）：

| 方法 | 路径 | 语义 |
|---|---|---|
| GET | `/health` | 服务/队列/已加载信息（`ready`、`device`、`loaded`、`queue`、`uptime_s`） |
| POST | `/load` | body = profile spec；失败回滚旧 spec，返回 `{ok,error,rolled_back}` |
| POST | `/unload` | 释放 session / 清音频 / 回 idle |
| POST | `/audio?sr=24000` | 裸 PCM16LE 单声道；立即 `202`，只入队 |
| POST | `/ctrl/interrupt` | 清音频队列 + 冻结 idle 基准帧；返回清掉的字节数 |
| POST | `/ctrl/idle` | 回 idle（保留最近帧） |
| GET | `/state` | 计数与耗时（`frames_generated`、`fps_actual`、`queue_depth`…） |
| GET | `/mjpeg` | `multipart/x-mixed-replace` JPEG 流（idle 时 2 fps 保活） |
| GET | `/frame.jpg` | 单帧快照（调试） |

> 手动起一份（排障用，不占用生产 unit）：
> `/opt/feathertalk/.venv/bin/python -u avatar/feathertalk_worker.py --host 127.0.0.1 --port 8099 --device cpu`

## 6. 更新 Web 前端

```bash
cd /opt/voice-agent/clients/web
npm run typecheck
npm run build                     # 产出 clients/web/dist/
# 正式服务是系统级 systemd：
systemctl restart voice-web-live2d
journalctl -u voice-web-live2d -f
curl -sI http://127.0.0.1:8090/ | head -5
```

**Web 正式服务用系统级 `systemctl`，禁止 `systemctl --user`**（用户级同名单元会抢 8090）。
前端 MJPEG 帧源解析顺序：显式 `?fturl=` > `capabilities.video==='mjpeg'` 时
`http://${location.hostname}:${video_port}/mjpeg` > 无帧（idle 占位）。
断流时 `img.onerror` 触发重连，1 s 起指数退避至 5 s，`onload` 后复位。

## 7. 回滚

```bash
# ① 运行期切回 Live2D（不重启）
curl -s -X POST http://127.0.0.1:8000/avatar/switch \
     -H 'Content-Type: application/json' -d '{"avatar_id":"live2d_haru"}'

# ② 冷回滚默认后端：/opt/voice-agent/.env → AVATAR_BACKEND=live2d，然后重启 Core

# ③ 回滚单个导入的 profile（importer --replace 前的自动备份）
ls /opt/voice-agent-data/avatars/backups/
#   形如 <id>-<ts>/；人工确认后替换 profiles/<id>/，再 POST /avatar/switch 或重启 Core

# ④ 停用 FeatherTalk worker（不影响 Core/语音链路）
systemctl stop voice-avatar-feathertalk
systemctl disable voice-avatar-feathertalk
```

任何新增能力失败都必须降级：Core 载入 feathertalk 失败会 fallback 到 live2d 并透出原因，
worker `load` 失败会回滚旧 profile，语音主链路不中断。
