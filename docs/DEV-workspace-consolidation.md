# DEV — 天音工作区收编与 Avatar CPU/GPU 切换开发执行手册

- **依据规格**：[SPEC-workspace-consolidation.md](file:///opt/voice-agent/docs/SPEC-workspace-consolidation.md)
- **文档状态**：已合并全部审核勘误（定稿，无冲突项，可直接按序执行）
- **使用说明**：本手册为**确定性开发指令集**，所有路径、配置键、脚本、代码锚点、验收命令与回滚指令均已统一口径，开发者按 Phase 0 → Phase 5 顺序执行即可，无需自行决策架构。
- **执行用户说明**：涉及 `/etc/systemd/system/`、`systemctl`、`/opt` 顶层目录移动与 `chown` 的命令需 `root`；Python 自检与 git 提交使用 `neilxu`（或操作后核对文件属主）。

---

## 0. 全局统一常量表（全流程禁止偏离）

| 逻辑项 | 唯一确定值 |
|---|---|
| 主代码仓库 | `/opt/voice-agent` |
| 大资产与日志根目录 | `/opt/voice-agent-data` |
| 主 Python 3.12 运行时 | `/opt/voice-agent/runtime/python/cpython-3.12.3`（权限 `755`） |
| 主 Python 3.12 venv | `/opt/voice-agent/.venv`（供 Core、KWS、Avatar CPU 使用） |
| Avatar GPU Python 3.10 运行时 | `/opt/voice-agent/runtime/python/cpython-3.10.21`（权限 `755`） |
| Avatar GPU venv | `/opt/voice-agent/.venvs/avatar-gpu` |
| KWS 源码目录 | `/opt/voice-agent/services/kws_daemon` |
| KWS 模型目录 | `/opt/voice-agent-data/models/kws/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20` |
| KWS 日志文件 | `/opt/voice-agent-data/logs/kws/voice-kws.log`（属主 `voicekws:voicekws`） |
| TTS 二进制与动态库目录 | `/opt/voice-agent/runtime/tts` |
| TTS 模型目录 | `/opt/voice-agent-data/models/tts/qwen3-tts-0.6b-customvoice-q8` |
| TTS 启动脚本目录 | `/opt/voice-agent/deploy/tts`（`start-q8.sh`, `start-q8-logged.sh`, `build.sh`） |
| TTS 日志文件 | `/opt/voice-agent-data/logs/tts/main-8021.log`（属主 `neilxu:neilxu`） |
| Avatar 启动脚本 | `/opt/voice-agent/deploy/avatar/start-feathertalk.sh` |
| Avatar 推理配置键 | `inference.avatar.device` / `inference.avatar.gpu_id` / `inference.avatar.fallback` |
| Avatar 环境变量覆写键 | 仅 `AVATAR_INFERENCE_DEVICE` / `AVATAR_INFERENCE_GPU_ID` / `AVATAR_INFERENCE_FALLBACK` |
| 统一 systemd 目标 | `tianyin.target`（含 `voice-agent-core`、`voice-kws`、`voice-web-live2d`、`voice-avatar-feathertalk`） |
| 本次独立备份目录 | `/mnt/1T/archive/consolidation-<YYYYMMDD-HHMMSS>`（确认 `/mnt/1T` 已挂载且空间充足） |

---

## Phase 0：停机核查、限权备份与安全清理

### 0.1 停机与运行态核查（不得仅凭 `park: all` 假设已停机）
```bash
# 1) 检查所有相关服务、端口与 GPU 进程
systemctl status voice-kws voice-web-live2d voice-avatar-feathertalk --no-pager || true
ss -lntp | grep -E ':8000|:8010|:8021|:8070|:8090|:8099' || true
ps aux | grep -E 'voice_agent_stage2|vllm serve|tts-server|feathertalk_worker|serve_dist\.mjs|app\.main' | grep -v grep || true
nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv
```
若仍有运行中服务：
- 旧版 `voicectl stop --yes` 默认保留 ASR，因此使用旧版支持的整套停机命令 `/opt/voice-agent/scripts/voicectl stop --all --yes`，再执行 `systemctl stop voice-web-live2d voice-avatar-feathertalk`；
- 复查上述进程、端口与 `nvidia-smi`。若 Core 不可达但仍有受管 ASR/TTS 进程残留，先人工排查处理后再继续。

### 0.2 限权备份未入库敏感文件、生效 unit 与工作区现场
```bash
# 先导出本次独立备份目录，确认归档盘已挂载；备份动作放进子 Shell，避免 umask 077 污染后续步骤
mountpoint -q /mnt/1T || { echo "FATAL: /mnt/1T 未挂载" >&2; exit 1; }
df -h /mnt/1T
export BACKUP_DIR="/mnt/1T/archive/consolidation-$(date +%Y%m%d-%H%M%S)"
test ! -e "$BACKUP_DIR"

(
  set -euo pipefail
  umask 077
  mkdir -p "$BACKUP_DIR"/{secrets,systemd-orig,git-state}

  # 1) 限权备份敏感配置与初始关键配置
  cp -a /opt/voice-agent/.env "$BACKUP_DIR/secrets/.env"
  chmod 600 "$BACKUP_DIR/secrets/.env"
  cp -a /opt/voice-agent/config/voice.yaml "$BACKUP_DIR/secrets/voice.yaml.orig"

  # 2) 备份生效 unit、drop-in、启用状态与目录属主权限
  for u in voice-kws voice-web-live2d voice-avatar-feathertalk; do
    [ -f "/etc/systemd/system/${u}.service" ] && cp -a "/etc/systemd/system/${u}.service" "$BACKUP_DIR/systemd-orig/"
    [ -d "/etc/systemd/system/${u}.service.d" ] && cp -a "/etc/systemd/system/${u}.service.d" "$BACKUP_DIR/systemd-orig/"
    systemctl is-enabled "${u}.service" > "$BACKUP_DIR/systemd-orig/${u}.enabled" 2>&1 || true
  done
  stat -c '%a %U:%G %n' /opt/voice-agent /opt/voice-kws /opt/qwentts-cpp /opt/feathertalk /opt/voice-agent-data \
    > "$BACKUP_DIR/systemd-orig/dir-perms.txt" 2>&1 || true

  # 3) 保存当前仓库提交、未提交差异与未跟踪文件列表
  git -C /opt/voice-agent rev-parse HEAD > "$BACKUP_DIR/git-state/HEAD.txt"
  git -C /opt/voice-agent status --short > "$BACKUP_DIR/git-state/status.txt" || true
  cp -a /opt/voice-agent/scripts "$BACKUP_DIR/git-state/scripts-snapshot"
)
```

### 0.3 冻结清单归档历史备份目录并做解包校验（禁止通配符直接删除）
分两步在子 Shell 内执行（隔离 `umask 077`）：先生成清单并人工核对，再按同一份清单归档、解包 `diff -qr` 校验，全部通过后才按清单删除。

```bash
# 第一步：在 /opt 下生成 NUL 分隔的相对路径清单并人工核对
(
  set -euo pipefail
  umask 077
  cd /opt
  : "${BACKUP_DIR:?请先设置本次独立 BACKUP_DIR}"
  manifest="$BACKUP_DIR/legacy.paths0"
  test ! -e "$manifest"

  find . -mindepth 1 -maxdepth 1 -type d \
    \( -name 'voice-agent-backup-*' -o -name 'voice-agent-asr-old' \
       -o -name 'voice-kws-backup-docs-*' \) -print0 > "$manifest"
  test -s "$manifest"
  echo "=== 待归档历史备份清单 ==="
  tr '\0' '\n' < "$manifest"
)
```
人工核对输出清单无误后，继续执行归档、解包校验与清理：
```bash
# 第二步：归档 + 临时解包逐目录 diff 校验 + 按同清单删除
(
  set -euo pipefail
  umask 077
  cd /opt
  : "${BACKUP_DIR:?请先设置本次独立 BACKUP_DIR}"
  manifest="$BACKUP_DIR/legacy.paths0"
  archive="$BACKUP_DIR/opt-legacy-backups.tar.zst"
  test -s "$manifest"
  test ! -e "$archive"

  tar --zstd -cf "$archive" --null -T "$manifest"
  tar --zstd -tf "$archive" >/dev/null

  restore_dir=$(mktemp -d "$BACKUP_DIR/restore.XXXXXX")
  tar --zstd -xf "$archive" -C "$restore_dir"
  while IFS= read -r -d '' item; do
    diff -qr -- "/opt/$item" "$restore_dir/$item"
  done < "$manifest"
  rm -rf "$restore_dir"
  echo "ARCHIVE_AND_DIFF_OK"

  # 仅在上面校验通过后，按同一份清单删除原目录（禁止再用通配符）
  while IFS= read -r -d '' item; do
    rm -rf -- "/opt/$item"
  done < "$manifest"
)
```
> 若清单为空、有缺项、或任一步失败，立即中止并保留源目录。

### 0.4 清理 `/opt/voice-agent` 废文件、补齐 `.gitignore` 并打唯一基线 Tag
1. 检查并修正 `/opt/voice-agent/scripts/skyvoice-ft-*.sh`、`skyvoice-ft-smoke.py`、`skyvoice-full-backup.sh` 的属主权限，核对 `git diff` 后按需提交。
2. 删除仓库根目录已无用的手工备份文件：
   ```bash
   cd /opt/voice-agent
   rm -f qwen_realtime_stt.py.bak-preroll \
         qwen_tts_service.py.bak-prefaster \
         voice_agent_stage2.py.bak-stage2 \
         .env.bak.20260912-225048
   ```
3. 确认 `services/{asr,llm,tts}` 与 `legacy/` 无任何引用后移除：
   ```bash
   grep -rnE 'services\.(asr|llm|tts)|import legacy' /opt/voice-agent \
     --exclude-dir=.venv --exclude-dir=.git --exclude-dir=docs || true
   # 确认 0 命中后执行：
   rm -rf /opt/voice-agent/legacy /opt/voice-agent/services/{asr,llm,tts}
   ```
4. 在 `/opt/voice-agent/.gitignore` 末尾追加：
   ```gitignore
   # 收编后非 Git 运行期产物与独立 venv
   runtime/
   .venvs/
   .venv.pre-consolidation/
   services/kws_daemon/run/
   ```
5. **先提交全部变更，再打唯一基线标签**（禁止 `tag -f` 覆盖已有标签；暂存区内容不会自动进入标签）：
   ```bash
   cd /opt/voice-agent
   git add -A
   git status --short
   git commit -m "chore: pre-consolidation cleanup and gitignore"
   TAG="pre-consolidation-$(date +%Y%m%d-%H%M%S)"
   git tag "$TAG"
   echo "BASELINE_TAG=$TAG"
   ```

---

## Phase 1：主 `.venv` 去家目录化与依赖收口

### 1.1 安全导出旧依赖并重建自包含主 `.venv`
> 全流程统一使用 `python -m pip`（旧环境无 `.venv/bin/pip`），先验证解释器与 pip 可用，再导出到临时文件校验非空。

```bash
set -euo pipefail
: "${BACKUP_DIR:?请先设置本次独立 BACKUP_DIR}"

# 1) 验证旧解释器与 pip 可用，安全导出包列表到临时文件
OLD_PY=/opt/voice-agent/.venv/bin/python
"$OLD_PY" --version
"$OLD_PY" -m pip --version
tmp_freeze=$(mktemp "$BACKUP_DIR/core-old-freeze.XXXXXX")
"$OLD_PY" -m pip freeze > "$tmp_freeze"
test -s "$tmp_freeze"
grep -qE '^pipecat-ai==' "$tmp_freeze"
grep -qE '^onnxruntime==' "$tmp_freeze"
mv "$tmp_freeze" "$BACKUP_DIR/core-old-freeze.txt"

# 2) 拷贝 cpython-3.12.3 到仓库 runtime（脱离 /home/neilxu，权限 755 供 voicekws 只读执行）
mkdir -p /opt/voice-agent/runtime/python
test ! -e /opt/voice-agent/runtime/python/cpython-3.12.3
cp -a /home/neilxu/.local/share/uv/python/cpython-3.12.3-linux-x86_64-gnu \
      /opt/voice-agent/runtime/python/cpython-3.12.3
chmod -R a+rX /opt/voice-agent/runtime/python/cpython-3.12.3

# 3) 确认备份目标不存在，再备份旧 .venv 并用新解释器重建（避免目录嵌套）
test ! -e /opt/voice-agent/.venv.pre-consolidation
mv /opt/voice-agent/.venv /opt/voice-agent/.venv.pre-consolidation
/opt/voice-agent/runtime/python/cpython-3.12.3/bin/python3.12 -m venv /opt/voice-agent/.venv

# 4) 恢复原依赖 + 增装 KWS 与 Avatar CPU 所需包
NEW_PY=/opt/voice-agent/.venv/bin/python
"$NEW_PY" -m pip install --upgrade pip
"$NEW_PY" -m pip install -r "$BACKUP_DIR/core-old-freeze.txt"
"$NEW_PY" -m pip install \
  "sherpa-onnx==1.13.7" \
  "pypinyin==0.55.0" \
  "sentencepiece==0.2.2" \
  "scipy==1.15.3"

# 5) 一致性校验 + 导出锁定文件入 Git（检查无本地路径/私有地址/凭据）
"$NEW_PY" -m pip check
mkdir -p /opt/voice-agent/deploy/requirements
"$NEW_PY" -m pip freeze | sort > /opt/voice-agent/deploy/requirements/core-lock.txt
! grep -nE 'file://|@ /|token|password|sk-' /opt/voice-agent/deploy/requirements/core-lock.txt

# 6) 仅对 .venv 开放只读执行权限（不放宽整个仓库权限）
chmod -R a+rX /opt/voice-agent/.venv
```

### 1.2 Phase 1 验收与回滚
```bash
cd /opt/voice-agent
# 1) Core 原有 3 组自检
sudo -u neilxu .venv/bin/python tools/stage2_selftest.py
sudo -u neilxu .venv/bin/python tools/stage51_observer_test.py
sudo -u neilxu .venv/bin/python tools/stage52_turn_interruption_test.py

# 2) voicekws 用户权限与 sherpa_onnx 验证
sudo -u voicekws /opt/voice-agent/.venv/bin/python -c "import sherpa_onnx, fastapi, uvicorn; print('KWS_OK', sherpa_onnx.__version__)"

# 3) Avatar CPU 依赖验证
sudo -u neilxu /opt/voice-agent/.venv/bin/python -c "import onnxruntime, cv2, scipy, numpy; print('AVATAR_CPU_OK', onnxruntime.__version__)"
```
- **安全回滚**：先确认 `/opt/voice-agent/.venv.pre-consolidation/bin/python --version` 正常，再把失败环境改名隔离后恢复旧环境：
  ```bash
  /opt/voice-agent/.venv.pre-consolidation/bin/python --version
  mv /opt/voice-agent/.venv "/opt/voice-agent/.venv.failed-$(date +%Y%m%d-%H%M%S)"
  mv /opt/voice-agent/.venv.pre-consolidation /opt/voice-agent/.venv
  ```

---

## Phase 2：收编 KWS、TTS 与 Avatar（CPU 路径先完整落地）

### 2.1 初始化数据与日志目录
```bash
mkdir -p /opt/voice-agent-data/models/kws \
         /opt/voice-agent-data/models/tts \
         /opt/voice-agent-data/logs/kws \
         /opt/voice-agent-data/logs/tts
chown voicekws:voicekws /opt/voice-agent-data/logs/kws
chown neilxu:neilxu /opt/voice-agent-data/logs/tts
chmod 775 /opt/voice-agent-data/logs/kws /opt/voice-agent-data/logs/tts
```

### 2.2 收编 `voice-kws` 至 `/opt/voice-agent/services/kws_daemon/`
1. **拷贝源码与模型（仅对 KWS 目录与模型目录授予只读执行权限）**：
   ```bash
   mkdir -p /opt/voice-agent/services/kws_daemon
   cp -a /opt/voice-kws/{app,config,tests,tools,VERSION,README.md} /opt/voice-agent/services/kws_daemon/
   rm -f /opt/voice-agent/services/kws_daemon/config/*.bak-*
   rm -f /opt/voice-agent/services/kws_daemon/tools/voice-kws.service
   cp -a /opt/voice-kws/models/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20 \
         /opt/voice-agent-data/models/kws/
   chmod -R a+rX /opt/voice-agent/services/kws_daemon /opt/voice-agent-data/models/kws
   ```
2. **修改 `/opt/voice-agent/services/kws_daemon/config/config.yaml`**（同步修改 `config/pending/config.yaml` 如存在）：
   - `model.dir:` 改为 `/opt/voice-agent-data/models/kws/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`
   - `logging.file:` 改为 `/opt/voice-agent-data/logs/kws/voice-kws.log`
   - 在 `state_machine:` 段加注释说明：**`app/settings.py:129` 默认值仍会返回 `warm_idle_seconds=180`，仅作接口兼容字段保留，真实状态机以 Core `config/voice.yaml` 为准。**
3. **修复 3 个唤醒词脚本中的硬编码路径**：
   - `/opt/voice-agent/services/kws_daemon/tools/apply_wake_word.sh`：
     - `ROOT=/opt/voice-agent/services/kws_daemon`
     - 日志 grep 路径改为 `/opt/voice-agent-data/logs/kws/voice-kws.log`
   - `/opt/voice-agent/services/kws_daemon/tools/regenerate_keywords.sh`：
     - `ROOT=/opt/voice-agent/services/kws_daemon`
     - `MODEL=/opt/voice-agent-data/models/kws/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`
     - `"$ROOT/venv/bin/sherpa-onnx-cli"` 改为 `/opt/voice-agent/.venv/bin/sherpa-onnx-cli`
   - `/opt/voice-agent/services/kws_daemon/tools/revert_wake_word.sh`：
     - `ROOT=/opt/voice-agent/services/kws_daemon`
4. **更新 `/opt/voice-agent/deploy/systemd/voice-kws.service` 并同步至 `/etc/systemd/system/voice-kws.service`**：
   ```ini
   [Unit]
   Description=voice-kws — 独立 CPU 唤醒词服务 (sherpa-onnx KWS)
   Documentation=file:/opt/voice-agent/docs/SPEC-workspace-consolidation.md
   After=network-online.target
   Wants=network-online.target
   PartOf=tianyin.target
   StartLimitIntervalSec=60
   StartLimitBurst=5

   [Service]
   Type=simple
   User=voicekws
   Group=voicekws
   WorkingDirectory=/opt/voice-agent/services/kws_daemon
   Environment=PYTHONUNBUFFERED=1
   Environment=PYTHONDONTWRITEBYTECODE=1
   Environment=CUDA_VISIBLE_DEVICES=
   Environment=OMP_NUM_THREADS=1
   ExecStart=/opt/voice-agent/.venv/bin/python -m app.main --config /opt/voice-agent/services/kws_daemon/config/config.yaml
   Restart=on-failure
   RestartSec=3
   StandardOutput=journal
   StandardError=journal
   SyslogIdentifier=voice-kws
   ProtectSystem=full
   ProtectHome=read-only
   ReadWritePaths=/opt/voice-agent-data/logs/kws
   NoNewPrivileges=true
   PrivateTmp=true
   PrivateDevices=true
   ProtectKernelTunables=true
   ProtectControlGroups=true
   RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX

   [Install]
   WantedBy=tianyin.target
   ```
5. **KWS 独立验收**：
   ```bash
   cp /opt/voice-agent/deploy/systemd/voice-kws.service /etc/systemd/system/voice-kws.service
   systemd-analyze verify /etc/systemd/system/voice-kws.service
   systemctl daemon-reload
   systemctl restart voice-kws

   # 1) 轮询健康检查 + 验证 voicekws 实际读写日志正常
   for i in $(seq 1 15); do
     curl -fsS http://127.0.0.1:8070/health && break
     sleep 1
   done
   test -s /opt/voice-agent-data/logs/kws/voice-kws.log

   # 2) 运行 19 项集成测试
   /opt/voice-agent/.venv/bin/python /opt/voice-agent/services/kws_daemon/tests/run_tests.py --base-url http://127.0.0.1:8070

   # 3) 检查进程内存映射中的 ONNX Runtime 实际库路径（去重确认仅加载 sherpa_onnx 自带的一份）
   KWS_PID=$(systemctl show -p MainPID --value voice-kws)
   awk '/libonnxruntime/ {print $NF}' "/proc/${KWS_PID}/maps" | sort -u
   nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv

   # 4) 在临时副本上验证关键词生成（避免覆盖正式词表），另验证 apply --dry-run
   tmp_kws=$(mktemp -d)
   cp -a /opt/voice-agent/services/kws_daemon/config/keywords_raw.txt "$tmp_kws/"
   /opt/voice-agent/.venv/bin/sherpa-onnx-cli text2token \
     --tokens /opt/voice-agent-data/models/kws/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20/tokens.txt \
     --tokens-type phone+ppinyin \
     --lexicon /opt/voice-agent-data/models/kws/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20/en.phone \
     "$tmp_kws/keywords_raw.txt" "$tmp_kws/keywords.txt"
   test -s "$tmp_kws/keywords.txt" && rm -rf "$tmp_kws"
   bash /opt/voice-agent/services/kws_daemon/tools/apply_wake_word.sh --dry-run
   ```

### 2.3 收编 `qwentts-cpp` 至 `runtime/tts/` + `deploy/tts/` + 数据目录
1. **拷贝二进制、动态库与模型**：
   ```bash
   mkdir -p /opt/voice-agent/runtime/tts /opt/voice-agent/deploy/tts
   cp -a /opt/qwentts-cpp/build/tts-server \
         /opt/qwentts-cpp/build/libggml*.so* \
         /opt/voice-agent/runtime/tts/
   cp -a /opt/qwentts-cpp/models/qwen3-tts-0.6b-customvoice-q8 \
         /opt/voice-agent-data/models/tts/
   chmod -R a+rX /opt/voice-agent/runtime/tts /opt/voice-agent-data/models/tts
   ```
2. **创建 `/opt/voice-agent/deploy/tts/start-q8.sh`**：
   - `BIN_DIR="/opt/voice-agent/runtime/tts"`
   - `MODEL_DIR="/opt/voice-agent-data/models/tts/qwen3-tts-0.6b-customvoice-q8"`
   - `export LD_LIBRARY_PATH="$BIN_DIR:${LD_LIBRARY_PATH:-}"`
   - 校验 `"$TALKER" "$CODEC" "$BIN_DIR/tts-server"` 后 `exec "$BIN_DIR/tts-server" ...`
3. **创建 `/opt/voice-agent/deploy/tts/start-q8-logged.sh`**：
   - `SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"`
   - `PREFERRED="/opt/voice-agent-data/logs/tts/main-8021.log"`（保留 10MB × 5 轮转）
   - `exec bash "$SCRIPT_DIR/start-q8.sh" >> "$LOG" 2>&1`
4. **创建 `/opt/voice-agent/deploy/tts/build.sh`**：记录上游 `https://github.com/ServeurpersoCom/qwentts.cpp.git` commit `6cb8a29` 与 `cmake -B build -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=61` 编译及拷入 `runtime/tts/` 的复现步骤。
5. **联动修改 4 处配置与代码默认值**：
   - `/opt/voice-agent/.env`：
     - `TTS_LAUNCH_CMD=bash /opt/voice-agent/deploy/tts/start-q8-logged.sh`
     - `TTS_LAUNCH_CWD=/opt/voice-agent/runtime/tts`
     - `TTS_LOG=/opt/voice-agent-data/logs/tts/main-8021.log`
   - `/opt/voice-agent/config/voice.yaml`：
     - `logs.tts: /opt/voice-agent-data/logs/tts/main-8021.log`
   - `/opt/voice-agent/core/config/loader.py`（约第 80 行）：
     - `"logs.tts": "/opt/voice-agent-data/logs/tts/main-8021.log"`
   - `/opt/voice-agent/core/gpu_manager/supervisor.py`（第 1331–1338 行构造 TTS `WorkerSpec` 处）：
     - `launch_cmd=_env("TTS_LAUNCH_CMD", "bash /opt/voice-agent/deploy/tts/start-q8-logged.sh")`
     - **显式补上** `launch_cwd=_env("TTS_LAUNCH_CWD", "/opt/voice-agent/runtime/tts")`（原代码未传入该字段）
     - `log_path=_env("TTS_LOG", "/opt/voice-agent-data/logs/tts/main-8021.log")`
6. **TTS 独立验收（子 Shell 内执行，确保 `trap EXIT` 立即释放 8021 与显存）**：
   ```bash
   # 先确认 8021 空闲
   ! ss -lntp | grep -q ':8021 '

   (
     set -euo pipefail
     tmp_wav=$(mktemp /tmp/tts-verify.XXXXXX.wav)
     REAL_PID=""
     cleanup() {
       [ -n "$REAL_PID" ] && kill "$REAL_PID" 2>/dev/null || true
       pkill -u neilxu -f "/opt/voice-agent/runtime/tts/tts-server" 2>/dev/null || true
       rm -f "$tmp_wav"
     }
     trap cleanup EXIT

     # 以 neilxu 启动并轮询就绪（超时 45s）
     sudo -u neilxu bash -c 'cd /opt/voice-agent/runtime/tts && exec bash /opt/voice-agent/deploy/tts/start-q8-logged.sh' &
     for i in $(seq 1 45); do
       curl -fsS http://127.0.0.1:8021/health >/dev/null && break
       sleep 1
     done
     curl -fsS http://127.0.0.1:8021/health
     curl -fsS http://127.0.0.1:8021/v1/models

     # 核对实际监听 8021 的 tts-server 进程工作目录与已加载的 libggml 动态库路径
     REAL_PID=$(ss -lntp | awk '/:8021 / {match($0,/pid=([0-9]+)/,a); print a[1]; exit}')
     test -n "$REAL_PID"
     readlink "/proc/${REAL_PID}/cwd"
     awk '/libggml/ {print $NF}' "/proc/${REAL_PID}/maps" | sort -u

     # 真实合成校验：WAV 可解码且时长 > 0
     curl -fsS -X POST http://127.0.0.1:8021/v1/audio/speech \
       -H 'Content-Type: application/json' \
       -d '{"input":"测试语音合成。","voice":"serena","response_format":"wav"}' \
       --output "$tmp_wav"
     /opt/voice-agent/.venv/bin/python -c "import wave; w=wave.open('$tmp_wav','rb'); dur=w.getnframes()/w.getframerate(); assert dur>0.1, dur; print('WAV_OK dur=', round(dur,3))"
   )

   # 外层确认 8021 与对应 GPU 进程已彻底释放（否则暂停 Phase 3）
   sleep 2
   ! ss -lntp | grep -q ':8021 '
   nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv
   ```

### 2.4 新增统一配置、Avatar Worker 参数升级（CPU 路径）与启动包装脚本
> 将 `feathertalk_worker.py` 的参数解析与状态字段前置到本阶段，确保 Phase 2 启动包装脚本与 Worker 协议完全对齐。

1. **在 `/opt/voice-agent/config/voice.yaml` 新增 `inference` 段**：
   ```yaml
   # ---------------------------------------------------------------- 推理设备配置
   inference:
     avatar:
       device: cpu       # cpu | cuda（改完 systemctl restart voice-avatar-feathertalk 生效）
       gpu_id: 0         # 仅 cuda 模式使用
       fallback: error   # error（报错退出） | cpu（CUDA 失败时回退 CPU 并标记降级）
   ```
2. **更新 `/opt/voice-agent/core/config/loader.py`**：
   - `DEFAULTS` 新增：
     - `"inference.avatar.device": "cpu"`
     - `"inference.avatar.gpu_id": 0`
     - `"inference.avatar.fallback": "error"`
   - `ENV_MAP` 新增（**仅使用 3 个新覆写键，禁止复用可能为 `auto` 的旧 `FEATHERTALK_DEVICE`**）：
     - `"inference.avatar.device": ("AVATAR_INFERENCE_DEVICE",)`
     - `"inference.avatar.gpu_id": ("AVATAR_INFERENCE_GPU_ID",)`
     - `"inference.avatar.fallback": ("AVATAR_INFERENCE_FALLBACK",)`
   - `_INT_KEYS` 新增 `"inference.avatar.gpu_id"`。
   - 清理第 95 行无效默认值：`"feathertalk.checkpoint": ""`。
3. **升级 `/opt/voice-agent/avatar/feathertalk_worker.py`（Phase 2 部分：参数、状态字段与 CPU 路径）**：
   - **`parse_args()`（第 810–821 行）**：新增 3 个参数：
     - `--fallback`, `default="error"`, `choices=["error", "cpu"]`
     - `--requested-device`, `default=""`（缺省取 `--device`）
     - `--fallback-reason`, `default=""`
   - **`main()`（第 824–833 行）**：将 `fallback=args.fallback`、`requested_device=args.requested_device or args.device`、`fallback_reason=args.fallback_reason` 传入 `FeatherTalkWorker(...)`。
   - **`FeatherTalkWorker.__init__()`（第 82–150 行）**：保存 `self.fallback`、`self.requested_device`、`self._degraded = bool(fallback_reason)`、`self._fallback_reason = fallback_reason or None`、`self._actual_device = "pending_load"`。
   - **`load()` / `unload()`**：CPU 加载成功后在 `self.lock` 内设置 `self._actual_device = video_sess.get_providers()[0]`；`unload()` 重置为 `"pending_load"`。
   - **`health()` 返回体**：保留全部旧字段，新增 `"requested_device"`、`"actual_device"`（未加载模型时为 `"pending_load"`）、`"degraded"`、`"fallback_reason"`。
4. **新增 `/opt/voice-agent/deploy/avatar/start-feathertalk.sh`**（`chmod 755`）：
   - 明确解析配置来源（仅 `AVATAR_INFERENCE_*` 环境变量 > `config/voice.yaml` > 默认值），打印最终生效值及来源到 stdout。
   - 校验**原始解析结果**（不要在校验前强转 int）：`device` 仅允许 `cpu|cuda`，`fallback` 仅允许 `error|cpu`，`gpu_id` 必须匹配 `^[0-9]+$`（非法值不得静默变 0）；任意非法值写 stderr 并 **`exit 2`**。
   - `device == cpu`：设 `CUDA_VISIBLE_DEVICES=""`、`FEATHERTALK_ALLOW_CUDA=0`，`exec /opt/voice-agent/.venv/bin/python -u /opt/voice-agent/avatar/feathertalk_worker.py --host 127.0.0.1 --port 8099 --allowed-data-root /opt/voice-agent-data/avatars --device cpu --threads 2 --fallback error --requested-device cpu`。
   - `device == cuda`：设 `CUDA_VISIBLE_DEVICES="${GPU_ID}"`、`FEATHERTALK_ALLOW_CUDA=1` 与 `.venvs/avatar-gpu` 的 `LD_LIBRARY_PATH`；预检解释器、`CUDAExecutionProvider`、`nvidia-smi -i "$GPU_ID"` 及空闲显存 ≥ 800 MiB；
     - 预检通过：`exec /opt/voice-agent/.venvs/avatar-gpu/bin/python -u /opt/voice-agent/avatar/feathertalk_worker.py --host 127.0.0.1 --port 8099 --allowed-data-root /opt/voice-agent-data/avatars --device cuda --threads 2 --fallback "${FALLBACK}" --requested-device cuda`；
     - 预检失败：`fallback == error` 则写错误日志并 `exit 1`；`fallback == cpu` 则写降级日志，改用主 `.venv` 以 `--device cpu --fallback error --requested-device cuda --fallback-reason "<reason>"` 执行 `exec`（不改写 `config/voice.yaml`）。
5. **更新 `/opt/voice-agent/deploy/systemd/voice-avatar-feathertalk.service` 并同步至 `/etc/systemd/system/`**：
   - `[Unit]`：`StartLimitIntervalSec=60`、`StartLimitBurst=3`、`PartOf=tianyin.target`；
   - `[Service]`：移除硬编码的 `CUDA_VISIBLE_DEVICES=` 与 `FEATHERTALK_ALLOW_CUDA=0`；增加 **`RestartPreventExitStatus=2`**（配置错误不刷屏重启）；`ExecStart=/usr/bin/bash /opt/voice-agent/deploy/avatar/start-feathertalk.sh`；
   - `[Install]`：`WantedBy=tianyin.target`。
6. **Avatar CPU 独立验收（以 `User=neilxu` 验证启动 → 加载 → 出帧 → 卸载）**：
   ```bash
   cp /opt/voice-agent/deploy/systemd/voice-avatar-feathertalk.service /etc/systemd/system/
   systemd-analyze verify /etc/systemd/system/voice-avatar-feathertalk.service
   systemctl daemon-reload
   systemctl restart voice-avatar-feathertalk
   sleep 2
   curl -fsS http://127.0.0.1:8099/health | python3 -m json.tool
   # 预期：requested_device="cpu", actual_device="pending_load", degraded=false

   # 切到仓库根目录，以 neilxu 绑定 lang profile 并断言加载、出帧与卸载全通过
   sudo -u neilxu bash -c 'cd /opt/voice-agent && .venv/bin/python - <<'\''PY'\''
   import json, urllib.request
   from avatar.registry import AvatarRegistry
   spec = AvatarRegistry().bind("lang")
   assert spec and spec.get("avatar_id") == "lang", f"bind failed: {spec}"
   req = urllib.request.Request("http://127.0.0.1:8099/load",
       data=json.dumps(spec).encode(), headers={"Content-Type":"application/json"}, method="POST")
   load_resp = json.loads(urllib.request.urlopen(req, timeout=30).read().decode())
   assert load_resp.get("ok") is True, f"load failed: {load_resp}"
   health = json.loads(urllib.request.urlopen("http://127.0.0.1:8099/health", timeout=5).read().decode())
   assert health.get("ready") is True and health.get("actual_device") == "CPUExecutionProvider", health
   assert urllib.request.urlopen("http://127.0.0.1:8099/frame.jpg", timeout=5).status == 200
   req_u = urllib.request.Request("http://127.0.0.1:8099/unload", data=b"", method="POST")
   urllib.request.urlopen(req_u, timeout=10).read()
   h2 = json.loads(urllib.request.urlopen("http://127.0.0.1:8099/health", timeout=5).read().decode())
   assert h2.get("actual_device") == "pending_load", h2
   print("AVATAR_CPU_VERIFY_OK")
   PY'
   ```

---

## Phase 3：Core systemd 化、`tianyin.target`、日志轮转与 `voicectl` 升级

### 3.1 创建 `voice-agent-core.service`（含 `KillMode=process`）并实测进程隔离
1. **创建 `/opt/voice-agent/deploy/systemd/voice-agent-core.service`**：
   ```ini
   [Unit]
   Description=voice-agent Voice Core (controller + read-only Gateway)
   After=network-online.target
   Wants=network-online.target
   PartOf=tianyin.target
   StartLimitIntervalSec=60
   StartLimitBurst=5

   [Service]
   Type=simple
   User=neilxu
   Group=neilxu
   WorkingDirectory=/opt/voice-agent
   Environment=PYTHONUNBUFFERED=1
   EnvironmentFile=-/opt/voice-agent/.env
   ExecStart=/opt/voice-agent/.venv/bin/python -u voice_agent_stage2.py -t webrtc --host 0.0.0.0 --port 8000
   # 关键：仅向主进程发信号，防止 systemctl restart voice-agent-core 连坐杀掉受管 ASR(52s冷启)/TTS
   KillMode=process
   TimeoutStopSec=45
   Restart=on-failure
   RestartSec=5
   StandardOutput=append:/mnt/1T/voice-agent.log
   StandardError=append:/mnt/1T/voice-agent.log
   SyslogIdentifier=voice-agent-core

   [Install]
   WantedBy=tianyin.target
   ```
2. **硬前置实测（确认非交互启动 ASR 与 cgroup 进程隔离，未通过禁止切换正式入口）**：
   - 确认原 Core 已停（测试端口不隔离共享 GPU 进程）。
   - 以 `neilxu` 身份验证 ASR 启动命令（含 `ASR_LAUNCH_CMD`）可非交互执行且无密码/TTY 报错（不改外部 ASR 脚本）。
   - 安装候选 unit，将 `config/voice.yaml` 临时置 `gpu_supervisor.park: none`，执行 `systemctl start voice-agent-core`，并通过控制接口 `POST http://127.0.0.1:8000/control/gpu-worker/start/tts` 显式拉起 TTS（确认 ASR 与 TTS 均已就绪后再测重启）：
     ```bash
     # 1) 记录 Core ControlGroup、ASR/TTS 的 PID、启动时间与 cgroup
     systemctl show voice-agent-core -p MainPID -p ControlGroup --no-pager
     ps -eo pid,lstart,cmd | grep -E 'vllm serve|tts-server --model' | grep -v grep
     for p in $(pgrep -f 'vllm serve|tts-server --model'); do
       echo "=== PID $p ==="; cat "/proc/$p/cgroup"
     done

     # 2) 在非 IDLE 窗口重启 Core，复核 ASR/TTS 未被杀、PID 不变、新 Core 成功接管且无重复实例
     systemctl restart voice-agent-core
     sleep 5
     ps -eo pid,lstart,cmd | grep -E 'vllm serve|tts-server --model' | grep -v grep
     curl -fsS http://127.0.0.1:8000/control/gpu-worker/status | python3 -m json.tool
     ```
   - 只有确认 **ASR/TTS PID 与启动时间均未变化、新 Core `/control/gpu-worker/status` 正常识别且无双实例**，才视为通过。若失败，立即排查并保留原管理入口。

### 3.2 安装 `tianyin.target` 并统一自启链接
1. **新增 `/opt/voice-agent/deploy/systemd/tianyin.target`** 并复制至 `/etc/systemd/system/tianyin.target`：
   ```ini
   [Unit]
   Description=Tianyin (voice-agent) Unified Service Group
   After=network-online.target
   Wants=voice-agent-core.service voice-kws.service voice-web-live2d.service voice-avatar-feathertalk.service

   [Install]
   WantedBy=multi-user.target
   ```
2. **更新 `voice-web-live2d.service`**：`[Unit]` 增 `PartOf=tianyin.target`，`[Install]` 改为 `WantedBy=tianyin.target`，同步至 `/etc/systemd/system/`。
3. **校验并收口自启链接**（避免停用 `tianyin.target` 后子服务仍通过 `multi-user.target.wants` 单独自启）：
   ```bash
   systemd-analyze verify \
     /etc/systemd/system/tianyin.target \
     /etc/systemd/system/voice-agent-core.service \
     /etc/systemd/system/voice-kws.service \
     /etc/systemd/system/voice-web-live2d.service \
     /etc/systemd/system/voice-avatar-feathertalk.service
   systemctl daemon-reload

   # 移除旧的 multi-user.target 独立自启链接，改由 tianyin.target 统一管理
   systemctl disable voice-kws voice-web-live2d voice-avatar-feathertalk voice-agent-core 2>/dev/null || true
   systemctl enable tianyin.target voice-agent-core voice-kws voice-web-live2d voice-avatar-feathertalk
   ls -la /etc/systemd/system/multi-user.target.wants/*voice* /etc/systemd/system/tianyin.target.wants/ || true
   ```

### 3.3 改造 `/opt/voice-agent/scripts/voicectl`
1. **Core 生命周期委托 systemd**：
   - `voicectl start`：执行 `systemctl start tianyin.target` 并逐项校验 4 个服务 `is-active` 与 HTTP 就绪（`Wants=` 允许部分失败，必须逐项检查；补测单停 Core 后 `voicectl start` 能恢复 Core）。
   - `voicectl restart`：执行 `systemctl restart voice-agent-core`（仅重启 Core，保留 ASR/TTS/KWS/Web/Avatar）。
   - `voicectl stop --yes`（**普通停止，保持既有语义**）：先经 Core 控制接口停止 TTS，再执行 `systemctl stop voice-agent-core`，**默认保留 ASR 与 KWS**（保留 `--kws`、`--asr`、`--dry-run`、`--yes` 原参数兼容）。
   - `voicectl stop --all --yes`（**整套停机**）：
     1. 若 Core 可达：先下发 `POST /control/gpu-worker/policy {"park":"all"}` 阻止自动拉起，再调用 `stop/tts` 与 `stop/asr`，**检查 HTTP 状态与响应体 `ok` 字段**（防止 HTTP 200 但 `ok=false`），轮询进程与端口等待 ASR/TTS 退出（等待上限覆盖 `ASR_STOP_TIMEOUT`，注意此时 GPU 模式下 Avatar 仍占显存，只判 ASR/TTS 进程与 8010/8021 端口）；
     2. 执行 `systemctl stop tianyin.target`；
     3. 逐项检查 8000/8010/8021/8070/8090/8099 端口、相关进程与 `nvidia-smi`（确认 Avatar 也已释放显存）；
     4. 若超时，或 Core 已停止/不可达但检测到 ASR/TTS 进程残留，**不自动拉起 Core**，直接打印全部残留 PID/端口并返回非零退出码（提示先 `voicectl start` 或人工确认处理），禁止报告成功。
2. **补齐观测能力**：
   - `status` / `doctor` 增加 `web`（`:8090`）与 `avatar`（`:8099/health` + `/state`，展示 `requested_device / actual_device / degraded / fallback_reason`）；
   - `logs` 新增 `web`（`journalctl -u voice-web-live2d`）与 `avatar`（`journalctl -u voice-avatar-feathertalk`）。

### 3.4 配置日志轮转（`/opt/voice-agent/deploy/logrotate/voice-agent` → `/etc/logrotate.d/voice-agent`）
```text
/mnt/1T/voice-agent.log /mnt/1T/gpu-worker-launch.log {
    daily
    rotate 7
    maxsize 50M
    missingok
    notifempty
    copytruncate
    compress
    delaycompress
}
```

---

## Phase 4：搭建 Avatar GPU 环境、严格降级与同卡联测

### 4.1 构建独立 GPU 环境 `/opt/voice-agent/.venvs/avatar-gpu`
```bash
set -euo pipefail
# 1) 拷贝独立的 Python 3.10.21 运行时至主仓库 runtime（彻底脱离 /opt/feathertalk）
test ! -e /opt/voice-agent/runtime/python/cpython-3.10.21
cp -a /opt/feathertalk/runtime/cpython-3.10.21 /opt/voice-agent/runtime/python/cpython-3.10.21
chmod -R a+rX /opt/voice-agent/runtime/python/cpython-3.10.21

# 2) 创建独立 GPU venv 并安装锁定版本（严禁装 ORT 1.27+ CUDA 13，严禁混装 CPU 版 onnxruntime）
mkdir -p /opt/voice-agent/.venvs
test ! -e /opt/voice-agent/.venvs/avatar-gpu
/opt/voice-agent/runtime/python/cpython-3.10.21/bin/python3.10 -m venv /opt/voice-agent/.venvs/avatar-gpu
GPU_PY=/opt/voice-agent/.venvs/avatar-gpu/bin/python
"$GPU_PY" -m pip install --upgrade pip
"$GPU_PY" -m pip install \
  "numpy==2.2.6" "opencv-python-headless==5.0.0.93" "scipy==1.15.3" \
  coloredlogs flatbuffers humanfriendly packaging protobuf sympy mpmath \
  "onnxruntime-gpu==1.23.2" \
  "nvidia-cudnn-cu12==9.1.0.70" "nvidia-cublas-cu12"

# 3) 一致性校验 + 导出锁定文件入 Git
"$GPU_PY" -m pip check
"$GPU_PY" -m pip freeze | sort > /opt/voice-agent/deploy/requirements/avatar-gpu-lock.txt
! grep -nE 'file://|@ /|token|password|sk-' /opt/voice-agent/deploy/requirements/avatar-gpu-lock.txt

# 4) 验证 CUDAExecutionProvider 可用
LD_LIBRARY_PATH="/opt/voice-agent/.venvs/avatar-gpu/lib/python3.10/site-packages/nvidia/cudnn/lib:/opt/voice-agent/.venvs/avatar-gpu/lib/python3.10/site-packages/nvidia/cublas/lib" \
CUDA_VISIBLE_DEVICES=0 \
"$GPU_PY" -c "import onnxruntime as o; print(o.__version__, o.get_available_providers()); assert 'CUDAExecutionProvider' in o.get_available_providers()"
```

### 4.2 补齐 `/opt/voice-agent/avatar/feathertalk_worker.py` 的 CUDA 严格校验与安全降级
在 Phase 2 改动基础上，完善 `load()` / `_prepare()` / `_prewarm()` 的 CUDA 路径：
1. **覆盖 `_prepare()` 与 `_prewarm()` 两步**：
   - `device == "cuda"` 时，先要求音频与视频会话均使用 `["CUDAExecutionProvider"]`（不附带 `CPUExecutionProvider`），分别校验 `video_sess.get_providers()[0] == "CUDAExecutionProvider"` 与 `audio_sess.get_providers()[0] == "CUDAExecutionProvider"`（捕捉无异常的静默 CPU 回退），再执行 `_prewarm()` 并复核。
2. **明确区分“设备失败”与“业务数据失败”**：
   - 人物文件缺失、路径越界、JSON 非法等错误（`ValueError` / `FileNotFoundError`）**绝不触发降级**，直接返回 `ok: false` 并保留上一人物及其设备状态。
   - 仅当 CUDA provider 不可用、会话创建报 ORT/CUDA 异常、静默回退 CPU 或 `_prewarm()` CUDA 失败时：
     - `fallback == "error"`：直接返回 `ok: false`（保留旧人物与旧设备状态）；
     - `fallback == "cpu"`：两路会话一起改用 `["CPUExecutionProvider"]` 重新 `_prepare()` + `_prewarm()` 一次，成功则标记 `degraded=True`、`fallback_reason="cuda_load_failed: <detail>"`。
3. **原子更新与恢复清除**：
   - 加载成功后在同一 `with self.lock:` 块内原子更新人物、`_actual_device`、`_degraded`、`_fallback_reason`；
   - 若后续重新加载 CUDA 成功，**清除旧的 `_degraded` 与 `_fallback_reason`**。

### 4.3 CPU ↔ GPU 切换、独立 Profiling、同卡并发与双层故障验收
1. **CPU → GPU → CPU 切换对比**（每次只改 `config/voice.yaml` 的 `inference.avatar.device` + `systemctl restart voice-avatar-feathertalk`）：
   - 重启后必须先加载 `lang` 并确认 `ready: true`，再对比：
     - `GET /health`：`requested_device`、`actual_device`、`degraded`、`fallback_reason`；
     - `GET /state`：`fps_actual`、`last_infer_ms`、`queue_depth`、`dropped_audio_bytes`；
   - 使用相同人物与固定音频，预热后连续采样，记录帧率、单帧耗时中位数与 P95、CPU 占用与显存峰值；切回 `cpu` 后确认 `nvidia-smi` 中 Avatar 显存归零。
2. **独立 ONNX Runtime Profiling 验收脚本**（不放进生产启动路径）：
   - 新增验收脚本 `tools/verify_avatar_ort_profile.py`，分别对 `model.onnx` 与 `feather_hubert.onnx` 开启 `SessionOptions.enable_profiling = True` 跑若干帧，解析 profile JSON 统计 CUDA vs CPU 算子占比，确认核心计算确实落在 GPU。
3. **P4 8 GB 同卡并发压测**：
   - `gpu_supervisor.park: none` + `inference.avatar.device: cuda`，启动整套服务；
   - 在 ASR 常驻 + 唤醒触发 TTS 合成 + Avatar 持续推理期间，持续采样 `nvidia-smi` 显存峰值与进程列表，确认三进程共存无 OOM、无退出、音画正常。
4. **双层故障注入验收**：
   - **层 1（启动预检）**：`device: cuda` 下临时设 `gpu_id: 9`：
     - `fallback: error` → 明确失败并触发 `StartLimitBurst=3` 停止重试；修正配置后执行 `systemctl reset-failed voice-avatar-feathertalk` 再重启恢复；
     - `fallback: cpu` → 自动降级到 CPU，`/health`（空载时 `actual_device="pending_load"`，加载后 `"CPUExecutionProvider"`、`degraded=true`）与 `voicectl status` 正确显示，`config/voice.yaml` 未被改写。
   - **层 2（加载期单元测试）**：在 `tests/test_feathertalk_fallback.py` 中用 mock/替身模拟 ORT 会话创建失败、预热失败与静默回退 CPU，分别验证 `fallback=error` 失败并保留旧人物、`fallback=cpu` 双路回退并标记降级、再次加载 GPU 成功后清除降级状态。

---

## Phase 5：盲测验收、文档同步与延迟退场

### 5.1 旧目录改名盲测 + 主机重启验收
1. 核对 Phase 0 备份的初始 `config/voice.yaml`（`$BACKUP_DIR/secrets/voice.yaml.orig`），避免把 Phase 3 临时设置的 `park: none` 当成初始值。
2. **先完整停机、检查退出码与端口释放，再一次性校验 3 个源目录与目标名后改名**（避免运行中旧进程掩盖路径或中途部分改名）：
   ```bash
   set -euo pipefail
   /opt/voice-agent/scripts/voicectl stop --all --yes
   ! ss -lntp | grep -qE ':8000 |:8010 |:8021 |:8070 |:8090 |:8099 '
   for d in voice-kws qwentts-cpp feathertalk; do
     test -d "/opt/${d}"
     test ! -e "/opt/${d}.disabled"
   done
   for d in voice-kws qwentts-cpp feathertalk; do
     mv "/opt/${d}" "/opt/${d}.disabled"
   done
   ```
3. 执行全套冷启动与验收：
   - `systemctl start tianyin.target`
   - `/opt/voice-agent/scripts/voicectl status && /opt/voice-agent/scripts/voicectl doctor`
   - `cd /opt/voice-agent/clients/web && node tools/audit_boundary.mjs`（确认 0 命中）
   - 执行真实唤醒词 → ASR → LLM → TTS → Avatar 完整对话验收 + `/opt/voice-agent/scripts/voicectl stop --all --yes` 整套停机验收。
4. 安排一次主机重启（`reboot`），重启后核查开机策略、权限、启动顺序与 `voicectl doctor` 全绿；最后恢复测试前的停放策略与设备配置。
5. **若盲测失败的完整回滚步骤**：
   - 停止全部新服务并 `systemctl disable tianyin.target`；
   - 将 `/opt/{voice-kws,qwentts-cpp,feathertalk}.disabled` 改回原名；
   - 还原代码至 Phase 0 基线标签、恢复 `.venv.pre-consolidation`、还原 `$BACKUP_DIR/secrets/.env` 与 `$BACKUP_DIR/systemd-orig/` 下所有 unit/drop-in；
   - 移除新增的 `tianyin.target`、`voice-agent-core.service` 与 `/etc/logrotate.d/voice-agent`，执行 `systemctl daemon-reload` 并按迁移前状态复核。

### 5.2 文档同步与 Git 提交
同步更新以下 4 份文档后提交推送：
- `docs/OPERATIONS.md`：更新服务清单、路径、`tianyin.target`、`voicectl stop --all`、`inference.avatar` 切换步骤。
- `docs/ARCHITECTURE.md`：更新目录树与部署结构说明。
- `deploy/systemd/README.md`：补充 `voice-agent-core.service`（含 `KillMode=process`）与 `tianyin.target`。
- `docs/CHANGELOG.md`：按维护约定追加 4–6 行收编记录。

### 5.3 延迟退场（完整冷启动 + 主机重启 + 稳定运行满 7 天后执行）
```bash
set -euo pipefail
: "${BACKUP_DIR:?请指定归档目录}"
# 单独归档 FeatherTalk 离线训练工具并做解包 diff 校验
archive="$BACKUP_DIR/feathertalk-train-repo.tar.zst"
test ! -e "$archive"
tar --zstd -cf "$archive" -C /opt feathertalk.disabled
restore_dir=$(mktemp -d "$BACKUP_DIR/ft-restore.XXXXXX")
tar --zstd -xf "$archive" -C "$restore_dir"
diff -qr /opt/feathertalk.disabled "$restore_dir/feathertalk.disabled"
rm -rf "$restore_dir"

# 校验通过后清理旧运行目录与旧 venv 备份
rm -rf /opt/voice-kws.disabled /opt/qwentts-cpp.disabled /opt/feathertalk.disabled \
       /opt/voice-agent/.venv.pre-consolidation
```
