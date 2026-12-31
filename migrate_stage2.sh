#!/usr/bin/env bash
# Stage 2 · 纯迁移脚本（2026-09-11）
# 把 6 个「纯可迁移」模块搬进新目录结构；旧路径保留**兼容垫片**，保证零破坏。
# 幂等：已迁移则跳过。任何一步失败即中止（set -e）。
set -euo pipefail

cd /opt/voice-agent
BK=/opt/voice-agent-backup-stage7-$(date +%Y%m%d-%H%M%S)

echo "════ 0. 阶段备份 -> $BK ════"
cp -a /opt/voice-agent "$BK"
ls "$BK" >/dev/null && echo "备份 OK"

# 1. 建目录骨架
echo
echo "════ 1. 建立目录骨架 ════"
mkdir -p \
  core/controller/processors core/session core/state core/interrupt core/gpu_manager core/events \
  services/asr services/tts services/kws services/llm \
  gateway/api gateway/websocket gateway/protocol gateway/adapters \
  clients/web clients/test_client \
  config scripts deploy/systemd docs legacy

for d in core core/controller core/controller/processors core/session core/state core/interrupt \
         core/gpu_manager core/events services services/asr services/tts services/kws services/llm \
         gateway gateway/api gateway/websocket gateway/protocol gateway/adapters \
         clients; do
  [ -f "$d/__init__.py" ] || : > "$d/__init__.py"
done
echo "骨架 OK: $(find core services gateway clients -name '__init__.py' | wc -l) 个 __init__.py"

# 2. 迁移：old_path -> new_path
echo
echo "════ 2. 迁移模块（原文移动 + 旧路径垫片）════"
move() {
  local old="$1" new="$2" note="$3"
  if [ ! -f "$old" ]; then echo "  SKIP $old (不存在或已迁移)"; return; fi
  if [ -f "$new" ]; then echo "  SKIP $old -> $new (目标已存在)"; return; fi
  cp -p "$old" "$new"
  cat > "$old" <<SHIM
"""兼容垫片（Stage 2, 2026-09-11 纯迁移）。

真实实现已迁移至: $note
本文件仅保留旧导入路径，避免破坏既有调用方（含 tests/ 与外部脚本）。
迁移为**纯移动**：逻辑逐字节未改。可安全删除（当所有调用方改用新路径后）。
"""
from $note import *          # noqa: F401,F403
SHIM
  # 显式补导私有/单例入口，确保旧路径可拿到同名对象（同一模块实例 -> 同一单例）
  case "$2" in
    core/gpu_manager/supervisor.py)
      echo "from core.gpu_manager.supervisor import get_supervisor, build_default_supervisor, WorkerSpec, GpuWorkerSupervisor  # noqa: F401" >> "$old" ;;
    core/gpu_manager/control_api.py)
      echo "from core.gpu_manager.control_api import build_router  # noqa: F401" >> "$old" ;;
    services/kws/audio_tap.py)
      echo "from services.kws.audio_tap import KwsAudioTap  # noqa: F401" >> "$old" ;;
    core/session/state_gate.py)
      echo "from core.session.state_gate import VoiceStateGate  # noqa: F401" >> "$old" ;;
    core/controller/processors/whole_response.py)
      echo "from core.controller.processors.whole_response import WholeResponseTextAggregator  # noqa: F401" >> "$old" ;;
    core/events/metrics.py)
      echo "from core.events.metrics import snapshot, set_, get, bump, update  # noqa: F401" >> "$old" ;;
  esac
  echo "  MOVE $old -> $new  (+垫片)"
}

move gpu_worker_supervisor.py      core/gpu_manager/supervisor.py                  core.gpu_manager.supervisor
move gpu_worker_control.py         core/gpu_manager/control_api.py                 core.gpu_manager.control_api
move kws_audio_tap.py              services/kws/audio_tap.py                       services.kws.audio_tap
move voice_state_gate.py           core/session/state_gate.py                      core.session.state_gate
move whole_response_aggregator.py  core/controller/processors/whole_response.py    core.controller.processors.whole_response
move kws_metrics.py                core/events/metrics.py                          core.events.metrics

# 3. 权限（进程以 neilxu 运行，只需读+目录可遍历；按仓库惯例改为 neilxu 属主）
echo
echo "════ 3. 权限 ════"
chown -R neilxu:neilxu core services gateway clients config scripts deploy docs legacy 2>/dev/null || true
find core services gateway clients -type d -exec chmod 755 {} \;
find core services gateway clients -name '*.py' -exec chmod 644 {} \;
echo "权限 OK"

echo
echo "════ 完成。备份: $BK ════"
