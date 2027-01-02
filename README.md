# 天音（skyvoice / voice-agent）

中文语音对话系统，部署于 Debian 13 NAS（`192.168.1.3`，Tesla P4 8GB）。  
链路：唤醒词（KWS）→ 流式 ASR → LLM → 本地 TTS，支持三态节能（`ACTIVE` / `WARM_IDLE` / `IDLE`）与实时插话打断（barge-in），并提供 Web UI 与数字人（Live2D / FeatherTalk）。

## 服务与端口

| 服务 | 端口 | 运行方式 | 说明 |
|---|---:|---|---|
| Voice Core / Gateway | `8000` | `voice-agent-core.service`（`KillMode=process`） | Pipecat 主管线、三态机、控制 API 与只读 Gateway WS |
| KWS（唤醒词「哈喽哈喽」） | `8070` | `voice-kws.service`（`User=voicekws`） | `sherpa-onnx` 纯 CPU 推理，零显存 |
| Web UI + Live2D | `8090` | `voice-web-live2d.service`（`User=neilxu`） | 静态观察端与数字人展示 |
| Avatar（FeatherTalk） | `8099` | `voice-avatar-feathertalk.service`（`User=neilxu`） | 数字人推理与 MJPEG 输出，支持 `cpu` / `cuda` |
| ASR（Qwen3-ASR vLLM） | `8010` | Core `GpuWorkerSupervisor` 拉起 | 外部部署 `/opt/vllm-pascal`（→ `/mnt/1T/vllm-pascal`） |
| TTS（qwentts-cpp Q8） | `8021` | Core `GpuWorkerSupervisor` 按需拉起 | 二进制 `runtime/tts/`，IDLE 时可卸载释放显存 |
| LLM | `8642` | 外部本机服务 / 远程 API | 本机 Hermes 网关（`llm.backend: hermes`）或 OpenAI 兼容 API（`llm.backend: original`） |

`voice-agent-core`、`voice-kws`、`voice-web-live2d`、`voice-avatar-feathertalk` 四个服务统一归属 `tianyin.target`。

## 目录结构

```text
/opt/voice-agent/                 # 主代码仓库
├── voice_agent_stage2.py         # Core 入口
├── config/voice.yaml             # 非敏感配置（服务地址、停放策略、Avatar 推理设备）
├── core/                         # 配置加载、事件总线、GPU 监督器、控制器处理器
├── gateway/                      # 只读 WebSocket Gateway 与状态接口
├── avatar/                       # FeatherTalk / Live2D 适配与 worker
├── services/kws_daemon/          # KWS 守护进程源码、配置与唤醒词工具
├── clients/web/                  # 前端 Web UI 与 Live2D 静态托管
├── deploy/
│   ├── systemd/                  # tianyin.target 与各服务 unit 文件
│   ├── tts/                      # TTS 启动与编译脚本
│   ├── avatar/                   # Avatar CPU/GPU 启动包装脚本
│   ├── logrotate/                # 日志轮转配置
│   └── requirements/             # Python 依赖锁定文件（core-lock.txt / avatar-gpu-lock.txt）
├── runtime/                      # 非 Git 运行时（python 3.12/3.10、tts 二进制与动态库）
├── .venv/                        # 主 Python 3.12 环境（Core / KWS / Avatar CPU）
├── .venvs/avatar-gpu/            # Avatar GPU Python 3.10 环境（onnxruntime-gpu）
├── scripts/voicectl              # 统一管理 CLI
├── tests/                        # 单元测试
└── tools/                        # 自检与验收脚本

/opt/voice-agent-data/            # 非 Git 大资产与日志目录
├── avatars/                      # 数字人 profile 与模型权重
├── models/{kws,tts}/             # KWS 与 TTS 模型
└── logs/{kws,tts}/               # KWS 与 TTS 运行日志
```

## 访问地址

| 用途 | 局域网 | Tailnet |
|---|---|---|
| 语音对话（WebRTC 客户端） | `http://192.168.1.3:8000/client/` | `http://100.122.95.15:8000/client/` |
| 数字人 / 状态面板 | `http://192.168.1.3:8090/` | `http://100.122.95.15:8090/` |
| 健康检查（只读 JSON） | `http://192.168.1.3:8000/gateway/status` | `http://100.122.95.15:8000/gateway/status` |

## 常用命令

```bash
cd /opt/voice-agent

./scripts/voicectl start            # 启动 tianyin.target 常驻服务（Core/KWS/Web/Avatar）
./scripts/voicectl status           # 查看服务、端口、PID、三态与 GPU 状态
./scripts/voicectl doctor           # 全链路只读诊断
./scripts/voicectl restart          # 仅重启 Core（保留 ASR/TTS/KWS/Web/Avatar）
./scripts/voicectl stop --yes       # 停止 TTS 与 Core（保留 ASR 与 KWS）
./scripts/voicectl stop --all --yes # 停放策略置 all、停止 ASR/TTS 并停止 tianyin.target

./scripts/voicectl logs core -f     # 查看实时日志（可选 core/asr/tts/kws/web/avatar/launch）
```

## 配置说明

- **敏感配置**：`/opt/voice-agent/.env`（LLM API Key、端口/启动命令覆写等，不入库）。
- **非敏感配置**：`/opt/voice-agent/config/voice.yaml`（优先级：环境变量 > YAML > 默认值）。
  - **维护停放**：`gpu_supervisor.park` 设为 `all`、`asr`、`tts` 或 `none`（支持运行期热生效）。
  - **Avatar 推理设备**：修改后执行 `systemctl restart voice-avatar-feathertalk` 生效。
    ```yaml
    inference:
      avatar:
        device: cpu     # cpu | cuda
        gpu_id: 0       # 仅 cuda 模式使用
        fallback: error # error | cpu
    ```
    支持通过 `AVATAR_INFERENCE_DEVICE`、`AVATAR_INFERENCE_GPU_ID`、`AVATAR_INFERENCE_FALLBACK` 环境变量覆写。

## 文档索引

- [`docs/README.md`](docs/README.md) — 文档入口
- [`docs/OPERATIONS.md`](docs/OPERATIONS.md) — 日常运维、配置全表与排障手册
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — 系统架构、管线与 Event Protocol v1
- [`deploy/systemd/README.md`](deploy/systemd/README.md) — systemd 单元与部署说明
- [`clients/web/README.md`](clients/web/README.md) — Web UI 与 Live2D 前端说明

## 版本控制约定

以下内容不入库：`.env`、`.venv/`、`.venvs/`、`runtime/`、`node_modules/`、运行日志与临时备份文件。
