# FeatherTalk 搬 GPU 实施文档（方案 / Runbook）

- 文档日期：2026-09-14
- 适用机器：NAS（Debian 13，本文件所在机器）
- 目标组件：天音（voice-agent）FeatherTalk 数字人 worker（`:8099`）
- 文档性质：**方案与操作手册。撰写时未执行任何迁移动作** —— 未安装 GPU 版运行时、未新建 GPU 环境、未改任何服务或 unit、未运行 GPU 推理。
- 现状：worker 跑在 **CPU**（`CPUExecutionProvider`），`last_infer_ms ≈ 47.58ms/帧`，25fps 目标达不到（约 20fps，RTF≈1.24，队列持续积压）。

---

## 1. 本机实际环境（全部实测取值，写文档时现状）

### 1.1 显卡
| 项 | 值 |
|---|---|
| 型号 | **NVIDIA Tesla P4**（UUID `GPU-188882b4-3e99-7d99-0499-035112ad5b58`） |
| 架构 / 计算能力 | **Pascal / sm_61**（2016 年架构，**无 Tensor Core**） |
| 显存 | 总 **7680 MiB**；已用 **4521 MiB**；空闲 **3079 MiB** |
| 驱动 | **580.95.05** |
| 驱动报告的最高 CUDA | **13.0** |
| 当前占卡进程 | ComfyUI（`1206`，约 106 MiB）、ASR vLLM（`42811`，约 4408 MiB） |

### 1.2 已有的 CUDA/cuDNN 资源（本机既有，无需新装 toolkit）
- CUDA toolkit：`/usr/local/cuda-12.2`（含 `libcublas`/`libcublasLt`），`/usr/local/cuda` 为其符号链接
- ollama 自带的 CUDA 运行库：`/usr/local/lib/ollama/cuda_v12/libcublas.so.12.8.5.5`（CUDA **12.8** 系列）
- 已有 pip 形式的 cuDNN 9：`/opt/faster-qwen3-tts-bench/.venv/.../nvidia_cudnn_cu12-9.1.0.70`、`nvidia_cublas_cu12-12.1.3.1`

### 1.3 worker 现状（不迁移时）
| 项 | 值 |
|---|---|
| unit | `/etc/systemd/system/voice-avatar-feathertalk.service`（仓库副本：`deploy/systemd/voice-avatar-feathertalk.service`） |
| 运行用户 | `User=neilxu` `Group=neilxu`（**不改**） |
| 独立环境 | **`/opt/feathertalk/.venv`**，**Python 3.10.21** |
| 运行时 | `onnxruntime==1.23.2`，可用 provider 仅 `['AzureExecutionProvider','CPUExecutionProvider']` |
| 依赖 | numpy 2.2.6 / opencv-python-headless 5.0.0.93 / scipy 1.15.3 / coloredlogs / flatbuffers / humanfriendly / packaging / protobuf / sympy / mpmath |
| 启动命令 | `/opt/feathertalk/.venv/bin/python -u /opt/voice-agent/avatar/feathertalk_worker.py --host 127.0.0.1 --port 8099 --allowed-data-root /opt/voice-agent-data/avatars --device cpu --threads 2` |
| 模型 | `model.onnx` 21.86MB（视觉，5.46M 参数 / 144×144）、`feather_hubert.onnx` 13.51MB（3.36M 参数） |

---

## 2. 现在为什么是 CPU：三个关闭点（都在同样的地方）

代码**本来就支持 GPU**，只是被显式关掉了。

**代码侧**（`avatar/feathertalk_worker.py:157-166`，原样引用）：
```python
def _providers(self) -> list:
    avail = ort.get_available_providers()
    want_cuda = self.device == "cuda" or (
        self.device == "auto"
        and "CUDAExecutionProvider" in avail
        and os.environ.get("FEATHERTALK_ALLOW_CUDA") == "1"
    )
    if want_cuda and "CUDAExecutionProvider" in avail:
        return ["CUDAExecutionProvider", "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]
```

