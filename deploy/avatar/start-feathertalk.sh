#!/usr/bin/env bash
# ============================================================================
# FeatherTalk Avatar Worker 启动包装脚本
#
# 配置解析优先级（唯一口径）：
#   AVATAR_INFERENCE_* 环境变量 > /opt/voice-agent/config/voice.yaml > 内置默认值
# 不读取 .env，不复用旧 FEATHERTALK_DEVICE。
#
# 退出码：
#   0  worker 正常退出
#   1  device=cuda 预检失败且 fallback=error（由 systemd StartLimitBurst 兜底）
#   2  配置值非法（systemd RestartPreventExitStatus=2 禁止刷屏重启）
# ============================================================================
set -euo pipefail

REPO_ROOT="/opt/voice-agent"
CONFIG_YAML="$REPO_ROOT/config/voice.yaml"
MAIN_PY="$REPO_ROOT/.venv/bin/python"
GPU_VENV="$REPO_ROOT/.venvs/avatar-gpu"
GPU_PY="$GPU_VENV/bin/python"
WORKER="$REPO_ROOT/avatar/feathertalk_worker.py"
DATA_ROOT="/opt/voice-agent-data/avatars"
HOST="127.0.0.1"
PORT="8099"
THREADS="2"
MIN_FREE_MIB=800

log_err() {
  echo "[start-feathertalk] ERROR: $*" >&2
}

# ---- 解析原始配置值（不做任何 int 强转） ----
PARSE_PY="$MAIN_PY"
if [ ! -x "$PARSE_PY" ]; then
  PARSE_PY="python3"
fi

parsed_config="$("$PARSE_PY" - "$CONFIG_YAML" <<'PY'
import os
import sys

path = sys.argv[1]
data = {}
try:
    import yaml
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
except Exception:
    data = {}


def yaml_value(key):
    cur = data
    for part in ("inference", "avatar"):
        if not isinstance(cur, dict):
            return None, False
        cur = cur.get(part)
    if isinstance(cur, dict) and key in cur:
        val = cur.get(key)
        if val is not None and str(val) != "":
            return val, True
    return None, False


items = (
    ("device", "AVATAR_INFERENCE_DEVICE", "cpu"),
    ("gpu_id", "AVATAR_INFERENCE_GPU_ID", "0"),
    ("fallback", "AVATAR_INFERENCE_FALLBACK", "error"),
)

for key, env_name, default in items:
    env_val = os.environ.get(env_name)
    if env_val is not None and env_val != "":
        raw, source = env_val, f"env:{env_name}"
    else:
        yaml_val, found = yaml_value(key)
        if found:
            raw, source = str(yaml_val), f"yaml:{path}"
        else:
            raw, source = default, "default"
    raw = str(raw).replace("\r", "\\r").replace("\n", "\\n")
    print(f"{key}\t{raw}\t{source}")
PY
)"

DEVICE_RAW=""
DEVICE_SRC=""
GPU_ID_RAW=""
GPU_ID_SRC=""
FALLBACK_RAW=""
FALLBACK_SRC=""

while IFS=$'\t' read -r _key _val _src; do
  [ -n "$_key" ] || continue
  case "$_key" in
    device)   DEVICE_RAW="$_val";   DEVICE_SRC="$_src" ;;
    gpu_id)   GPU_ID_RAW="$_val";   GPU_ID_SRC="$_src" ;;
    fallback) FALLBACK_RAW="$_val"; FALLBACK_SRC="$_src" ;;
  esac
done <<< "$parsed_config"

# ---- 校验原始值（先校验后转换；非法值 exit 2） ----
if [[ ! "$DEVICE_RAW" =~ ^(cpu|cuda)$ ]]; then
  log_err "invalid inference.avatar.device='${DEVICE_RAW}' (source=${DEVICE_SRC}); allowed: cpu|cuda"
  exit 2
fi
if [[ ! "$FALLBACK_RAW" =~ ^(error|cpu)$ ]]; then
  log_err "invalid inference.avatar.fallback='${FALLBACK_RAW}' (source=${FALLBACK_SRC}); allowed: error|cpu"
  exit 2
fi
if [[ ! "$GPU_ID_RAW" =~ ^[0-9]+$ ]]; then
  log_err "invalid inference.avatar.gpu_id='${GPU_ID_RAW}' (source=${GPU_ID_SRC}); must match ^[0-9]+\$"
  exit 2
