"""Stage 5.2 精算：只看 5 轮验收那条连接（#2）的打断时序 + 音频是否续播。"""
import bisect
import json

rows = []
for line in open("/tmp/stage51/frame_trace2.jsonl", encoding="utf-8"):
    try:
        d = json.loads(line)
    except Exception:
        continue
    if "frame" in d:
        rows.append(d)

BASE = rows[0]["ts"]
N = "#2"  # 5 轮验收连接（按时间窗口界定；PipecatUserTurn 是跨连接共享名，不能按名字过滤）
vad = [r["ts"] for r in rows if r["frame"] == "VADUserStartedSpeakingFrame" and N in r["src"]]
lo, hi = min(vad) - 30, max(vad) + 30
itr = [(r["ts"], r["src"]) for r in rows
       if r["frame"] == "InterruptionFrame" and lo <= r["ts"] <= hi]
out_audio = [r["ts"] for r in rows if r["frame"] == "TTSAudioRawFrame"]
bot_start = [r["ts"] for r in rows if r["frame"] == "BotStartedSpeakingFrame" and N in r["src"]]
bot_stop = [r["ts"] for r in rows if r["frame"] == "BotStoppedSpeakingFrame" and N in r["src"]]

print(f"5 轮连接: VAD 起点 {len(vad)} 个 | 打断 {len(itr)} 次 | 机器人开始播报 {len(bot_start)} 次")
print(f"\n{'#':>3} {'VAD→打断':>9} {'打断后下一音频帧':>16} {'打断前音频活跃?':>15}")
d2i, gaps = [], []
for i, (t, _s) in enumerate(itr, 1):
    j = bisect.bisect_right(vad, t) - 1
    d = (t - vad[j]) * 1000 if j >= 0 and t - vad[j] < 5 else None
    k = bisect.bisect_right(out_audio, t)
    nxt = out_audio[k] - t if k < len(out_audio) else None
    prev = max([a for a in out_audio if a <= t], default=None)
    active = "是 (%.0fms前)" % ((t - prev) * 1000) if prev and t - prev < 0.5 else "否"
    if d:
        d2i.append(d)
    if nxt is not None:
        gaps.append(nxt)
    print(f"{i:>3} {(f'{d:.0f}ms' if d else '-'):>9} {(f'+{nxt:.2f}s' if nxt is not None else '无(>60s)'):>16} {active:>15}")

if d2i:
    print(f"\nVAD→InterruptionFrame: n={len(d2i)} 最小={min(d2i):.0f}ms 最大={max(d2i):.0f}ms 均值={sum(d2i)/len(d2i):.0f}ms")
if gaps:
    print(f"打断→下一音频帧: 最小={min(gaps):.2f}s 最大={max(gaps):.2f}s 均值={sum(gaps)/len(gaps):.2f}s"
          f" (下一段音频属于新一轮播报)")
print(f"\n打断后 3s 内音频帧总数: {sum(1 for t, _ in itr for a in out_audio if t < a <= t + 3)}"
      f"  ← 0 表示被中断的回复没有继续播")
print(f"机器人开始播报 {len(bot_start)} 次 / 停止 {len(bot_stop)} 次（含被中断的那些）")
