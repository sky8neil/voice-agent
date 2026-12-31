#!/usr/bin/env python3
"""Live2D × TTS 四场景验收分析（v3：字段/锚点全部对齐真实数据）。

用法: python3 analyze_v3.py probe.json e2e.json [report.txt]
"""
import json
import sys
from collections import Counter

PB = sys.argv[1] if len(sys.argv) > 1 else "/tmp/live2d_test/probe_v3.json"
EJ = sys.argv[2] if len(sys.argv) > 2 else "/tmp/live2d_test/e2e_v3.json"
OUT = sys.argv[3] if len(sys.argv) > 3 else "/tmp/live2d_test/report_v3.txt"

P = json.load(open(PB))
E = json.load(open(EJ))
S = sorted(P["samples"], key=lambda s: s["epoch"])
WS = P["ws"]
CON = P["console"]
SH = sorted(P.get("shots", []), key=lambda s: s["epoch"])
PH = E["phases"]

L = []
def say(s=""):
    L.append(s)

def win(a, b):
    return [s for s in S if a <= s["epoch"] <= b]

def stat(rows):
    m = [s["mouth"] for s in rows]
    if not m:
        return dict(n=0, mx=None, mean=None, distinct=0, openf=0)
    return dict(
        n=len(m), mx=max(m), mean=sum(m) / len(m),
        distinct=len({round(x, 3) for x in m}), openf=sum(1 for x in m if x > 0.05),
    )

def fmt(name, st):
    if st["n"] == 0:
        return f"{name}: n=0（无采样）"
    return (f"{name}: n={st['n']} mouth_max={st['mx']:.3f} mean={st['mean']:.3f} "
            f"distinct={st['distinct']} open_frames={st['openf']}/{st['n']}")

A = []   # 断言
def chk(ok, text):
    A.append((bool(ok), text))

say(f"探针: {P['url']}")
say(f"就绪: {json.dumps(P['ready'], ensure_ascii=False)}")
say(f"页面内样本 {len(S)} 条 / WS 帧 {len(WS)} 条 / 截图 {len(SH)} 张")
say()

# ---------------- 日志 ----------------
live_logs = [c for c in CON if "LIVE2D" in c.get("text", "")]
say("页面 [LIVE2D] 日志（按时间）:")
for c in live_logs:
    say(f"   epoch={c['t']}  {c['text']}")
starts = [c for c in live_logs if "tts_start" in c["text"]]
stops = [c for c in live_logs if "tts_stop" in c["text"]]
n_int = sum(1 for c in stops if "interrupted" in c["text"])
n_cmp = sum(1 for c in stops if "completed" in c["text"])
say()

# ---------------- T1 正常回答 ----------------
t1 = PH.get("T1", {})
if t1.get("tts_start_epoch"):
    a = t1["tts_start_epoch"]
    b = t1["tts_stop_epoch"]
    say("=== Test 1 正常回答（长回答）===")
    say(f"后端: tts_start→tts_stop  {t1.get('speak_s')}s  verdict={t1.get('verdict')}")
    pre = stat(win(a - 1000, a - 50))
    spk = stat(win(a + 200, b - 100))
    post = stat(win(b + 300, b + 1500))
    say("  " + fmt("说话中", spk))
    say("  " + fmt("说话前 1s", pre))
    say("  " + fmt("结束后 0.3~1.5s", post))
    # 页面收到 start 的时刻
    ws_start = next((w for w in WS if w.get("type") == "tts.speaking" and w.get("phase") == "start"
                     and w["epoch"] >= a - 500), None)
    if ws_start:
        flip = next((s for s in S if s["epoch"] >= ws_start["epoch"] and s["speaking"]), None)
        say(f"  页面收到 tts.speaking(start) epoch={ws_start['epoch']}（后端 a={a}，差 {ws_start['epoch']-a:+d}ms）")
        if flip:
            say(f"  speaking 翻转为 True: epoch={flip['epoch']}（收包后 {flip['epoch']-ws_start['epoch']:+d}ms）")
    cat = [s["epoch"] for s in S if s["epoch"] >= a - 200 and s["epoch"] <= b + 1500
           and s["applyCount"] > 0]
    say(f"  探针覆盖: applyCount 递增区间样本数={len(cat)}")
    chk(spk["mx"] is not None and spk["mx"] > 0.2, f"T1 说话期间嘴张开 (max={spk['mx']:.3f})")
    chk(spk["distinct"] >= 5, f"T1 说话期间嘴型持续动态 (distinct={spk['distinct']})")
    chk(pre["n"] == 0 or pre["mx"] <= 0.05, f"T1 说话前闭嘴 (max={pre['mx']})")
    chk(post["n"] == 0 or post["mx"] <= 0.05, f"T1 结束后闭嘴 (max={post['mx']})")
    say()

