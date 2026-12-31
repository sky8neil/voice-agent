# 任务书：GPU 监督器策略热切换（config/voice.yaml 单点开关 · 免重启）

- 日期：2026-09-14
- 规格/验收：Hermes（本 agent）；实现：外部编码 harness（opencode）
- 项目根：`/opt/voice-agent`

## 0. 用户原话（需求来源，逐字）
> 「B」
> 「然后你想办法改一下，把这个开关放到一个更容易维护的地方，并且开启、关闭都不需要重启。」

## 1. 目标（两件事）
1. **收口**：把 GPU 监督器的策略开关（含新增的"停放"开关）放到项目既有的统一配置 `config/voice.yaml`，成为唯一维护点。
2. **热生效**：修改该文件后 **≤10 秒生效，无需重启 Core**；同时提供等价的运行期 API 切换（同样免重启）。

## 2. 现状与锚点（已核实，行号以当前代码为准）
- `core/config/loader.py`
  - 统一配置层，优先级：**环境变量(.env) > config/voice.yaml > 内置默认**
  - `load_yaml()` 使用**永久缓存** `_YAML_CACHE`（`use_cache=True` 且 path=None 时永不失效）→ 这是"改文件不生效"的根因
  - `DEFAULTS`、`ENV_MAP`、`_INT_KEYS`、`_BOOL_KEYS`、`_coerce()` 是登记点
- `core/gpu_manager/supervisor.py`
  - `GpuWorkerSupervisor.__init__`（约 162 行）接收 `control_enabled` / `control_allow` / `auto_recover`
  - `build_default_supervisor()`（约 1040–1089 行）从 `_env("GPU_SUPERVISOR_CONTROL_ENABLED"|..._CONTROL_ALLOW|..._AUTO_RECOVER)` 读值并构造**进程级单例**（`get_supervisor()`，约 1095 行）
  - `stop()`（约 822 行）内含 **peer 护栏**：peer 未 READY 时拒绝停止（约 848 行，`guard: peer_not_ready`）
  - `auto_recover_check()`（约 932 行）：`if not self.auto_recover or not self._control_allowed(key): return`；`_intentional_stop` 标记则永久跳过
  - 监控循环：`start_monitor()`（约 995 行），每 tick 调用 `auto_recover_check(k)`（约 988 行），tick 间隔 `readiness_interval`（默认 10s）
  - `get_status()`（约 342 行）输出控制面状态
- `core/gpu_manager/control_api.py`
  - 仅回环（`request.client.host` 校验）、4 端点：`GET /health`、`GET /status`、`POST /start/{key}`、`POST /stop/{key}`
  - 由 `GPU_SUPERVISOR_CONTROL_API=1` 启用；`start/stop` 一律经 `GpuManagerFacade`
- 生产实况：ASR(on GPU ~4.4GB) 与 TTS(on GPU ~2.2GB) 由该监督器管理；peer 护栏会让"同时停两个"在常规路径上互锁

## 3. 需求

### R1 配置收口 —— `config/voice.yaml` 新增段
```yaml
gpu_supervisor:
  control_enabled: true       # ← GPU_SUPERVISOR_CONTROL_ENABLED
  control_allow: [asr, tts]   # ← GPU_SUPERVISOR_CONTROL_ALLOW
  auto_recover: true          # ← GPU_SUPERVISOR_AUTO_RECOVER
  recover_grace_s: 600        # ← AUTO_RECOVER_GRACE
  park: none                  # 新增：none | asr | tts | all（可逗号分隔）—— 维护模式
```
- 在 `loader.py` 的 `DEFAULTS` 登记上述 5 键，默认值必须等于**当前生产行为**：
  `control_enabled=true`、`control_allow="asr,tts"`、`auto_recover=true`、`recover_grace_s=600`、`park="none"`
- 在 `ENV_MAP` 登记（复用既有 ENV 名；`park` 允许可选 env `GPU_SUPERVISOR_PARK` 覆盖）
- 布尔键加入 `_BOOL_KEYS`；`control_allow` 需新增解析：兼容 yaml 列表与 `"asr,tts"` 字符串，统一归一化为 `list[str]`（去空、去重、保序）
- **优先级铁律不变**：环境变量 > yaml > 默认（对现有 .env 零影响）

### R2 loader 热重载（免重启的核心）
`load_yaml()` 的缓存改为**按文件 (mtime_ns, size) 失效**：未变→缓存；变了/读不到→重新解析并更新缓存。
- 并发安全（简单锁或原子替换即可）
- 解析失败 → 返回**上一次成功结果**并记录 `_YAML_ERRORS`，**绝不抛异常**（沿用现有容错哲学）
- 不得改变 `load_yaml(use_cache=False)` 与显式传 path 的既有语义