fi

# 校验通过后再规范化 gpu_id
GPU_ID="$(printf '%s' "$GPU_ID_RAW" | sed 's/^0*//')"
GPU_ID="${GPU_ID:-0}"

echo "[start-feathertalk] effective configuration:"
echo "  inference.avatar.device=${DEVICE_RAW} (source=${DEVICE_SRC})"
echo "  inference.avatar.gpu_id=${GPU_ID_RAW} (source=${GPU_ID_SRC})"
echo "  inference.avatar.fallback=${FALLBACK_RAW} (source=${FALLBACK_SRC})"

# ---- CPU 分支 ----
if [ "$DEVICE_RAW" = "cpu" ]; then
  export CUDA_VISIBLE_DEVICES=""
  export FEATHERTALK_ALLOW_CUDA=0
  exec "$MAIN_PY" -u "$WORKER" \
    --host "$HOST" --port "$PORT" --allowed-data-root "$DATA_ROOT" \
    --device cpu --threads "$THREADS" --fallback error --requested-device cpu
fi

# ---- CUDA 分支 ----
export CUDA_VISIBLE_DEVICES="$GPU_ID"
export FEATHERTALK_ALLOW_CUDA=1
export LD_LIBRARY_PATH="$GPU_VENV/lib/python3.10/site-packages/nvidia/cudnn/lib:$GPU_VENV/lib/python3.10/site-packages/nvidia/cublas/lib:${LD_LIBRARY_PATH:-}"

PRECHECK_REASON=""

precheck_fail() {
  PRECHECK_REASON="$1"
  return 1
}

cuda_precheck() {
  if [ ! -x "$GPU_PY" ]; then
    precheck_fail "gpu venv python missing: $GPU_PY"
    return 1
  fi

  local out
  if ! out="$("$GPU_PY" -c 'import onnxruntime as o; assert "CUDAExecutionProvider" in o.get_available_providers()' 2>&1)"; then
    out="${out//$'\n'/ }"
    precheck_fail "CUDAExecutionProvider unavailable: ${out:0:300}"
    return 1
  fi

  if ! command -v nvidia-smi >/dev/null 2>&1; then
    precheck_fail "nvidia-smi not found"
    return 1
  fi
  if ! nvidia-smi -i "$GPU_ID" >/dev/null 2>&1; then
    precheck_fail "nvidia-smi -i ${GPU_ID} failed"
    return 1
  fi

  local free_mib
  if ! free_mib="$(nvidia-smi -i "$GPU_ID" --query-gpu=memory.free --format=csv,noheader,nounits 2>/dev/null | head -n 1 | tr -d '[:space:]')"; then
    precheck_fail "failed to query free memory on GPU ${GPU_ID}"
    return 1
  fi
  if [[ ! "$free_mib" =~ ^[0-9]+$ ]]; then
    precheck_fail "unexpected free memory value on GPU ${GPU_ID}: '${free_mib}'"
    return 1
  fi
  if [ "$free_mib" -lt "$MIN_FREE_MIB" ]; then
    precheck_fail "GPU ${GPU_ID} free memory ${free_mib} MiB < ${MIN_FREE_MIB} MiB"
    return 1
  fi
  return 0
}

if cuda_precheck; then
  exec "$GPU_PY" -u "$WORKER" \
    --host "$HOST" --port "$PORT" --allowed-data-root "$DATA_ROOT" \
    --device cuda --threads "$THREADS" --fallback "$FALLBACK_RAW" --requested-device cuda
fi

# 预检失败
if [ "$FALLBACK_RAW" = "error" ]; then
  log_err "CUDA precheck failed (fallback=error): ${PRECHECK_REASON}"
  exit 1
fi

echo "[start-feathertalk] WARN: CUDA precheck failed (${PRECHECK_REASON}); fallback=cpu -> starting CPU worker (config/voice.yaml unchanged)" >&2
export CUDA_VISIBLE_DEVICES=""
export FEATHERTALK_ALLOW_CUDA=0
exec "$MAIN_PY" -u "$WORKER" \
  --host "$HOST" --port "$PORT" --allowed-data-root "$DATA_ROOT" \
  --device cpu --threads "$THREADS" --fallback error \
  --requested-device cuda --fallback-reason "$PRECHECK_REASON"