**unit 侧**（三处，缺一不可）：
| 位置 | 当前值 | 作用 |
|---|---|---|
| `ExecStart` 末尾 | `--device cpu` | 直接命令 worker 用 CPU |
| `Environment=` | `CUDA_VISIBLE_DEVICES=`（**置空**） | 对整个进程隐藏所有 GPU |
| `Environment=` | `FEATHERTALK_ALLOW_CUDA=0` | `--device auto` 时的开关（当前用不到，因已写死 cpu） |

**结论**：搬迁不需要改代码架构，只需
① 准备一个**带 GPU 版运行时的新独立环境**；
② 把 unit 里的上述三处改掉 + 把解释器指到新环境；
③ 重启该 worker 并验证。

---

## 3. 版本选型（按 P4 这张卡的实际兼容性）

### 3.1 ONNX Runtime 官方兼容表（摘自 onnxruntime.ai CUDA Execution Provider 文档）
| ONNX Runtime | CUDA | cuDNN |
|---|---|---|
| 1.27.x 及以上 | **13.0** | 9.x |
| **1.26.x ~ 1.21.x** | **12.8** | **9.x**（1.27 之前的默认构建） |
| 1.20.x / 1.19.x | 12.x | 9.x |
| 1.18.1 | 12.x | 9.x（要求 cuDNN 9） |
| 1.17.x 及以下 | 12.x | 8.x |

官方同时明确：*"ONNX Runtime built with cuDNN 8.x is not compatible with cuDNN 9.x, and vice versa."*；且 CUDA 小版本兼容（12.8 构建可跑在任意 12.x 环境）。

### 3.2 本机选定组合（**推荐**）
| 组件 | 选定版本 | 理由 |
|---|---|---|
| `onnxruntime-gpu` | **==1.23.2** | 与现有 CPU 环境**同版本**，唯一差异是 provider → A/B 对比最干净；属 1.21–1.26 区间 = **CUDA 12.8 构建** |
| CUDA 运行库 | **CUDA 12.8 系列**（pip `nvidia-*` 轮子；本机另有 12.2 toolkit） | 12.x 构建可跑在任意 12.x（小版本兼容） |
| cuDNN | **9.x**（本机已有 9.1.0.70 的 pip 版可复用同版本） | ORT ≥1.18.1 要求 cuDNN 9 |
| Python | **3.10**（与旧环境一致） | 减少变量 |

### 3.3 明确避开
- **不要用 ORT 1.27+（默认 CUDA 13.0 构建）**：Pascal（sm_61）是 2016 年的老架构，属于最早被新 CUDA 版本淘汰的范围；CUDA 13 + Pascal 组合风险高（典型症状：provider 初始化失败或 `no kernel image is available for execution on the device`）。
- **不要混装 cuDNN 8 与 9**（互不兼容）。
- **不要同时装 `onnxruntime` 与 `onnxruntime-gpu`**（在新环境里只装 GPU 版）。
- **不要动 `/opt/feathertalk/.venv`**（保留它是回滚的底气）。

---

## 4. 新建独立 Python 环境（不动旧环境）

约定：新环境放 **`/opt/feathertalk-gpu/.venv`**，与旧环境物理隔离，回滚只需把 unit 指回去。

```bash
# 4.1 新建空环境（Python 3.10，与旧环境一致）
uv venv --python 3.10 /opt/feathertalk-gpu/.venv

# 4.2 装依赖：非 ORT 部分严格对齐旧环境的版本，仅 ORT 换成 GPU 版
uv pip install --python /opt/feathertalk-gpu/.venv/bin/python \
  "numpy==2.2.6" "opencv-python-headless==5.0.0.93" "scipy==1.15.3" \
  coloredlogs flatbuffers humanfriendly packaging protobuf sympy mpmath \
  "onnxruntime-gpu==1.23.2" \
  "nvidia-cudnn-cu12==9.1.0.70" "nvidia-cublas-cu12"

# 4.3 关键一步：验证 provider 真的可用（只看列表还不够，见 §6）
/opt/feathertalk-gpu/.venv/bin/python -c \
  "import onnxruntime as o; print(o.__version__); print(o.get_available_providers())"
# 期望输出包含：CUDAExecutionProvider
```

