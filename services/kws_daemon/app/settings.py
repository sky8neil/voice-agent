"""配置加载 — 全部参数来自 config/config.yaml"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@dataclass
class Settings:
    raw: dict[str, Any]
    config_path: str

    # ---- server ----
    @property
    def bind_host(self) -> str:
        return str(self.raw.get("server", {}).get("bind_host", "127.0.0.1"))

    @property
    def port(self) -> int:
        return int(self.raw.get("server", {}).get("port", 8070))

    # ---- keyword ----
    @property
    def keyword(self) -> str:
        return str(self.raw.get("keyword", {}).get("text", ""))

    @property
    def keywords_file(self) -> str:
        return self._abs(self.raw.get("keyword", {}).get("keywords_file", "config/keywords.txt"))

    @property
    def keywords_raw_file(self) -> str:
        return self._abs(self.raw.get("keyword", {}).get("keywords_raw_file", "config/keywords_raw.txt"))

    # ---- model ----
    def _m(self, key: str, default: str = "") -> str:
        return str(self.raw.get("model", {}).get(key, default))

    @property
    def model_dir(self) -> str:
        return self._abs(self._m("dir"))

    @property
    def encoder(self) -> str:
        return os.path.join(self.model_dir, self._m("encoder"))

    @property
    def decoder(self) -> str:
        return os.path.join(self.model_dir, self._m("decoder"))

    @property
    def joiner(self) -> str:
        return os.path.join(self.model_dir, self._m("joiner"))

    @property
    def tokens(self) -> str:
        return os.path.join(self.model_dir, self._m("tokens"))

    @property
    def lexicon(self) -> str:
        return os.path.join(self.model_dir, self._m("lexicon"))

    @property
    def provider(self) -> str:
        return self._m("provider", "cpu")

    @property
    def num_threads(self) -> int:
        return int(self.raw.get("model", {}).get("num_threads", 1))

    @property
    def keywords_score(self) -> float:
        return float(self.raw.get("model", {}).get("keywords_score", 1.0))

    @property
    def keywords_threshold(self) -> float:
        return float(self.raw.get("model", {}).get("keywords_threshold", 0.25))

    @property
    def model_name(self) -> str:
        return os.path.basename(self.model_dir.rstrip("/"))

    # ---- audio ----
    @property
    def sample_rate(self) -> int:
        return int(self.raw.get("audio", {}).get("sample_rate", 16000))

    @property
    def channels(self) -> int:
        return int(self.raw.get("audio", {}).get("channels", 1))

    @property
    def sample_format(self) -> str:
        return str(self.raw.get("audio", {}).get("sample_format", "pcm_s16le"))

    @property
    def tail_padding_seconds(self) -> float:
        return float(self.raw.get("audio", {}).get("tail_padding_seconds", 0.66))

    # ---- logging ----
    @property
    def log_level(self) -> str:
        return str(self.raw.get("logging", {}).get("level", "INFO")).upper()

    @property
    def log_file(self) -> str:
        return self._abs(self.raw.get("logging", {}).get("file", "logs/voice-kws.log"))

    @property
    def log_max_bytes(self) -> int:
        return int(self.raw.get("logging", {}).get("max_bytes", 10 * 1024 * 1024))

    @property
    def log_backup_count(self) -> int:
        return int(self.raw.get("logging", {}).get("backup_count", 5))

    # ---- state machine (预留) ----
    @property
    def active_idle_seconds(self) -> int:
        return int(self.raw.get("state_machine", {}).get("active_idle_seconds", 60))

    @property
    def warm_idle_seconds(self) -> int:
        return int(self.raw.get("state_machine", {}).get("warm_idle_seconds", 180))

    @property
    def state_machine_enabled(self) -> bool:
        return bool(self.raw.get("state_machine", {}).get("enabled", False))

    # ---- wake gate (连续 N 次命中才唤醒; 详见 app/wake_gate.py) ----
    @property
    def _wg(self) -> dict:
        return self.raw.get("wake_gate", {}) or {}

    @property
    def gate_enabled(self) -> bool:
        """False = 完全退化为旧的"单次命中即唤醒", 可一键回滚"""
        return bool(self._wg.get("enabled", False))

    @property
    def gate_require_hits(self) -> int:
        return int(self._wg.get("require_hits", 2))

    @property
    def gate_window_seconds(self) -> float:
        """第 1 次到第 N 次命中的最大跨度 (需求: 1.0 ~ 1.5s)"""
        return float(self._wg.get("window_seconds", 1.5))

    @property
    def gate_min_gap_seconds(self) -> float:
        """相邻两次命中的最小间隔, 滤掉同一次发音的重复计数"""
        return float(self._wg.get("min_gap_seconds", 0.20))

    @property
    def gate_cooldown_seconds(self) -> float:
        """放行后的静默期, 防止连说多遍重复唤醒"""
        return float(self._wg.get("cooldown_seconds", 2.0))

    @property
    def gate_require_same_keyword(self) -> bool:
        return bool(self._wg.get("require_same_keyword", True))

    @property
    def gate_emit_armed_event(self) -> bool:
        """第 1 次命中是否发 WAKE_ARMED 事件 (前端可提示"请再说一次")"""
        return bool(self._wg.get("emit_armed_event", True))

    # ------------------------------------------------------------------
    @staticmethod
    def _abs(p: str) -> str:
        return p if os.path.isabs(p) else os.path.join(ROOT, p)


def load_settings(path: str) -> Settings:
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    return Settings(raw=raw, config_path=os.path.abspath(path))
