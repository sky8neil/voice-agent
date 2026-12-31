#!/usr/bin/env python3
"""FeatherTalk avatar importer（SPEC `docs/tasks/2026-09-13-feathertalk-avatar-profiles-spec.md` §4）。

用法::

    python tools/avatar_import.py --archive /path/x.tar.zst --id <name> \\
        [--data-dir /opt/voice-agent-data/avatars] [--replace] [--keep-video] [--dry-run] [--json]

12 个步骤严格按 SPEC §4 实现；任何一步失败都非零退出并**保留 staging** 供排查。
幂等：同一 id 未给 --replace 时立即报错，不做任何写操作。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Optional

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

try:  # registry 只依赖 stdlib + pyyaml；失败时仍允许 --help / --dry-run
    from avatar.registry import AvatarRegistry
    from avatar.registry import DEFAULT_DATA_DIR as _DEFAULT_DATA_DIR
    from avatar.registry import REGISTRY_ENV as _REGISTRY_ENV
except Exception:  # noqa: BLE001
    AvatarRegistry = None  # type: ignore[assignment]
    _DEFAULT_DATA_DIR = "/opt/voice-agent-data/avatars"
    _REGISTRY_ENV = "VOICE_AVATAR_DATA_DIR"

ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")

# 官方几何协议常量（SPEC §1.8）：MODEL_INFO 里写 96 与代码不符，以代码为准。
FACE_CROP = 152
FACE_INNER = 144
FACE_BORDER = 4
DEFAULT_WIDTH = 1278
DEFAULT_HEIGHT = 720

MANIFEST_VERSION = 1
IMPORTER_LABEL = "tools/avatar_import.py"


class StepError(Exception):
    """某一步失败；调用方保留 staging。"""


# --------------------------------------------------------------------- 基础工具
def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _display_name(avatar_id: str) -> str:
    return avatar_id.replace("-", " ").replace("_", " ").title()


def _link_or_copy(src: str, dst: str) -> str:
    if os.path.exists(dst):
        return "exists"
    try:
        os.link(src, dst)
        return "hardlink"
    except Exception:  # noqa: BLE001
        shutil.copy2(src, dst)
        return "copy"


def _write_yaml(path: str, data: dict) -> None:
    import yaml

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


def _chown_like(path: str, reference_dir: str) -> None:
    try:
        if os.geteuid() != 0:
            return
        st = os.stat(reference_dir)
        if st.st_uid == 0 and st.st_gid == 0:
            return
        os.chown(path, st.st_uid, st.st_gid)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="avatar_import.py",
        description="导入 FeatherTalk avatar 归档为 profile + manifest，并更新 registry.yaml。",
    )
    parser.add_argument("--archive", required=True, help="FeatherTalk .tar.zst 归档路径")
    parser.add_argument("--id", required=True, dest="avatar_id", help="人物 id（^[a-z0-9][a-z0-9_-]{1,31}$）")
    parser.add_argument("--data-dir", default=None, help="数据根（默认 $VOICE_AVATAR_DATA_DIR 或内置默认）")
    parser.add_argument("--replace", action="store_true", help="已存在 profile 时先备份再覆盖")
    parser.add_argument("--keep-video", action="store_true", help="保留归档内训练/自测 mp4（默认丢弃）")
    parser.add_argument("--dry-run", action="store_true", help="只校验与打印计划，不解压/不写盘")
    parser.add_argument("--json", action="store_true", help="以 JSON 打印最终摘要")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except StepError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


# --------------------------------------------------------------------- 主流程
def run(args: argparse.Namespace) -> int:
    data_dir = os.path.abspath(
        args.data_dir or os.environ.get(_REGISTRY_ENV) or _DEFAULT_DATA_DIR
    )
    avatar_id = args.avatar_id

    # 1) 参数校验
    if not ID_RE.match(avatar_id or ""):
        raise StepError(
            f"--id 非法: {avatar_id!r}（需匹配 ^[a-z0-9][a-z0-9_-]{{1,31}}$）"
        )
    archive = os.path.abspath(args.archive)
    if not os.path.isfile(archive):
        raise StepError(f"archive 不存在: {archive}")
    if not archive.endswith(".tar.zst"):
        raise StepError(f"archive 必须是 .tar.zst: {archive}")

    profiles_dir = os.path.join(data_dir, "profiles")
    final_dir = os.path.join(profiles_dir, avatar_id)
    exists = os.path.isdir(final_dir)

    # 2) 已存在且未 --replace → 报错退出（绝不静默覆盖）
    if exists and not args.replace:
        raise StepError(f"profile 已存在: {final_dir}（未给 --replace，拒绝覆盖）")

    if args.dry_run:
        emit(
            {
                "dry_run": True,
                "avatar_id": avatar_id,
                "archive": archive,
                "archive_bytes": os.path.getsize(archive),
                "data_dir": data_dir,
                "profile_dir": final_dir,
                "replace": bool(args.replace),
                "backup_required": bool(exists and args.replace),
                "keep_video": bool(args.keep_video),
            },
            args,
        )
        return 0

    if AvatarRegistry is None:
        raise StepError("无法导入 avatar.registry（请用项目主 venv 运行：.venv/bin/python）")

    ts = time.strftime("%Y%m%d-%H%M%S")
    staging_root = os.path.join(data_dir, ".staging", f"{avatar_id}-{ts}")
    try:
        os.makedirs(profiles_dir, exist_ok=True)
        os.makedirs(staging_root, exist_ok=True)

        backup_dir: Optional[str] = None
        if exists:
            backup_dir = os.path.join(data_dir, "backups", f"{avatar_id}-{ts}")
            os.makedirs(os.path.dirname(backup_dir), exist_ok=True)
            shutil.move(final_dir, backup_dir)

        # 3) 解压到 staging
        _extract(archive, staging_root)

        # 4) 判定导出根
        export_root = _export_root(staging_root)

        # 5) 校验 SHA256（archive 摘要 + SHA256SUMS 逐条统计）
        archive_sha = _sha256_file(archive)
        sums = _verify_sha256sums(export_root)

        # 6) 解析 MODEL_INFO.txt（缺失才回退 ONNX 内省）
        model_info = _parse_model_info(export_root)

        # 7) 发现最终模型（视觉 onnx / pth / feather_hubert）
        chosen_onnx = _find_visual_onnx(export_root)
        hubert_onnx = os.path.join(export_root, "feather_hubert.onnx")
        hubert_pth = os.path.join(export_root, "feather_hubert.pth")
        if not os.path.isfile(hubert_onnx):
            raise StepError("缺少 feather_hubert.onnx")
        if not os.path.isfile(hubert_pth):
            raise StepError("缺少 feather_hubert.pth")
        resolved_pth_name = _find_person_pth(export_root, model_info)

        # 8) 校验资产
        counts = _validate_assets(export_root)

        # 9) 落盘
        placement = _place_files(
            export_root=export_root,
            final_dir=final_dir,
            data_dir=data_dir,
            chosen_onnx=chosen_onnx,
            hubert_onnx=hubert_onnx,
            hubert_pth=hubert_pth,
            resolved_pth_name=resolved_pth_name,
            keep_video=args.keep_video,
        )

        # 10) manifest.yaml + source/import.log
        image_name, audio_name, output_name = _pick_io_names(model_info)
        manifest = _build_manifest(
            avatar_id=avatar_id,
            archive=archive,
            archive_sha=archive_sha,
            model_info=model_info,
            image_name=image_name,
            audio_name=audio_name,
            output_name=output_name,
            counts=counts,
            sums=sums,
            import_log="source/import.log",
        )
        _write_yaml(os.path.join(final_dir, "manifest.yaml"), manifest)
        _chown_like(os.path.join(final_dir, "manifest.yaml"), data_dir)

        log_lines = _import_log_lines(
            avatar_id=avatar_id,
            archive=archive,
            archive_sha=archive_sha,
            sums=sums,
            model_info=model_info,
            image_name=image_name,
            audio_name=audio_name,
            output_name=output_name,
            counts=counts,
            placement=placement,
            resolved_pth_name=resolved_pth_name,
            keep_video=args.keep_video,
        )
        _write_text(os.path.join(final_dir, "source", "import.log"), log_lines)
        _chown_like(os.path.join(final_dir, "source", "import.log"), data_dir)

        # 11) 更新 registry.yaml
        registry = AvatarRegistry(data_dir)
        registry.ensure()
        registry.upsert(
            avatar_id,
            {
                "backend": "feathertalk",
                "enabled": True,
                "display_name": _display_name(avatar_id),
                "fps": counts["fps"],
                "profile_dir": f"profiles/{avatar_id}",
                "audio_encoder": "common/feathertalk/feather_hubert.onnx",
            },
        )
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        print(f"staging 保留供排查: {staging_root}", file=sys.stderr)
        if "backup_dir" in locals() and backup_dir:
            print(f"旧 profile 备份于: {backup_dir}", file=sys.stderr)
        return 1

    # 12) 清理 staging + 摘要
    shutil.rmtree(staging_root, ignore_errors=True)
    emit(
        {
            "dry_run": False,
            "avatar_id": avatar_id,
            "profile_dir": final_dir,
            "manifest": os.path.join(final_dir, "manifest.yaml"),
            "registry": os.path.join(data_dir, "registry.yaml"),
            "archive_sha256": archive_sha,
            "fps": counts["fps"],
            "frames": counts["frames"],
            "model_pth": resolved_pth_name,
            "keep_video": bool(args.keep_video),
        },
        args,
    )
    return 0


def emit(payload: dict, args: argparse.Namespace) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if payload.get("dry_run"):
        print("[dry-run] 仅校验参数与计划，不解压、不写盘")
    for key, value in payload.items():
        print(f"  {key}: {value}")


# --------------------------------------------------------------------- 步骤实现
def _extract(archive: str, dest: str) -> None:
    proc = subprocess.run(
        ["tar", "--zstd", "-xf", archive, "-C", dest],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        raise StepError(f"解压失败 rc={proc.returncode}: {proc.stderr.strip()[:500]}")


def _export_root(staging: str) -> str:
    entries = os.listdir(staging)
    dirs = [e for e in entries if os.path.isdir(os.path.join(staging, e))]
    if len(entries) == 1 and len(dirs) == 1:
        return os.path.join(staging, dirs[0])
    return staging


def _verify_sha256sums(export_root: str) -> dict:
    sums_path = os.path.join(export_root, "SHA256SUMS")
    if not os.path.isfile(sums_path):
        return {"present": False, "verified": False, "total": 0, "passed": 0, "failed": 0}
    total = 0
    with open(sums_path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#"):
                total += 1
    proc = subprocess.run(
        ["sha256sum", "-c", "--quiet", "SHA256SUMS"],
        cwd=export_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    failed = sum(1 for line in proc.stdout.splitlines() if "FAILED" in line)
    if proc.returncode != 0 or failed:
        raise StepError(f"SHA256 校验失败: {failed}/{total} 条失败（staging 保留）")
    return {
        "present": True,
        "verified": True,
        "total": total,
        "passed": total - failed,
        "failed": failed,
    }


def _parse_model_info(export_root: str) -> dict:
    info: dict[str, Any] = {"inputs": [], "checkpoints": []}
    path = os.path.join(export_root, "MODEL_INFO.txt")
    if not os.path.isfile(path):
        return info
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except Exception as exc:  # noqa: BLE001
        raise StepError(f"读取 MODEL_INFO.txt 失败: {exc}") from exc

    match = re.search(r"\bFPS\s*[:=]\s*(\d+)", text)
    if match:
        info["fps"] = int(match.group(1))
    match = re.search(r"Resolution[^\d]*(\d+)\s*[xX]\s*(\d+)", text)
    if match:
        info["width"] = int(match.group(1))
        info["height"] = int(match.group(2))
    for inp in re.finditer(r"Input\s+'([^']+)'\s*:\s*\[([^\]]+)\]", text):
        dims = [int(x) for x in re.findall(r"\d+", inp.group(2))]
        info["inputs"].append((inp.group(1), dims))
    for out in re.finditer(r"Output\s+'([^']+)'", text):
        info["output"] = out.group(1)
    match = re.search(r"Opset\s*Version\s*[:=]\s*(\d+)", text)
    if match:
        info["opset"] = int(match.group(1))

    # 视觉模型块优先：MODEL_INFO 含多个 onnx 块，output 需取「6ch 图像输入」所在块。
    visible = None
    for block in _onnx_info_blocks(text):
        inputs, output, opset = _parse_io_block(block)
        if visible is None and any(6 in dims for _, dims in inputs):
            visible = (inputs, output, opset)
    if visible is not None:
        info["inputs"], info["output"], info["opset"] = visible
    for line in text.splitlines():
        if "checkpoint" in line.lower():
            for name in re.findall(r"[A-Za-z0-9_.\-]+\.pth", line):
                if name != "feather_hubert.pth" and name not in info["checkpoints"]:
                    info["checkpoints"].append(name)
    return info


def _onnx_info_blocks(text: str) -> list[str]:
    parts = re.split(r"(?m)^\s*\d+\.\s+[^\n]*\.onnx\s*:\s*$", text)
    blocks = [part for part in parts[1:] if part.strip()]
    return blocks or [text]


def _parse_io_block(block: str) -> tuple[list, Optional[str], Optional[int]]:
    inputs = []
    for inp in re.finditer(r"Input\s+'([^']+)'\s*:\s*\[([^\]]+)\]", block):
        dims = [int(x) for x in re.findall(r"\d+", inp.group(2))]
        inputs.append((inp.group(1), dims))
    output = None
    match = re.search(r"Output\s+'([^']+)'", block)
    if match:
        output = match.group(1)
    opset = None
    match = re.search(r"Opset\s*Version\s*[:=]\s*(\d+)", block)
    if match:
        opset = int(match.group(1))
    return inputs, output, opset


def _find_visual_onnx(export_root: str) -> str:
    onnx_files = sorted(
        name
        for name in os.listdir(export_root)
        if name.endswith(".onnx") and not name.startswith("feather_hubert")
    )
    if not onnx_files:
        raise StepError("未找到视觉 ONNX 模型")
    preferred = [name for name in onnx_files if name.endswith("_144.onnx")]
    if preferred:
        return os.path.join(export_root, preferred[0])
    for name in onnx_files:
        if _onnx_has_6ch_image(os.path.join(export_root, name)):
            return os.path.join(export_root, name)
    if len(onnx_files) == 1:
        return os.path.join(export_root, onnx_files[0])
    raise StepError(f"无法判定视觉 ONNX 模型（onnx 内省不可用）: {onnx_files}")


def _onnx_has_6ch_image(path: str) -> bool:
    try:
        import onnx
    except Exception:  # noqa: BLE001
        return False
    try:
        model = onnx.load(path)
        for inp in model.graph.input:
            dims = [d.dim_value for d in inp.type.tensor_type.shape.dim]
            if len(dims) == 4 and dims[1] == 6:
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def _find_person_pth(export_root: str, model_info: dict) -> str:
    pths = sorted(
        name
        for name in os.listdir(export_root)
        if name.endswith(".pth") and name != "feather_hubert.pth"
    )
    if not pths:
        raise StepError("未找到人物 .pth 权重")
    for name in model_info.get("checkpoints", []):
        if name in pths:
            return name
    if "last.pth" in pths:
        return "last.pth"
    return pths[-1]


def _validate_assets(export_root: str) -> dict:
    fb_dir = os.path.join(export_root, "full_body_img")
    lm_dir = os.path.join(export_root, "landmarks")
    if not os.path.isdir(fb_dir):
        raise StepError(f"缺少 full_body_img/: {fb_dir}")
    if not os.path.isdir(lm_dir):
        raise StepError(f"缺少 landmarks/: {lm_dir}")

    fb = sorted(name for name in os.listdir(fb_dir) if name.endswith(".jpg"))
    lm = sorted(name for name in os.listdir(lm_dir) if name.endswith(".lms"))
    if not fb:
        raise StepError("full_body_img/ 为空")
    if not lm:
        raise StepError("landmarks/ 为空")
    if abs(len(fb) - len(lm)) > 1:
        raise StepError(f"资产数量不一致: full_body_img={len(fb)} landmarks={len(lm)}")
    if "0.jpg" not in fb:
        raise StepError("缺少 full_body_img/0.jpg")
    if "0.lms" not in lm:
        raise StepError("缺少 landmarks/0.lms")

    random.seed(0)
    for name in random.sample(lm, min(5, len(lm))):
        _validate_lms_file(os.path.join(lm_dir, name))
    return {"frames": len(fb), "landmarks": len(lm), "fps": None}


def _validate_lms_file(path: str) -> None:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = [line.strip() for line in fh if line.strip()]
    except Exception as exc:  # noqa: BLE001
        raise StepError(f"读取 landmarks 失败 {path}: {exc}") from exc
    if not lines:
        raise StepError(f"landmarks 空文件: {path}")
    for line in lines:
        parts = line.split()
        if len(parts) != 2:
            raise StepError(f"landmarks 非文本 x y 格式: {path}: {line!r}")
        try:
            float(parts[0])
            float(parts[1])
        except ValueError as exc:
            raise StepError(f"landmarks 坐标非法: {path}: {line!r}") from exc


def _place_files(
    *,
    export_root: str,
    final_dir: str,
    data_dir: str,
    chosen_onnx: str,
    hubert_onnx: str,
    hubert_pth: str,
    resolved_pth_name: str,
    keep_video: bool,
) -> dict:
    model_dir = os.path.join(final_dir, "model")
    source_dir = os.path.join(final_dir, "source")
    os.makedirs(model_dir, exist_ok=True)
    os.makedirs(source_dir, exist_ok=True)

    for name in ("full_body_img", "landmarks"):
        os.rename(os.path.join(export_root, name), os.path.join(final_dir, name))

    os.rename(chosen_onnx, os.path.join(model_dir, "model.onnx"))

    common_dir = os.path.join(data_dir, "common", "feathertalk")
    os.makedirs(common_dir, exist_ok=True)
    common_onnx = os.path.join(common_dir, "feather_hubert.onnx")
    common_pth = os.path.join(common_dir, "feather_hubert.pth")
    method_common_onnx = _link_or_copy(hubert_onnx, common_onnx)
    method_common_pth = _link_or_copy(hubert_pth, common_pth)
    method_profile_onnx = _link_or_copy(common_onnx, os.path.join(model_dir, "feather_hubert.onnx"))

    pth_names = sorted(
        name
        for name in os.listdir(export_root)
        if name.endswith(".pth") and name != "feather_hubert.pth"
    )
    for name in pth_names:
        os.rename(os.path.join(export_root, name), os.path.join(model_dir, name))
    method_model_pth = _link_or_copy(
        os.path.join(model_dir, resolved_pth_name),
        os.path.join(model_dir, "model.pth"),
    )

    for name in ("MODEL_INFO.txt", "SHA256SUMS"):
        src = os.path.join(export_root, name)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(source_dir, name))

    kept_video: list[str] = []
    for name in sorted(os.listdir(export_root)):
        if name.endswith(".mp4"):
            if keep_video:
                os.rename(os.path.join(export_root, name), os.path.join(source_dir, name))
                kept_video.append(name)

    return {
        "common_onnx": method_common_onnx,
        "common_pth": method_common_pth,
        "profile_onnx": method_profile_onnx,
        "model_pth": method_model_pth,
        "kept_video": kept_video,
    }


def _pick_io_names(model_info: dict) -> tuple[str, str, str]:
    image = audio = None
    inputs = model_info.get("inputs") or []
    for name, dims in inputs:
        if image is None and 6 in dims:
            image = name
        elif audio is None and 40 in dims:
            audio = name
    if image is None and inputs:
        image = inputs[0][0]
    if audio is None and len(inputs) > 1:
        audio = inputs[1][0]
    return image or "input", audio or "audio", model_info.get("output") or "output"


def _build_manifest(
    *,
    avatar_id: str,
    archive: str,
    archive_sha: str,
    model_info: dict,
    image_name: str,
    audio_name: str,
    output_name: str,
    counts: dict,
    sums: dict,
    import_log: str,
) -> dict:
    fps = int(model_info.get("fps") or counts.get("fps") or 25)
    counts["fps"] = fps
    width = int(model_info.get("width") or DEFAULT_WIDTH)
    height = int(model_info.get("height") or DEFAULT_HEIGHT)
    imported_at = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
    return {
        "version": MANIFEST_VERSION,
        "avatar_id": avatar_id,
        "backend": "feathertalk",
        "display_name": _display_name(avatar_id),
        "fps": fps,
        "resolution": {
            "width": width,
            "height": height,
            "face_crop": FACE_CROP,
            "face_inner": FACE_INNER,
            "face_border": FACE_BORDER,
        },
        "model": {
            "format": "onnx",
            "path": "model/model.onnx",
            "inputs": {"image": image_name, "audio": audio_name},
            "output": output_name,
            "pth": "model/model.pth",
        },
        "audio_encoder": {
            "type": "feather_hubert",
            "path": "model/feather_hubert.onnx",
            "sample_rate": 16000,
            "normalize": True,
            "frames_per_chunk": 25,
        },
        "full_body_img": {
            "path": "full_body_img",
            "count": counts["frames"],
            "ext": "jpg",
        },
        "landmarks": {
            "path": "landmarks",
            "count": counts["landmarks"],
            "ext": "lms",
            "format": "text",
        },
        "source": {
            "archive": os.path.basename(archive),
            "archive_sha256": archive_sha,
            "sha256sums_verified": bool(sums.get("verified")),
            "model_info": "source/MODEL_INFO.txt",
            "import_log": import_log,
            "imported_at": imported_at,
            "importer": IMPORTER_LABEL,
        },
    }


def _import_log_lines(
    *,
    avatar_id: str,
    archive: str,
    archive_sha: str,
    sums: dict,
    model_info: dict,
    image_name: str,
    audio_name: str,
    output_name: str,
    counts: dict,
    placement: dict,
    resolved_pth_name: str,
    keep_video: bool,
) -> str:
    lines = [
        f"avatar_id={avatar_id}",
        f"archive={archive}",
        f"archive_sha256={archive_sha}",
        f"sha256sums_present={bool(sums.get('present'))} total={sums.get('total')} "
        f"passed={sums.get('passed')} failed={sums.get('failed')}",
        f"fps={model_info.get('fps')} resolution={model_info.get('width')}x{model_info.get('height')} "
        f"opset={model_info.get('opset')}",
        f"model_inputs image={image_name} audio={audio_name} output={output_name}",
        f"full_body_img={counts.get('frames')} landmarks={counts.get('landmarks')}",
        f"common_onnx={placement.get('common_onnx')} common_pth={placement.get('common_pth')}",
        f"profile_encoder_onnx={placement.get('profile_onnx')} model_pth={placement.get('model_pth')} "
        f"resolved={resolved_pth_name}",
        f"keep_video={keep_video} kept={','.join(placement.get('kept_video') or [])}",
        f"imported_at={_dt.datetime.now().astimezone().isoformat(timespec='seconds')}",
        f"importer={IMPORTER_LABEL}",
    ]
    return "\n".join(lines) + "\n"


def _write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


if __name__ == "__main__":
    sys.exit(main())
