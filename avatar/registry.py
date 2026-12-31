"""Avatar 注册表（SPEC `docs/tasks/2026-09-13-feathertalk-avatar-profiles-spec.md` §5）。

职责:
    · 定位数据根（DEFAULT_DATA_DIR / VOICE_AVATAR_DATA_DIR）
    · ensure() 目录 + registry.yaml + builtin live2d 种子（幂等，不覆盖）
    · 把 registry 条目 + profile 的 manifest.yaml 合并为 `AvatarProfile`
    · 为 Core → FeatherTalk worker 生成 `bind()` profile spec

铁律:
    · 任何解析/IO 失败 → available=False + reason，**绝不抛异常**
    · 代码不出现任何以人物 id 为条件的分支（只认识 backend / avatar_id / manifest）
    · 只依赖 stdlib + pyyaml；不在 import 期依赖 avatar 包内其它模块
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Any, Optional

DEFAULT_DATA_DIR = "/opt/voice-agent-data/avatars"
REGISTRY_ENV = "VOICE_AVATAR_DATA_DIR"

_VALID_BACKENDS = ("live2d", "feathertalk")

# 唯一允许出现的具名常量，且只用于内置 live2d 种子（SPEC §5）。
_BUILTIN_AVATAR_ID = "live2d_haru"
_BUILTIN_ENTRY: dict[str, Any] = {
    "backend": "live2d",
    "enabled": True,
    "builtin": True,
    "display_name": "Haru",
    "assets": {"model_root": "/models/haru"},
}
_BUILTIN_MANIFEST: dict[str, Any] = {
    "version": 1,
    "avatar_id": _BUILTIN_AVATAR_ID,
    "backend": "live2d",
    "display_name": "Haru",
    "assets": {"model_root": "/models/haru"},
}
_DEFAULT_FEATHERTALK: dict[str, Any] = {
    "fps": 25,
    "device": "auto",
    "threads": 2,
    "endpoint": "http://127.0.0.1:8099",
    "video_port": 8099,
}


def _log(level: str, msg: str) -> None:
    try:
        from loguru import logger

        getattr(logger, level)(f"[avatar.registry] {msg}")
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        print(f"[avatar.registry] {msg}", file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass


def _int(value: Any, default: int) -> int:
    try:
        if value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(value)


def _empty_doc() -> dict[str, Any]:
    return {
        "version": 1,
        "defaults": {"feathertalk": dict(_DEFAULT_FEATHERTALK)},
        "avatars": {},
    }


@dataclass(frozen=True)
class AvatarProfile:
    """registry 条目 + manifest.yaml 合并后的完整档案（SPEC §5）。"""

    avatar_id: str
    backend: str
    display_name: str
    enabled: bool
    builtin: bool
    fps: int
    profile_dir: str
    manifest_path: str
    manifest: dict
    model_path: Optional[str]
    model_format: Optional[str]
    audio_encoder_path: Optional[str]
    full_body_img_dir: Optional[str]
    landmarks_dir: Optional[str]
    available: bool
    reason: str

    def capabilities(self) -> dict[str, str]:
        if self.backend == "feathertalk":
            return {"render": "server", "video": "mjpeg", "audio_in": "tts_tap"}
        return {"render": "browser", "video": "none", "audio_in": "tts_tap"}

    def to_wire(self) -> dict:
        """给前端的公开字段（不含绝对路径）。"""
        return {
            "avatar_id": self.avatar_id,
            "backend": self.backend,
            "display_name": self.display_name,
            "fps": self.fps,
            "enabled": self.enabled,
            "builtin": self.builtin,
            "available": self.available,
            "reason": self.reason,
            "capabilities": self.capabilities(),
        }


class AvatarRegistry:
    """registry.yaml 的读写封装（只依赖 stdlib + pyyaml）。"""

    def __init__(self, data_dir: str | None = None) -> None:
        self.data_dir = os.path.abspath(
            data_dir
            or os.environ.get(REGISTRY_ENV)
            or DEFAULT_DATA_DIR
        )
        self.registry_path = os.path.join(self.data_dir, "registry.yaml")
        self.profiles_dir = os.path.join(self.data_dir, "profiles")
        self.common_dir = os.path.join(self.data_dir, "common", "feathertalk")
        self.staging_dir = os.path.join(self.data_dir, ".staging")
        self.backups_dir = os.path.join(self.data_dir, "backups")

    # ------------------------------------------------------------- 基础 IO
    def ensure(self) -> None:
        """目录 + registry.yaml + builtin 条目/manifest（缺失时创建，幂等）。"""
        self._ensure_dirs()
        doc = self._read_doc()
        rebuilt = doc is None
        changed = rebuilt
        if rebuilt:
            if os.path.exists(self.registry_path):
                _log("warning", f"registry 损坏/非法，已重建: {self.registry_path}")
            doc = _empty_doc()
        else:
            changed = self._normalize_doc(doc)

        avatars = doc["avatars"]
        entry = avatars.get(_BUILTIN_AVATAR_ID)
        if not self._valid_builtin(entry):
            if entry is not None:
                _log("warning", f"builtin {_BUILTIN_AVATAR_ID} 条目损坏，已重建")
            avatars[_BUILTIN_AVATAR_ID] = dict(_BUILTIN_ENTRY)
            changed = True

        if self._write_builtin_manifest():
            changed = True

        if changed:
            self._write_doc(doc)

    def _ensure_dirs(self) -> None:
        for d in (
            self.data_dir,
            self.profiles_dir,
            self.common_dir,
            self.staging_dir,
            self.backups_dir,
        ):
            try:
                os.makedirs(d, exist_ok=True)
            except Exception as e:  # noqa: BLE001
                _log("warning", f"创建目录失败 {d}: {type(e).__name__}: {e}")

    def _normalize_doc(self, doc: dict[str, Any]) -> bool:
        changed = False
        if "version" not in doc:
            doc["version"] = 1
            changed = True
        defaults = doc.get("defaults")
        if not isinstance(defaults, dict):
            doc["defaults"] = {"feathertalk": dict(_DEFAULT_FEATHERTALK)}
            changed = True
        else:
            ft = defaults.get("feathertalk")
            if not isinstance(ft, dict):
                defaults["feathertalk"] = dict(_DEFAULT_FEATHERTALK)
                changed = True
            else:
                for key, val in _DEFAULT_FEATHERTALK.items():
                    if key not in ft:
                        ft[key] = val
                        changed = True
        if not isinstance(doc.get("avatars"), dict):
            doc["avatars"] = {}
            changed = True
        return changed

    @staticmethod
    def _valid_builtin(entry: Any) -> bool:
        return isinstance(entry, dict) and str(entry.get("backend", "")).lower() == "live2d"

    def _read_doc(self) -> Optional[dict[str, Any]]:
        if not os.path.exists(self.registry_path):
            return None
        try:
            import yaml

            with open(self.registry_path, "r", encoding="utf-8") as fh:
                data = yaml.safe_load(fh)
            return data if isinstance(data, dict) else None
        except Exception as e:  # noqa: BLE001
            _log("warning", f"读取 registry 失败: {type(e).__name__}: {e}")
            return None

    def _load(self) -> dict[str, Any]:
        doc = self._read_doc()
        if doc is None:
            return _empty_doc()
        self._normalize_doc(doc)
        return doc

    def _write_doc(self, doc: dict[str, Any]) -> bool:
        try:
            import tempfile

            import yaml

            text = yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)
            tmp = tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=self.data_dir,
                prefix=".registry.", suffix=".yaml", delete=False,
            )
            try:
                tmp.write(text)
                tmp.flush()
                os.fsync(tmp.fileno())
            finally:
                tmp.close()
            os.replace(tmp.name, self.registry_path)
            os.chmod(self.registry_path, 0o644)
            self._chown_like_parent(self.registry_path)
            return True
        except Exception as e:  # noqa: BLE001
            _log("warning", f"写 registry 失败: {type(e).__name__}: {e}")
            return False

    def _write_builtin_manifest(self) -> bool:
        path = os.path.join(self.profiles_dir, _BUILTIN_AVATAR_ID, "manifest.yaml")
        data = self._read_yaml(path)
        if isinstance(data, dict) and data.get("backend") == "live2d":
            return False
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self._chown_like_parent(os.path.dirname(path))
            self._write_yaml(path, _BUILTIN_MANIFEST)
            return True
        except Exception as e:  # noqa: BLE001
            _log("warning", f"写 builtin manifest 失败: {type(e).__name__}: {e}")
            return False

    @staticmethod
    def _read_yaml(path: str) -> Optional[dict[str, Any]]:
        try:
            import yaml

            with open(path, "r", encoding="utf-8") as fh:
                data = yaml.safe_load(fh)
            return data if isinstance(data, dict) else None
        except Exception:  # noqa: BLE001
            return None

    def _write_yaml(self, path: str, data: dict[str, Any]) -> None:
        import tempfile

        import yaml

        text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
        directory = os.path.dirname(path)
        tmp = tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=directory,
            prefix=".manifest.", suffix=".yaml", delete=False,
        )
        try:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        finally:
            tmp.close()
        os.replace(tmp.name, path)
        os.chmod(path, 0o644)
        self._chown_like_parent(path)

    def _chown_like_parent(self, path: str) -> None:
        """root 运行时把新建文件归属对齐数据根 owner（best-effort）。"""
        try:
            if os.geteuid() != 0:
                return
            st = os.stat(self.data_dir)
            if st.st_uid == 0 and st.st_gid == 0:
                return
            os.chown(path, st.st_uid, st.st_gid)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------- 查询 API
    def list(self, enabled_only: bool = False) -> list[AvatarProfile]:
        doc = self._load()
        defaults = doc.get("defaults") or {}
        out: list[AvatarProfile] = []
        for avatar_id, entry in (doc.get("avatars") or {}).items():
            if not isinstance(entry, dict):
                continue
            profile = self._build_profile(str(avatar_id), entry, defaults)
            if enabled_only and not profile.enabled:
                continue
            out.append(profile)
        return out

    def get(self, avatar_id: str) -> Optional[AvatarProfile]:
        if not avatar_id:
            return None
        doc = self._load()
        entry = (doc.get("avatars") or {}).get(avatar_id)
        if not isinstance(entry, dict):
            return None
        return self._build_profile(str(avatar_id), entry, doc.get("defaults") or {})

    def upsert(self, avatar_id: str, entry: dict) -> None:
        if not avatar_id or not isinstance(entry, dict):
            return
        doc = self._load()
        avatars = doc.setdefault("avatars", {})
        previous = avatars.get(avatar_id)
        if isinstance(previous, dict):
            merged = dict(previous)
            merged.update(entry)
            avatars[avatar_id] = merged
        else:
            avatars[avatar_id] = dict(entry)
        self._write_doc(doc)

    def default_for(self, backend: str) -> Optional[str]:
        want = str(backend or "").strip().lower()
        if not want:
            return None
        for profile in self.list(enabled_only=True):
            if profile.backend == want:
                return profile.avatar_id
        return None

    # ------------------------------------------------------------- profile 合并
    def _build_profile(
        self, avatar_id: str, entry: dict, defaults: dict
    ) -> AvatarProfile:
        backend = str(entry.get("backend") or "").strip().lower()
        enabled = _bool(entry.get("enabled"), True)
        builtin = _bool(entry.get("builtin"), False)
        display_name = str(entry.get("display_name") or avatar_id)

        profile_dir = self._abspath(
            entry.get("profile_dir") or os.path.join("profiles", avatar_id)
        )
        manifest_path = os.path.join(profile_dir, "manifest.yaml")
        manifest = self._read_yaml(manifest_path) or {}
        manifest_reason = "" if manifest else "missing_manifest"

        fps = _int(
            entry.get("fps"),
            _int(manifest.get("fps"), self._default_fps(defaults, backend)),
        )

        model_path: Optional[str] = None
        model_format: Optional[str] = None
        audio_encoder_path: Optional[str] = None
        full_body_img_dir: Optional[str] = None
        landmarks_dir: Optional[str] = None

        if backend == "feathertalk":
            model = manifest.get("model") or {}
            if model.get("path"):
                model_path = self._abspath(model["path"], base=profile_dir)
            model_format = model.get("format") or ("onnx" if model_path else None)

            encoder = manifest.get("audio_encoder") or {}
            registered = entry.get("audio_encoder")
            if registered:
                audio_encoder_path = self._abspath(registered)
            elif encoder.get("path"):
                audio_encoder_path = self._abspath(encoder["path"], base=profile_dir)

            full_body = manifest.get("full_body_img") or {}
            if full_body.get("path"):
                full_body_img_dir = self._abspath(full_body["path"], base=profile_dir)

            landmarks = manifest.get("landmarks") or {}
            if landmarks.get("path"):
                landmarks_dir = self._abspath(landmarks["path"], base=profile_dir)

        reason = self._reason(
            backend=backend,
            enabled=enabled,
            manifest_reason=manifest_reason,
            model_path=model_path,
            audio_encoder_path=audio_encoder_path,
            full_body_img_dir=full_body_img_dir,
            landmarks_dir=landmarks_dir,
        )

        return AvatarProfile(
            avatar_id=avatar_id,
            backend=backend,
            display_name=display_name,
            enabled=enabled,
            builtin=builtin,
            fps=fps,
            profile_dir=profile_dir,
            manifest_path=manifest_path,
            manifest=manifest,
            model_path=model_path,
            model_format=model_format,
            audio_encoder_path=audio_encoder_path,
            full_body_img_dir=full_body_img_dir,
            landmarks_dir=landmarks_dir,
            available=(reason == ""),
            reason=reason,
        )

    @staticmethod
    def _default_fps(defaults: dict, backend: str) -> int:
        if backend == "feathertalk":
            ft = defaults.get("feathertalk") or {}
            return _int(ft.get("fps"), 25)
        return 0

    @staticmethod
    def _reason(
        *,
        backend: str,
        enabled: bool,
        manifest_reason: str,
        model_path: Optional[str],
        audio_encoder_path: Optional[str],
        full_body_img_dir: Optional[str],
        landmarks_dir: Optional[str],
    ) -> str:
        if backend not in _VALID_BACKENDS:
            return "bad_backend"
        if not enabled:
            return "disabled"
        if manifest_reason:
            return "missing_manifest"
        if backend == "feathertalk":
            if not model_path or not os.path.isfile(model_path):
                return "missing_model"
            if not audio_encoder_path or not os.path.isfile(audio_encoder_path):
                return "missing_model"
            if not full_body_img_dir or not os.path.isdir(full_body_img_dir):
                return "missing_assets"
            if not landmarks_dir or not os.path.isdir(landmarks_dir):
                return "missing_assets"
        return ""

    def _abspath(self, path: str, base: Optional[str] = None) -> str:
        raw = os.fspath(path)
        if os.path.isabs(raw):
            return os.path.normpath(raw)
        return os.path.normpath(os.path.join(base or self.data_dir, raw))

    # ------------------------------------------------------------- worker 契约
    def bind(self, profile_id: str) -> dict:
        """Core → FeatherTalk worker 的 profile spec（SPEC §5）。失败返回 {}，不抛。"""
        try:
            profile = self.get(profile_id)
        except Exception:  # noqa: BLE001
            return {}
        if profile is None or profile.backend != "feathertalk":
            return {}
        doc = self._load()
        defaults = (doc.get("defaults") or {}).get("feathertalk") or {}
        manifest = profile.manifest or {}

        spec: dict[str, Any] = {
            "avatar_id": profile.avatar_id,
            "backend": profile.backend,
            "fps": profile.fps,
            "device": str(defaults.get("device") or "auto"),
            "threads": _int(defaults.get("threads"), 2),
        }

        resolution = manifest.get("resolution")
        if isinstance(resolution, dict):
            spec["resolution"] = resolution

        model = manifest.get("model") or {}
        spec["model"] = {
            "path": profile.model_path,
            "format": profile.model_format,
            "inputs": model.get("inputs") or {},
            "output": model.get("output"),
        }

        encoder = manifest.get("audio_encoder") or {}
        spec["audio_encoder"] = {
            "type": encoder.get("type") or "feather_hubert",
            "path": profile.audio_encoder_path,
            "sample_rate": _int(encoder.get("sample_rate"), 16000),
            "normalize": _bool(encoder.get("normalize"), True),
            "frames_per_chunk": _int(encoder.get("frames_per_chunk"), 25),
        }

        full_body = manifest.get("full_body_img") or {}
        spec["full_body_img"] = {
            "path": profile.full_body_img_dir,
            "count": _int(full_body.get("count"), 0),
            "ext": full_body.get("ext") or "jpg",
        }

        landmarks = manifest.get("landmarks") or {}
        spec["landmarks"] = {
            "path": profile.landmarks_dir,
            "count": _int(landmarks.get("count"), 0),
            "ext": landmarks.get("ext") or "lms",
            "format": landmarks.get("format") or "text",
        }
        return spec


__all__ = [
    "DEFAULT_DATA_DIR",
    "REGISTRY_ENV",
    "AvatarProfile",
    "AvatarRegistry",
]
