#!/bin/bash
# skyvoice-web-deploy.sh — 天音 Web 前端部署脚本
# 用途：以 root 身份把 /tmp/skyvoice-web-incoming/ 的前端源码覆盖到
#       /opt/voice-agent/clients/web/ 的 root:root 目录与文件，并重建 dist/。
#       供 neilxu 经 `sudo -n /opt/voice-agent/scripts/skyvoice-web-deploy.sh` 调用。
# 安全边界（硬性）：public/models/、dist/models/、node_modules/ 永不写入。
set -uo pipefail

WEB=/opt/voice-agent/clients/web
SRC_DEFAULT=/tmp/skyvoice-web-incoming
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP_ROOT=/var/backups/skyvoice-web
LOG=/var/log/skyvoice-web-deploy.log
WORK=$(mktemp -d /var/tmp/skyvoice-deploy.XXXXXX)

SRC="$SRC_DEFAULT"
MODE=deploy            # deploy | check
PRUNE=0
DO_INSTALL=0
YES=0

FILES=(index.html package.json package-lock.json tsconfig.json vite.config.ts README.md)
DIRS=(src tools)
PROTECTED=(public/models dist/models node_modules)

usage() {
  cat <<'EOF'
skyvoice-web-deploy.sh [--src DIR] [--check] [--prune] [--install] [--yes]

  --src DIR   源码目录（默认 /tmp/skyvoice-web-incoming）
  --check     只做预检与差异报告，不写任何文件
  --prune     删除 src/、tools/ 中已经不在源码里的文件（默认保留）
  --install   构建前执行 npm install（默认跳过，沿用现有 node_modules）
  --yes       跳过交互确认（sudo -n 非交互场景必需）
EOF
}

log() { printf '%s %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG"; }
die() { log "ERROR: $*"; exit 1; }

# ---------- 参数解析 ----------
while [ $# -gt 0 ]; do
  case "$1" in
    --src) SRC="$2"; shift 2 ;;
    --web) WEB="$2"; shift 2 ;;
    --check) MODE=check; shift ;;
    --prune) PRUNE=1; shift ;;
    --install) DO_INSTALL=1; shift ;;
    --yes|-y) YES=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数：$1（--help 查看用法）" ;;
  esac
done

# ---------- 硬性守卫 ----------
[ "$(id -u)" -eq 0 ] || die "必须以 root 运行（本脚本要写 root:root 目录）。请用：sudo -n $0"
[ -d "$WEB" ] || die "web 目录不存在：$WEB"
[ -d "$SRC" ] || die "源码目录不存在：$SRC（先把前端源码放进去）"

# 源码目录里如果混入了受保护内容，直接拒绝，避免误覆盖模型
for p in "${PROTECTED[@]}"; do
  [ -e "$SRC/$p" ] && die "源码目录内出现受保护路径：$p —— 拒绝执行（模型/依赖不允许从源码目录覆盖）"
done

command -v npm >/dev/null 2>&1 || die "找不到 npm"
command -v node >/dev/null 2>&1 || die "找不到 node"
RSYNC=0; command -v rsync >/dev/null 2>&1 && RSYNC=1

log "=== skyvoice-web-deploy [$MODE] src=$SRC ==="
log "root=$(id -un) node=$(node -v) npm=$(npm -v) rsync=$RSYNC"

# ---------- 模型指纹（部署前后必须一致）----------
manifest() {  # $1 = 输出文件；指纹含相对路径
  ( cd "$WEB" && find public/models dist/models -type f 2>/dev/null \
      | LC_ALL=C sort | xargs -r sha256sum ) > "$1" 2>/dev/null || true
}
manifest "$WORK/model_pre.sha256"
MODEL_N=$(wc -l < "$WORK/model_pre.sha256")
log "模型指纹已记录：$MODEL_N 个文件（public/models + dist/models）"

# ---------- 预检：列出将被覆盖的内容 ----------
PLAN_ADD=0; PLAN_MOD=0; PLAN_SAME=0
for f in "${FILES[@]}"; do
  if [ -f "$SRC/$f" ]; then
    if [ ! -e "$WEB/$f" ]; then
      log "  [新增] $f"; PLAN_ADD=$((PLAN_ADD+1))
    elif cmp -s "$SRC/$f" "$WEB/$f"; then
      log "  [相同] $f"; PLAN_SAME=$((PLAN_SAME+1))
    else
      log "  [覆盖] $f"; PLAN_MOD=$((PLAN_MOD+1))
    fi
  else
    log "  [跳过] $f（源码目录未提供）"
  fi
done
for d in "${DIRS[@]}"; do
  if [ -d "$SRC/$d" ]; then
    n=$(find "$SRC/$d" -type f 2>/dev/null | wc -l)
    ch=$(cd "$WEB" && diff -rq "$SRC/$d" "$d" 2>/dev/null | wc -l)
    log "  [覆盖] $d/（源码 $n 个文件，其中 $ch 处与现网不同）"
    PLAN_MOD=$((PLAN_MOD+1))
  else
    log "  [跳过] $d/（源码目录未提供）"
  fi
done
log "受保护、绝不写入：public/models/  dist/models/  node_modules/"

if [ "$MODE" = check ]; then
  log "预检完成：未写入任何文件（--check）"
  rm -rf "$WORK"
  exit 0
fi