# ---------------- T2 barge-in ----------------
t2 = PH.get("T2", {})
if t2.get("interrupted_epoch"):
    itr = t2["interrupted_epoch"]
    say("=== Test 2 barge-in 打断 ===")
    say(f"后端: tts_start→barge {t2.get('speak_s')}s / barge→interrupted "
        f"{t2.get('interrupt_latency_ms')}ms / interrupted→tts.speaking(stop) "
        f"{t2.get('tts_stop_epoch', 0)-itr}ms  verdict={t2.get('verdict')}")
    before = stat(win(itr - 500, itr - 20))
    w1 = stat(win(itr, itr + 150))
    w2 = stat(win(itr + 150, itr + 600))
    w3 = stat(win(itr + 600, itr + 2000))
    say("  " + fmt("打断前 0.5s（应在说话）", before))
    say("  " + fmt("打断后 +0~150ms", w1))
    say("  " + fmt("打断后 +150~600ms", w2))
    say("  " + fmt("打断后 +600~2000ms", w3))
    # 页面侧收包顺序
    near = [w for w in WS if itr - 3000 <= w["epoch"] <= itr + 3000]
    order = [f"{w['type']}{'/'+w['phase'] if w.get('phase') else ''}({w['epoch']-itr:+d}ms)" for w in near
             if w.get("type") in ("assistant.interrupted", "tts.speaking", "user.speech_start")]
    say(f"  页面侧关键收包: {' → '.join(order)}")
    ws_int = next((w for w in near if w.get("type") == "assistant.interrupted"), None)
    closed = next((s for s in S if s["epoch"] >= (ws_int["epoch"] if ws_int else itr)
                   and not s["speaking"] and s["mouth"] <= 0.05), None)
    if ws_int and closed:
        say(f"  ★ 打断收包(epoch={ws_int['epoch']}) → 首个闭嘴样本(+{closed['epoch']-ws_int['epoch']}ms)"
            f" mouth={closed['mouth']:.3f} l2d={closed['l2dState']}")
    chk(before["mx"] is not None and before["mx"] > 0.1, f"T2 打断前正在说话 (max={before['mx']})")
    chk(w1["n"] == 0 or w1["mx"] <= 0.05, f"T2 打断后 150ms 内停嘴 (max={w1['mx']})")
    chk(w2["mx"] is None or w2["mx"] <= 0.05, f"T2 打断后 150~600ms 无拖尾 (max={w2['mx']})")
    chk(w3["mx"] is None or w3["mx"] <= 0.05, f"T2 打断后 0.6~2s 无拖尾 (max={w3['mx']})")
    chk(ws_int is not None, "T2 页面收到真实 assistant.interrupted")
    chk(t2.get("tts_stop_epoch") and t2["tts_stop_epoch"] - itr <= 150,
        f"T2 tts.speaking(stop) 紧随打断 ({t2.get('tts_stop_epoch',0)-itr}ms)")
    say()

# ---------------- T3 连续两轮 ----------------
t3 = PH.get("T3", {})
if t3:
    say("=== Test 3 连续两轮 ===")
    for r in ("round1", "round2"):
        d = t3.get(r) or {}
        if not d.get("tts_start_epoch"):
            continue
        a, b = d["tts_start_epoch"], d["tts_stop_epoch"]
        spk = stat(win(a + 200, b - 100))
        post = stat(win(b + 300, b + 1500))
        say(f"  {r}: {d.get('speak_s')}s verdict={d.get('verdict')}")
        say("    " + fmt("说话中", spk))
        say("    " + fmt("结束后", post))
        chk(spk["mx"] is not None and spk["mx"] > 0.2, f"T3 {r} 说话期间张嘴 (max={spk['mx']})")
        chk(post["mx"] is None or post["mx"] <= 0.05, f"T3 {r} 结束后闭嘴 (max={post['mx']})")
    say()

# ---------------- T4 静音 ----------------
t4 = PH.get("T4", {})
if t4:
    a, b = t4["idle_start_epoch"], t4["idle_end_epoch"]
    say("=== Test 4 静音/待机 ===")
    say(f"窗口 {a}~{b}（{(b-a)/1000:.1f}s）, 后端 tts 事件={t4.get('tts_events')} verdict={t4.get('verdict')}")
    st = stat(win(a, b))
    say("  " + fmt("嘴型", st))
    l2ds = Counter(s["l2dState"] for s in win(a, b))
    say(f"  l2dState 取值: {dict(l2ds)}; speaking=True 帧数={sum(1 for s in win(a,b) if s['speaking'])}")
    chk(t4.get("tts_events") == 0, "T4 静音期无 TTS 事件")
    chk(st["mx"] is not None and st["mx"] <= 0.05, f"T4 静音期不张嘴 (max={st['mx']})")
    say()

# ---------------- 截图（视觉佐证）----------------
say("=== 画布像素佐证（截图 hash）===")
for tag, a, b in (("T1 说话中", t1.get("tts_start_epoch", 0) + 300, t1.get("tts_stop_epoch", 0) - 100),
                  ("T1 静默", t1.get("tts_start_epoch", 0) - 1200, t1.get("tts_start_epoch", 0) - 200),
                  ("T2 打断前", t2.get("interrupted_epoch", 0) - 700, t2.get("interrupted_epoch", 0) - 50),
                  ("T2 打断后", t2.get("interrupted_epoch", 0) + 200, t2.get("interrupted_epoch", 0) + 1500),
                  ("T4 静音", t4.get("idle_start_epoch", 0), t4.get("idle_end_epoch", 0))):
    sub = [s for s in SH if a <= s["epoch"] <= b]
    if sub:
        say(f"  {tag}: {len(sub)} 张，不同 hash={len({s['hash'] for s in sub})}")
    else:
        say(f"  {tag}: 0 张")

say()
say("=== 断言汇总 ===")
for ok, t in A:
    say(f"  [{'PASS' if ok else 'FAIL'}] {t}")
chk(len(starts) >= 4, f"日志含 tts_start×{len(starts)}")
chk(n_int >= 1, f"日志含 reason=interrupted×{n_int}")
chk(n_cmp >= 3, f"日志含 reason=completed×{n_cmp}")
say(f"  [{'PASS' if A[-3][0] else 'FAIL'}] {A[-3][1]}")
say(f"  [{'PASS' if A[-2][0] else 'FAIL'}] {A[-2][1]}")
say(f"  [{'PASS' if A[-1][0] else 'FAIL'}] {A[-1][1]}")
p = sum(1 for ok, _ in A if ok)
say()
say(f"结论: {p}/{len(A)} PASS")

open(OUT, "w").write("\n".join(L) + "\n")
print(f"{p}/{len(A)} PASS → {OUT}")