**库路径**：pip 安装的 `nvidia-*` 轮子位于
`/opt/feathertalk-gpu/.venv/lib/python3.10/site-packages/nvidia/{cudnn,cublas,...}/lib`，
默认不在动态库搜索路径上，需要在服务环境里显式给出（见 §5）。

---

## 5. 切换步骤（改 unit，§2 的三处 + 解释器）

> 前提：本文件只是手册，**执行前需得到明确授权**；worker unit 属受保护对象，改动后必须 `daemon-reload` + 重启该 worker。**不得顺手重启其他服务**（KWS 1229 / ASR 42704 / Web 8090 / Core 8000 / TTS / Gateway）。

需要同步**两个文件**（仓库副本 + 系统生效副本）：
`/opt/voice-agent/deploy/systemd/voice-avatar-feathertalk.service` 与 `/etc/systemd/system/voice-avatar-feathertalk.service`

改动点（示例 diff 语义）：
```
-Environment=CUDA_VISIBLE_DEVICES=
-Environment=FEATHERTALK_ALLOW_CUDA=0
+# 让进程能看到 0 号卡（P4）
+Environment=CUDA_VISIBLE_DEVICES=0
+# --device auto 时允许 CUDA（若直接写 --device cuda 可省）
+Environment=FEATHERTALK_ALLOW_CUDA=1
+# pip 形式 cuDNN/cuBLAS 的库路径
+Environment=LD_LIBRARY_PATH=/opt/feathertalk-gpu/.venv/lib/python3.10/site-packages/nvidia/cudnn/lib:/opt/feathertalk-gpu/.venv/lib/python3.10/site-packages/nvidia/cublas/lib

-ExecStart=/opt/feathertalk/.venv/bin/python -u /opt/voice-agent/avatar/feathertalk_worker.py \
-  --host 127.0.0.1 --port 8099 --allowed-data-root /opt/voice-agent-data/avatars --device cpu --threads 2
+ExecStart=/opt/feathertalk-gpu/.venv/bin/python -u /opt/voice-agent/avatar/feathertalk_worker.py \
+  --host 127.0.0.1 --port 8099 --allowed-data-root /opt/voice-agent-data/avatars --device cuda --threads 2
```
保持不变：`User=neilxu`、`MemoryMax=4G`、`ProtectSystem=full`、`ReadWritePaths`、`Restart=on-failure`。
（说明：`MemoryMax` 是 **cgroup 内存**限制，**不限制显存**，无需因 GPU 调整。）

生效：
```bash
systemctl daemon-reload
systemctl restart voice-avatar-feathertalk     # 只重启这一个 worker
systemctl status  voice-avatar-feathertalk --no-pager
```

---

## 6. 验收标准（必须真数据，不接受"provider 列表里有"就算过）

| # | 检查项 | 命令 / 位置 | 通过标准 |
|---|---|---|---|
| 1 | provider 生效 | `curl -s http://127.0.0.1:8099/health` | `device` 字段显示 **CUDAExecutionProvider** |
| 2 | 真推理跑通（非空跑） | `/avatar/switch` 切到 `feathertalk/lang` 后看 `/health` | `frames_generated` 持续增长、无异常退出 |
| 3 | 单帧耗时 | `/health` 的 `last_infer_ms` | 由 **47.58ms** 显著下降（预期 **3–10ms**，属推算） |
| 4 | 帧率/RTF | 用既有测量脚本复跑同一段音频 | **fps 达标 25**、**RTF < 1**、`queue_depth` 不再单调累积 |
| 5 | 显存占用 | `nvidia-smi --query-compute-apps=pid,used_memory,process_name --format=csv` | 出现 worker 的 PID，占用**约 0.4–1.0 GB** |
| 6 | 不影响他人 | 同上 + ComfyUI/vLLM 仍正常 | 两个原有进程未被 OOM 踢掉 |
| 7 | 画面通路 | `curl -sI http://127.0.0.1:8099/frame.jpg`；`:8090/` 页面 | 200 + 1278×720，画面正常、不黑屏 |
| 8 | 回滚可用 | §7 | 一条命令回到 CPU 且功能恢复 |