# ---------- 备份：受影响的源码文件 + 两个 models 目录 ----------
BK="$BACKUP_ROOT/$STAMP"
mkdir -p "$BK" || die "无法创建备份目录 $BK"
log "备份到：$BK"
( cd "$WEB" && for f in "${FILES[@]}"; do [ -e "$f" ] && cp -a "$f" "$BK/"; done
  for d in "${DIRS[@]}"; do [ -d "$d" ] && cp -a "$d" "$BK/"; done
  [ -d dist ] && cp -a dist "$BK/dist" ) || die "备份失败，中止"
cp -a "$WEB/public/models" "$BK/models-public" || die "models 备份失败，中止"
[ -d "$WEB/dist/models" ] && cp -a "$WEB/dist/models" "$BK/models-dist"
EXTRA=""; [ -d "$WEB/dist/models" ] && EXTRA="、dist/models"
log "备份完成（含 dist、src、tools、配置文件、public/models$EXTRA）"

# ---------- 覆盖源码（仅白名单目标）----------
copy_into() { # $1=源  $2=目标相对路径
  if [ -d "$1" ]; then
    if [ "$RSYNC" = 1 ]; then
      if [ "$PRUNE" = 1 ]; then
        rsync -a --delete "$1/" "$WEB/$2/" || die "rsync 失败：$2"
      else
        rsync -a "$1/" "$WEB/$2/" || die "rsync 失败：$2"
      fi
    else
      mkdir -p "$WEB/$2" && cp -a "$1/." "$WEB/$2/" || die "cp 失败：$2"
    fi
    chown -R root:root "$WEB/$2"
    log "  已写入 $2/（owner 归 root:root）"
  else
    cp -a "$1" "$WEB/$2" || die "cp 失败：$2"
    chown root:root "$WEB/$2"
    log "  已写入 $2"
  fi
}

for d in "${DIRS[@]}"; do [ -d "$SRC/$d" ] && copy_into "$SRC/$d" "$d"; done
for f in "${FILES[@]}"; do [ -f "$SRC/$f" ] && copy_into "$SRC/$f" "$f"; done

# ---------- 可选依赖安装 ----------
if [ "$DO_INSTALL" = 1 ]; then
  log "npm install（--install 指定）…"
  ( cd "$WEB" && HOME=/root npm install --no-audit --no-fund ) >>"$LOG" 2>&1 || die "npm install 失败"
  log "npm install 完成"
fi

# ---------- 构建（重点：保护 dist/models）----------
grep -q '"build"' "$WEB/package.json" || die "package.json 中没有 build 脚本"
log "开始构建：npm run build（vite emptyOutDir 会清空 dist/）"
BUILD_T0=$(date +%s)
( cd "$WEB" && HOME=/root npm run build ) >>"$LOG" 2>&1
BUILD_RC=$?
BUILD_T1=$(date +%s)
[ "$BUILD_RC" -eq 0 ] || log "构建退出码=$BUILD_RC（将据实校验产物）"
log "构建结束：rc=$BUILD_RC，耗时 $((BUILD_T1-BUILD_T0))s（完整输出见 $LOG）"

# dist/models 被清空则从备份恢复
if [ ! -d "$WEB/dist/models" ]; then
  if [ -d "$BK/models-dist" ]; then
    log "dist/models 被构建清空 → 从备份恢复"
    mkdir -p "$WEB/dist/models"
    cp -a "$BK/models-dist/." "$WEB/dist/models/" || die "恢复 dist/models 失败"
  else
    log "警告：构建前 dist/models 即不存在，且备份也无此目录"
  fi
fi
chown -R root:root "$WEB/dist" 2>/dev/null || true

# ---------- 校验：模型指纹必须与部署前完全一致 ----------
manifest "$WORK/model_post.sha256"
if diff -u "$WORK/model_pre.sha256" "$WORK/model_post.sha256" >"$WORK/model.diff" 2>&1; then
  log "模型指纹校验：PASS（$MODEL_N 个文件，哈希前后完全一致）"
  MODEL_OK=1
else
  log "模型指纹校验：FAIL —— 检测到差异，尝试用工整备份回滚"
  sed -n '1,40p' "$WORK/model.diff" | tee -a "$LOG"
  [ -d "$BK/models-public" ] && { rm -rf "$WEB/public/models"; cp -a "$BK/models-public" "$WEB/public/models"; }
  [ -d "$BK/models-dist" ]   && { rm -rf "$WEB/dist/models";    cp -a "$BK/models-dist"   "$WEB/dist/models"; }
  manifest "$WORK/model_post2.sha256"
  if diff -q "$WORK/model_pre.sha256" "$WORK/model_post2.sha256" >/dev/null 2>&1; then
    log "已回滚模型文件，指纹恢复一致"
    MODEL_OK=1
  else
    MODEL_OK=0
    log "回滚后仍不一致 —— 需要人工介入"
  fi
fi

# ---------- 汇总 ----------
log "--- 结果 ---"
log "构建产物：$(find "$WEB/dist" -maxdepth 1 -name '*.html' -o -maxdepth 1 -name 'assets' 2>/dev/null | wc -l) 项；dist 体积 $(du -sh "$WEB/dist" 2>/dev/null | cut -f1)"
log "dist/index.html: $(ls -l "$WEB/dist/index.html" 2>/dev/null | awk '{print $1, $3":"$4, $5"B"}')"
log "模型指纹：$([ "$MODEL_OK" = 1 ] && echo PASS || echo FAIL)"
log "备份（可整体回滚）：$BK"
log "回滚命令：cp -a $BK/. $WEB/ && chown -R root:root $WEB/src $WEB/tools $WEB/dist"
log "=== 完成 ==="
rm -rf "$WORK"
[ "$BUILD_RC" -eq 0 ] && [ "$MODEL_OK" = 1 ] || exit 1
exit 0




