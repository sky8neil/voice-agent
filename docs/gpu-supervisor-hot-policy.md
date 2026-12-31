# GPU 监督器策略热切换（config/voice.yaml 单点开关 · 免重启）

- 日期：2026-09-14
- 适用：ASR（vLLM :8010）/ TTS（qwentts-cpp :8021）由 `GpuWorkerSupervisor` 管理的场景
- 目标：GPU 监督器的策略开关只有一个维护点 `config/voice.yaml`，改完 **≤10 秒生效，无需重启 Core**；同时提供等价的运行期 API 热切换。

## 1. 开关在哪

统一配置：`config/voice.yaml` 的 `gpu_supervisor` 段。

```yaml
gpu_supervisor:
  control_enabled: true       # ← GPU_SUPERVISOR_CONTROL_ENABLED
  control_allow: [asr, tts]   # ← GPU_SUPERVISOR_CONTROL_ALLOW（也兼容 "asr,tts"）
  auto_recover: true          # ← GPU_SUPERVISOR_AUTO_RECOVER
  recover_grace_s: 600        # ← AUTO_RECOVER_GRACE
  park: none                  # ← GPU_SUPERVISOR_PARK（none | asr | tts | all，可逗号分隔）
```

> 优先级铁律不变：**环境变量(.env) > config/voice.yaml > 内置默认**。
> 若 `.env` 中设置了同名变量（如 `GPU_SUPERVISOR_AUTO_RECOVER`），则以 `.env` 为准。

## 2. 各开关含义

| 键 | 作用 | 常用值 |
| --- | --- | --- |
| `control_enabled` | 是否允许 supervisor 真正 `start`/`stop` worker | `true` / `false` |
| `control_allow` | 允许被启停的 worker 白名单 | `[asr, tts]` 或 `"asr,tts"` |
| `auto_recover` | worker 意外掉线后是否自动救回 | `true` / `false` |
| `recover_grace_s` | 人为停止后的保护宽限（秒） | `600` |
| `park` | **维护模式**：主动停机并禁止再启动 | `none` / `asr` / `tts` / `all` |

`park` 语义：
- `none`（默认）：行为与改动前**完全一致**。
- `all` / `asr` / `tts`：被 park 的 worker 会被 tick 主动停止（绕过常规 stop 的 peer 护栏，属显式维护动作），
  并且 `start` 一律被拒绝（状态机唤醒 / facade `ensure_ready` / 控制 API start 全拦住），`auto_recover` 也跳过。
- 改回 `none` 后**立即恢复**，worker 可按需唤醒或由 start API 拉起。
- 常规（非 park）`stop` 路径的 **peer 护栏不受影响**：对端未 READY 时仍拒绝停止。

## 3. 怎么开 / 关

### 3.1 改文件（推荐，免重启）

编辑 `config/voice.yaml` 的 `gpu_supervisor` 段并保存即可，例如“一键清空 GPU”：

```yaml
gpu_supervisor:
  park: all
```

Core 后台监控每个 tick（默认 10s）重新读取该文件；检测到变化后立即主动停止被 park 的 worker。
恢复：

```yaml
gpu_supervisor:
  park: none
```

### 3.2 运行期 API（等价，免重启、不写文件）

控制 API 仅回环（`127.0.0.1`），需 `GPU_SUPERVISOR_CONTROL_API=1` 启用。

```bash
# 1) 查看当前策略 + 来源（env|yaml|default|api）
curl -s http://127.0.0.1:8000/control/gpu-worker/policy | python3 -m json.tool

# 2) 一键停放全部 GPU worker（立即停止 ASR/TTS 并禁止再启动）
curl -s -X POST http://127.0.0.1:8000/control/gpu-worker/policy \
     -H 'Content-Type: application/json' -d '{"park":"all"}'

# 3) 关闭自动恢复（掉线 worker 不再被自动救回）
curl -s -X POST http://127.0.0.1:8000/control/gpu-worker/policy \
     -H 'Content-Type: application/json' -d '{"auto_recover":false}'
```

解除停放（恢复按需唤醒）：

```bash
curl -s -X POST http://127.0.0.1:8000/control/gpu-worker/policy \
     -H 'Content-Type: application/json' -d '{"park":"none"}'
```

非法 key / 值返回 `400`，且**不会改变任何状态**。

> API 切换是**内存态**的：之后若配置文件里对应键发生变化，则以配置文件的新值为准。

## 4. 怎么验证

### 4.1 看策略与来源

```bash
curl -s http://127.0.0.1:8000/control/gpu-worker/policy | python3 -m json.tool
```

### 4.2 看显存是否释放

```bash
# 显存总览（关注 used / free）
nvidia-smi --query-gpu=memory.used,memory.free --format=csv,noheader

# 看是哪两个进程在占显存（ASR=vllm/8000+，TTS=tts-server）
nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv
```

设置 `park: all` 后应在 ≤10s 内看到 `used` 显著下降、计算进程消失。

### 4.3 看 worker 状态

```bash
curl -s http://127.0.0.1:8000/control/gpu-worker/status | python3 -m json.tool
# 关注 asr_state / tts_state / park
```

### 4.4 日志

```bash
grep GPU_SUPERVISOR /mnt/1T/voice-agent.log | tail -n 30
```

出现 `policy refreshed ... park=all` 或 `policy applied via api` 表示热切换已生效。

## 5. 验证清单（现场）

1. 改 `gpu_supervisor.park: all` → **不重启** → ≤10s 内 `nvidia-smi` 显存被释放。
2. 改回 `park: none` → **不重启** → worker 可再次启动。
3. 改 `auto_recover: false` → **不重启** → 掉线 worker 不被自动救回。
4. 重启 Core 后 `GET /policy` 的 `park` = `config/voice.yaml` 的值。
5. 无回归：KWS / :8090 / :8099 / ComfyUI 状态与改动前一致；既有 4 个控制端点行为不变。