---

## 7. 回滚（必须保持随时可回）

因为新环境与旧环境**物理隔离**，回滚 = 把 unit 改回原样：
1. 恢复 `ExecStart` 解释器为 `/opt/feathertalk/.venv/bin/python`、`--device cpu`
2. 恢复 `Environment=CUDA_VISIBLE_DEVICES=`（置空）与 `FEATHERTALK_ALLOW_CUDA=0`，删掉 `LD_LIBRARY_PATH` 行
3. `systemctl daemon-reload && systemctl restart voice-avatar-feathertalk`
4. 校验 `/health` 的 `device` 回到 `CPUExecutionProvider`，帧率与搬迁前一致

（旧环境 `/opt/feathertalk/.venv` 全程不动，所以回滚不需要重装任何东西；新环境可留着或稍后删除。）

---

## 8. 风险与坑（如实列出）

1. **老卡 + 新 CUDA 的组合陷阱**：必须走 CUDA 12.8 构建（ORT 1.21–1.26）。装了 1.27+（CUDA 13）大概率失败。
2. **cuDNN 大版本必须与 ORT 匹配**（此处 9.x），且 cuDNN 8 与 9 不可混用。
3. **动态库路径**：pip 版 cuDNN/cuBLAS 不在默认搜索路径，漏了 `LD_LIBRARY_PATH` 会报找不到 `libcudnn.so.9`。
4. **显存共享**：卡上已有 ASR vLLM（约 4.4GB）+ ComfyUI。当前空闲 3079 MiB，够用（需约 1GB），但若 ASR 之后扩容/增长，可能挤压 → 建议搬迁时**同机观察一段时间的显存水位**。
5. **Pascal 特性**：无 Tensor Core；fp16 收益有限（官方另有 fp16 的 MNN 量化模型，但那是另一条 C++ 路线，不在本次范围）。
6. **首次加载延迟**：模型加载与 CUDA context 初始化会一次性增加启动耗时，属正常。
7. **不要顺手重启别的服务**，也不要改 worker 的 `User=`。
8. **unit 有两份副本**（仓库 + `/etc`），只改一份会导致"看起来改了但没生效"或下次重装回退。

---

## 9. 显存需求估算（撰写本文件时所做的估算，未实跑）

| 组成 | 大小 | 依据 |
|---|---|---|
| 视觉模型权重 | ~22 MB | 官方 5.46M 参数 × 4B ≈ 21.8MB，与 `model.onnx` 21.86MB 吻合 |
| FeatherHuBERT 权重 | ~13.4 MB | 官方 `docs/WEIGHTS.md` 3.36M 参数，与 `feather_hubert.onnx` 13.51MB 吻合 |
| 激活/工作区 | < 200 MB | 输入仅 144×144 + 0.5s 音频块（worker 已分块调 HuBERT，`_chunk_samples = 320×25`） |
| ORT CUDA EP + cuDNN/cuBLAS 运行时 | **300–800 MB** | 框架固定开销（与模型大小无关），为主项 |
| **合计** | **约 0.4–1.0 GB** | 保守按 **1.5 GB** 预留 |

对照本机：空闲 **3079 MiB** → 放得下，占用 <20%。
官方佐证"模型极小"：上游 README 声明可**纯 CPU 运行**、**可部署移动端**，并提供 fp16 的 `feathertalk_144_fp16.mnn` 可单线程 CPU 跑。

**收益推算（非实测）**：CPU 47.58ms/帧 → P4 对这类小模型通常快 5–15 倍 → **预计 3–10ms/帧**，RTF 由 1.24 降到约 **0.15–0.4**，25fps 应可达标且有余量。

---

## 10. 撰写本文件时的"未做"声明

- 未安装 `onnxruntime-gpu`，未新建 `/opt/feathertalk-gpu/.venv`
- 未修改任何 unit / 服务 / 代码 / 配置
- 未运行任何 GPU 推理
- 本文件是**唯一产物**

后续若决定实施，请按 §4 → §5 → §6 顺序执行，并保留 §7 的回滚路径。