### R3 supervisor 策略实时刷新
- 新增 `refresh_policy()`：在监控 tick 内（`auto_recover_check` 之前）重新解析 `control_enabled / auto_recover / control_allow / recover_grace_s / park` 并写回实例字段
- **值有变化时必须打 INFO 日志**（含来源 env|yaml|default），无变化不打（避免刷屏）
- 策略不得永久冻结在 `__init__`：构造参数保留（兼容既有测试），但运行期以刷新值为准
- 刷新动作绝不能让循环抛异常（异常→保留旧值 + 打 WARNING）

### R4 停放（park）语义 —— 用户的"一键清空 GPU"
- 取值：`none`（默认，行为与现在**完全一致**）/ `all` / worker 名（`asr`、`tts` 或逗号分隔）
- 被 park 的 worker：
  1. `start()` **拒绝**：返回 `{"ok": false, "error": "parked", "guard": "parked"}`，且要拦住**所有按需唤醒入口**（状态机 leave_idle 唤醒、facade `ensure_ready`、控制 API start）
  2. 若当前在运行 → 由 tick **主动停止**，且**绕过 peer 护栏**（park 是显式维护动作；护栏只约束常规 control 路径）
  3. `auto_recover_check` 跳过（即使 auto_recover=true）
- 解除 park（`none`）后：行为立即恢复，worker 可按需唤醒或由 start API 拉起
- park 必须出现在 `get_status()` 输出中（键名 `park`）
- **禁止**削弱既有 peer 护栏对常规 stop 路径的约束

### R5 控制 API 热切换（本任务要求交付）
`control_api.py` 增加（仍仅回环、同样逐请求校验）：
- `GET /control/gpu-worker/policy` → `{"ok":true,"policy":{...},"source":{...}}`
- `POST /control/gpu-worker/policy` → body 例：`{"park":"all"}` 或 `{"auto_recover":false}`；**内存态热生效**（不写文件、不重启）；返回新策略；日志记录客户端 IP 与新值
- 非法 key/值 → 400，且**不得**改变任何状态
- 既有 4 个端点的响应结构**保持不变**（只增不改）

### R6 文档
- 新增 `docs/` 说明页：开关在哪、怎么开/关、怎么验证（含 3 条 curl 示例 + `nvidia-smi` 检查命令）
- `config/voice.yaml` 该段注释写明：**改完 ≤10s 生效，无需重启**

### R7 测试（可重复运行）
`tests/` 下新增自测脚本，至少覆盖：
1. loader：同进程内改 yaml → `load_yaml()` 返回新值（不重启）
2. 策略解析：`park=all/asr/none`、`control_allow` 列表与字符串两种写法
3. park 拦截 start（用 fake/stub spec，**不真启动进程**）
4. park 不破坏 peer 护栏（常规 stop 仍按原规则拒绝）
- **测试严禁**启动/停止真实生产进程（不得碰 8010/8021/ComfyUI/GPU）

## 4. 硬约束
- 只允许改：`core/config/loader.py`、`core/gpu_manager/supervisor.py`、`core/gpu_manager/control_api.py`、`config/voice.yaml`、`docs/**`、新增 `tests/**`
- **禁止**重启任何服务、禁止 kill 生产进程、禁止改动 `.env` 其它键
- 配置缺失/解析失败 → 行为必须与改动前一致（回落），绝不允许服务起不来
- 不引入新依赖（标准库 + 现有 pyyaml 即可）

## 5. 验收标准（由 Hermes 独立复核，不采信实现方自述）
1. `py_compile` 通过；`config/voice.yaml` 可被 `yaml.safe_load` 解析
2. 同进程改文件 → `load_yaml()` 立即返回新值（我会自写脚本复验）
3. park 拦截 start；解除后恢复
4. 现场：Core 重启后 `GET /policy` 的 park 值 = yaml 值
5. **现场（核心卖点）：改 yaml 的 park → 不重启 Core → ≤10s 内 GPU 显存被释放**
6. 现场：改回 `park: none` → 不重启 → worker 可再次启动
7. 现场：`auto_recover: false` 改完不重启 → 掉线 worker 不被自动救回
8. 无回归：KWS / :8090 / :8099 / ComfyUI 状态与改动前一致；既有 4 个端点行为不变

## 6. 交付物
- 代码 + 配置 + 文档 + 测试脚本
- 简报：改了哪些文件（路径 + 行数变化）、如何自测、已知限制/未做项
