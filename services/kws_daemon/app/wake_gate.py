"""WakeGate — 连续 N 次命中才唤醒 (防单次误触发)

设计要点
--------
* **纯时间戳状态机**, 不 import sherpa-onnx, 可离线单测 (tests/test_wake_gate.py)
* 按 client 隔离状态: 每个 /ws/audio 连接一份, 互不干扰
* 规则:
    1. 单次命中           -> 不放行, 记一次 "armed"(已就绪), 并回报距离超时还剩多久
    2. 相邻命中间隔 < min_gap_seconds
                          -> 视为同一次发音被重复计数, 丢弃 (不放行也不 arm)
    3. 从第 1 次命中起跨度 > window_seconds 的旧命中 -> 自动过期
    4. 窗口内累计满 require_hits 次 -> 放行一次, 并进入 cooldown_seconds 静默期
    5. enabled=False      -> 完全退化为旧行为(每次命中立即放行), 一键回滚
* 每次放行只发**一次** WAKE, 静默期内的后续命中一律丢弃 -> 连说三遍也只唤醒一次

为什么需要 min_gap
------------------
sherpa-onnx 命中后 KWS stream 会被 reset, 理论上存在"同一个词尾音被再计一次"的
可能; min_gap 是拿精度换取"一次发音绝不可能被算成两次"的保险。

为什么用 monotonic 而不是 wall clock
------------------------------------
音频是流式的, 判定必须跟"帧到达时刻"一致; monotonic 不受系统时间调整影响。
"""
from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass, field

log = logging.getLogger("voice-kws.gate")

MAX_KEPT_HITS = 8          # 每组最多保留的命中数, 防内存无限增长


@dataclass
class GateDecision:
    """一次命中的门控判定结果"""
    passed: bool                       # True = 放行, 应发 WAKE
    reason: str                        # passed | armed | rejected_min_gap | rejected_cooldown
    keyword: str | None = None         # 本次命中的标签
    hits_in_window: int = 0            # 本次计入后, 窗口内累计命中数
    span_seconds: float = 0.0          # 窗口内第 1 次到本次命中的时间跨度
    need_more: int = 0                 # 还差几次命中才放行 (armed 时 >0)
    # 注: need_more 必须由 WakeGate 计算(它才知道 require_hits), 不做成 property,
    #     否则 GateDecision 无法独立推导 —— 单测已抓过这个坑


@dataclass
class _ClientState:
    hits: deque = field(default_factory=lambda: deque(maxlen=MAX_KEPT_HITS))  # (ts, keyword)
    cooldown_until: float = 0.0

    def clear_hits(self) -> None:
        self.hits.clear()


class WakeGate:
    def __init__(self, settings) -> None:
        self.s = settings
        self._states: dict[str, _ClientState] = {}
        self.stats = {
            "hits_seen": 0,
            "wakes_passed": 0,
            "armed": 0,
            "rejected_min_gap": 0,
            "rejected_cooldown": 0,
        }

    # ------------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return self.s.gate_enabled

    @property
    def require_hits(self) -> int:
        return max(1, self.s.gate_require_hits)

    @property
    def window(self) -> float:
        return float(self.s.gate_window_seconds)

    @property
    def min_gap(self) -> float:
        return float(self.s.gate_min_gap_seconds)

    @property
    def cooldown(self) -> float:
        return float(self.s.gate_cooldown_seconds)

    # ------------------------------------------------------------------
    def _state(self, client: str) -> _ClientState:
        st = self._states.get(client)
        if st is None:
            st = _ClientState()
            self._states[client] = st
        return st

    def drop(self, client: str) -> None:
        """音频连接断开时清理该连接的状态"""
        self._states.pop(client, None)

    def reset(self, client: str | None = None) -> None:
        """手动清空(测试/运维用)"""
        if client is None:
            self._states.clear()
        else:
            self._states.pop(client, None)

    # ------------------------------------------------------------------
    def feed(self, client: str, hits: list[str], now: float | None = None) -> list[GateDecision]:
        """喂入本次解码命中, 返回每个命中的判定

        参数
        ----
        client : 连接标识 (peer), 用于隔离状态
        hits   : engine.feed()/flush() 返回的命中标签列表 (通常 0 或 1 个)
        now    : 单调时钟秒数; 传 None 时取 time.monotonic() (单测可注入)
        """
        if not hits:
            return []
        t = time.monotonic() if now is None else now
        st = self._state(client)
        out: list[GateDecision] = []

        for kw in hits:
            self.stats["hits_seen"] += 1

            # 门控关闭 -> 逐字兼容旧行为: 每次命中立即放行
            if not self.enabled:
                self.stats["wakes_passed"] += 1
                out.append(GateDecision(True, "passed", kw, 1, 0.0))
                continue

            # 1) 静默期: 已唤醒过, 冷却未结束 -> 丢弃
            if t < st.cooldown_until:
                st.clear_hits()
                self.stats["rejected_cooldown"] += 1
                out.append(GateDecision(False, "rejected_cooldown", kw, 0, 0.0))
                continue

            # 2) 过期清理: 距第 1 次命中超过 window 的旧命中作废
            while st.hits and (t - st.hits[0][0]) > self.window:
                st.hits.popleft()

            # 3) 可选: 只允许同一标签累积 (哈喽 与 HELLO 不混算)
            if self.s.gate_require_same_keyword and st.hits:
                kept = [h for h in st.hits if h[1] == kw]
                if len(kept) != len(st.hits):
                    st.hits.clear()
                    st.hits.extend(kept)

            # 4) 太近: 判定为同一次发音的重复计数 -> 丢弃, 不 arm
            if st.hits and (t - st.hits[-1][0]) < self.min_gap:
                self.stats["rejected_min_gap"] += 1
                out.append(GateDecision(False, "rejected_min_gap", kw,
                                        len(st.hits), t - st.hits[0][0]))
                continue

            # 5) 计入本次命中
            st.hits.append((t, kw))
            span = st.hits[-1][0] - st.hits[0][0]

            if len(st.hits) >= self.require_hits:
                n = len(st.hits)
                st.clear_hits()
                st.cooldown_until = t + self.cooldown
                self.stats["wakes_passed"] += 1
                out.append(GateDecision(True, "passed", kw, n, span, need_more=0))
            else:
                self.stats["armed"] += 1
                out.append(GateDecision(False, "armed", kw, len(st.hits), span,
                                        need_more=self.require_hits - len(st.hits)))

        return out

    # ------------------------------------------------------------------
    def describe(self, now: float | None = None) -> dict:
        """给 /status 用的可观测状态"""
        t = time.monotonic() if now is None else now
        armed = {}
        for client, st in self._states.items():
            live = [h for h in st.hits if (t - h[0]) <= self.window]
            if not live:
                continue
            armed[client] = {
                "hits": len(live),
                "need_more": max(0, self.require_hits - len(live)),
                "keyword": live[-1][1],
                "expires_in_seconds": round(self.window - (t - live[0][0]), 3),
            }
        return {
            "enabled": self.enabled,
            "require_hits": self.require_hits,
            "window_seconds": self.window,
            "min_gap_seconds": self.min_gap,
            "cooldown_seconds": self.cooldown,
            "require_same_keyword": bool(self.s.gate_require_same_keyword),
            "emit_armed_event": bool(self.s.gate_emit_armed_event),
            "armed_now": armed,
            "stats": dict(self.stats),
        }
