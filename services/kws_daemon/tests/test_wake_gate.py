#!/usr/bin/env python3
"""WakeGate 离线单测 — 纯时间戳注入, 不需要模型/音频/网络

跑法:
    cd /opt/voice-kws && venv/bin/python tests/test_wake_gate.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.wake_gate import WakeGate


class FakeSettings:
    """最小 settings 替身, 只提供 gate 相关属性"""
    def __init__(self, enabled=True, require_hits=2, window=1.5, min_gap=0.20,
                 cooldown=2.0, same_kw=True, emit_armed=True):
        self.gate_enabled = enabled
        self.gate_require_hits = require_hits
        self.gate_window_seconds = window
        self.gate_min_gap_seconds = min_gap
        self.gate_cooldown_seconds = cooldown
        self.gate_require_same_keyword = same_kw
        self.gate_emit_armed_event = emit_armed


CASES: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CASES.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  — {detail}" if detail else ""))


def wakes(decisions):
    return [d for d in decisions if d.passed]


# ---------------------------------------------------------------- 1
print("\n1) enabled=False -> 逐字兼容旧行为(单次立即唤醒)")
g = WakeGate(FakeSettings(enabled=False))
d = g.feed("c1", ["哈喽"], now=100.0)
check("单次命中直接 WAKE", len(wakes(d)) == 1 and d[0].reason == "passed")

# ---------------------------------------------------------------- 2
print("\n2) 单次命中不唤醒")
g = WakeGate(FakeSettings())
d = g.feed("c1", ["哈喽"], now=100.0)
check("只 arm 不 WAKE", len(wakes(d)) == 0 and d[0].reason == "armed", f"reason={d[0].reason}")
check("hits_in_window=1", d[0].hits_in_window == 1)
check("need_more=1", d[0].need_more == 1)

# ---------------------------------------------------------------- 3
print("\n3) 1.0s 内两次命中 -> 唤醒一次 (window=1.5)")
g = WakeGate(FakeSettings())
g.feed("c1", ["哈喽"], now=100.0)
d = g.feed("c1", ["哈喽"], now=101.0)
check("第二次命中 WAKE", len(wakes(d)) == 1, f"reason={d[0].reason}")
check("span 记录正确", abs(d[0].span_seconds - 1.0) < 1e-6, f"span={d[0].span_seconds}")
check("计入命中数=2", d[0].hits_in_window == 2)

# ---------------------------------------------------------------- 4 边界
print("\n4) 边界: 间隔恰好 1.5s(=window) 通过 / 1.51s 不通过")
g = WakeGate(FakeSettings())
g.feed("c1", ["哈喽"], now=200.0)
check("恰好 1.50s -> WAKE", len(wakes(g.feed("c1", ["哈喽"], now=201.50))) == 1)
g = WakeGate(FakeSettings())
g.feed("c1", ["哈喽"], now=200.0)
check("1.51s -> 不 WAKE", len(wakes(g.feed("c1", ["哈喽"], now=201.51))) == 0)

# ---------------------------------------------------------------- 5
print("\n5) 超过 window 的旧命中过期, 不累计")
g = WakeGate(FakeSettings())
g.feed("c1", ["哈喽"], now=300.0)
d = g.feed("c1", ["哈喽"], now=302.0)     # 2.0s > 1.5s -> 旧的过期, 这次重新 arm
check("不 WAKE", len(wakes(d)) == 0, f"reason={d[0].reason}")
check("重新 arm 而不是累计", d[0].hits_in_window == 1, f"hits={d[0].hits_in_window}")

# ---------------------------------------------------------------- 6
print("\n6) 太近 (<min_gap 0.2s) 判为重复计数, 丢弃且不 arm")
g = WakeGate(FakeSettings())
g.feed("c1", ["哈喽"], now=400.0)
d = g.feed("c1", ["哈喽"], now=400.10)
check("rejected_min_gap", d[0].reason == "rejected_min_gap" and not d[0].passed)
check("未 WAKE", len(wakes(d)) == 0)
d2 = g.feed("c1", ["哈喽"], now=400.9)     # 距首次 0.9s, 正常计第二次
check("随后正常第二次 -> WAKE", len(wakes(d2)) == 1)

# ---------------------------------------------------------------- 7
print("\n7) 连说三遍 -> 只唤醒一次 (cooldown=2.0s)")
g = WakeGate(FakeSettings())
w = 0
for i, t in enumerate([500.0, 500.6, 501.2, 501.8]):
    w += len(wakes(g.feed("c1", ["哈喽"], now=t)))
check("4 次命中只有 1 次 WAKE", w == 1, f"wake={w}")
check("其余被 cooldown 丢弃", g.stats["rejected_cooldown"] >= 2, f"stats={g.stats}")

# ---------------------------------------------------------------- 8
print("\n8) cooldown 结束后可再次唤醒")
g = WakeGate(FakeSettings())
g.feed("c1", ["哈喽"], now=600.0)
w1 = len(wakes(g.feed("c1", ["哈喽"], now=600.5)))
w2 = 0
for t in [603.0, 603.5]:
    w2 += len(wakes(g.feed("c1", ["哈喽"], now=t)))
check("第一组 1 次", w1 == 1 and w2 == 1, f"w1={w1} w2={w2}")

# ---------------------------------------------------------------- 9
print("\n9) require_same_keyword=True: 不同标签不混算")
g = WakeGate(FakeSettings(same_kw=True))
g.feed("c1", ["哈喽"], now=700.0)
d = g.feed("c1", ["HELLO"], now=700.5)
check("不 WAKE", len(wakes(d)) == 0, f"reason={d[0].reason}")
check("退化为重新 arm", d[0].hits_in_window == 1)

print("\n10) require_same_keyword=False: 不同标签可混算")
g = WakeGate(FakeSettings(same_kw=False))
g.feed("c1", ["哈喽"], now=800.0)
check("混算 -> WAKE", len(wakes(g.feed("c1", ["HELLO"], now=800.5))) == 1)

# ---------------------------------------------------------------- 11
print("\n11) 多客户端状态隔离")
g = WakeGate(FakeSettings())
g.feed("A", ["哈喽"], now=900.0)
g.feed("B", ["哈喽"], now=900.1)
check("A+B 各自只 arm, 不 WAKE",
      len(wakes(g.feed("A", ["哈喽"], now=901.0))) == 1 and
      len(wakes(g.feed("B", ["哈喽"], now=901.1))) == 1)

# ---------------------------------------------------------------- 12
print("\n12) require_hits=3 三连击")
g = WakeGate(FakeSettings(require_hits=3))
w = 0
for t in [1000.0, 1000.5, 1001.0]:
    w += len(wakes(g.feed("c1", ["哈喽"], now=t)))
check("第 3 次才 WAKE", w == 1, f"wake={w}")

# ---------------------------------------------------------------- 13
print("\n13) drop() 清理连接状态")
g = WakeGate(FakeSettings())
g.feed("c1", ["哈喽"], now=1100.0)
g.drop("c1")
d = g.feed("c1", ["哈喽"], now=1100.5)
check("断开后状态归零重新 arm", d[0].hits_in_window == 1 and len(wakes(d)) == 0)

# ---------------------------------------------------------------- 汇总
total = len(CASES)
failed = [c for c in CASES if not c[1]]
print("\n" + "=" * 62)
print(f"RESULT: {'PASS' if not failed else 'FAIL'}  ({total - len(failed)}/{total} 项通过)")
for n, _, det in failed:
    print(f"   FAIL: {n} {det}")
print("=" * 62)
sys.exit(1 if failed else 0)
