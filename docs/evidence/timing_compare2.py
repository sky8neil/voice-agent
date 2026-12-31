"""对比 5.1 / 5.2：ASR final(t0) → LLM req(t1) → first tok(t2) → done(t3)。

注意：turn 编号在每次 Core 重启后从 1 重新开始，同一编号会跨会话重复出现，
必须按 epoch 窗口挑选，不能取列表第一个。
"""
import re
from collections import defaultdict

LOG = "/mnt/1T/voice-agent.log"
WINDOWS = {
    "5.1 验收 (08:54:30-09:00)": (1789174470.0, 1789174800.0),
    "5.2 验收 (09:22:20-09:24)": (1789176140.0, 1789176245.0),
}
PATS = {
    "asr_ts": re.compile(r"\[turn (\d+)\]    ASR ts      = ([\d.]+)"),
    "t1": re.compile(r"\[turn (\d+)\] t1 LLM req    = ([\d.]+)"),
    "t2": re.compile(r"\[turn (\d+)\] t2 first tok  = ([\d.]+)"),
    "t3": re.compile(r"\[turn (\d+)\] t3 LLM done   = ([\d.]+)"),
}

turns: dict[int, dict] = defaultdict(lambda: defaultdict(list))
for line in open(LOG, encoding="utf-8", errors="ignore"):
    for key, pat in PATS.items():
        m = pat.search(line)
        if m:
            turns[int(m.group(1))][key].append(float(m.group(2)))
            break


def pick(vals, anchor, win=60.0):
    """挑出与 anchor 同一会话内的值（时间窗内最近的一个）。"""
    c = [v for v in vals if abs(v - anchor) < win]
    return min(c, key=lambda v: abs(v - anchor)) if c else None


for label, (lo, hi) in WINDOWS.items():
    disp, first, gen = [], [], []
    n_turn = 0
    for _n, d in sorted(turns.items()):
        for ts in d.get("asr_ts", []):
            if not (lo <= ts <= hi):
                continue
            n_turn += 1
            t1 = pick(d.get("t1", []), ts)
            t2 = pick(d.get("t2", []), ts)
            t3 = pick(d.get("t3", []), ts)
            if t1:
                disp.append(t1 - ts)
            if t2 and t1:
                first.append(t2 - t1)
            if t3 and t2:
                gen.append(t3 - t2)
    print(f"\n{label}  轮数={n_turn}")

    def stats(v, lab):
        if not v:
            print(f"  {lab:20s} -")
            return
        print(f"  {lab:20s} n={len(v)} min={min(v):.2f}s max={max(v):.2f}s 均值={sum(v)/len(v):.2f}s")

    stats(disp, "派发延迟 t0→t1")
    stats(first, "LLM 首 token t1→t2")
    stats(gen, "LLM 生成 t2→t3")
