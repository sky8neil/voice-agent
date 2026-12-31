"""Stage 5.2 帧级分析：InterruptionFrame ↔ VAD 起点 / TTS 停播 延迟。

证据来自 frame_trace2.jsonl（每条 = 一次 push：ts/frame/dir/src/dst）。
"""
import bisect
import collections
import json
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "/tmp/stage51/frame_trace2.jsonl"

rows = []
with open(path, encoding="utf-8") as fh:
    for line in fh:
        try:
            d = json.loads(line)
        except Exception:
            continue
        if "frame" in d:
            rows.append(d)

print(f"帧记录: {len(rows)} 条 | 时间跨度: {rows[-1]['ts'] - rows[0]['ts']:.1f}s" if rows else "无记录")
hist = collections.Counter(r["frame"] for r in rows)
print("\n=== 打断/说话 相关帧 ===")
for name in ("InterruptionFrame", "StartInterruptionFrame", "UserStartedSpeakingFrame",
             "UserStoppedSpeakingFrame", "VADUserStartedSpeakingFrame", "VADUserStoppedSpeakingFrame",
             "TTSStoppedFrame", "BotStoppedSpeakingFrame", "TTSAudioRawFrame", "SpeechControlParamsFrame"):
    if hist.get(name):
        srcs = collections.Counter(r["src"] for r in rows if r["frame"] == name)
        print(f"  {name:30s} {hist[name]:6d}  src={dict(srcs)}")
print(f"\n  帧类型总数: {len(hist)}")


def at(name):
    return [r for r in rows if r["frame"] == name]


vad_starts = [r["ts"] for r in at("VADUserStartedSpeakingFrame")]
interrupts = [r["ts"] for r in at("InterruptionFrame")]
tts_stops = [r["ts"] for r in at("TTSStoppedFrame")]
bot_stops = [r["ts"] for r in at("BotStoppedSpeakingFrame")]
audio = [r["ts"] for r in at("TTSAudioRawFrame")]

print(f"\n=== 打断延迟（VAD start → InterruptionFrame）共 {len(interrupts)} 次 ===")
print(f"{'#':>3} {'VAD起点':>10} {'打断时刻':>10} {'延迟':>8} {'TTSStopped':>11} {'停播延迟':>9} {'BotStopped':>11} {'停播延迟':>9}")
deltas, stop_deltas = [], []
for i, t in enumerate(interrupts, 1):
    j = bisect.bisect_right(vad_starts, t) - 1
    prev_vad = vad_starts[j] if j >= 0 and t - vad_starts[j] < 8.0 else None
    d = (t - prev_vad) if prev_vad else None
    k = bisect.bisect_right(tts_stops, t)
    nxt_tts = tts_stops[k] if k < len(tts_stops) and tts_stops[k] - t < 5.0 else None
    k2 = bisect.bisect_right(bot_stops, t)
    nxt_bot = bot_stops[k2] if k2 < len(bot_stops) and bot_stops[k2] - t < 5.0 else None
    if d:
        deltas.append(d)
    if nxt_tts:
        stop_deltas.append(nxt_tts - t)
    print(f"{i:>3} {(prev_vad - rows[0]['ts']):>10.3f} {(t - rows[0]['ts']):>10.3f} "
          f"{(f'{d:.3f}' if d else '-'):>8} {(nxt_tts - rows[0]['ts'] if nxt_tts else 0):>11.3f} "
          f"{(f'{nxt_tts - t:.3f}' if nxt_tts else '-'):>9} "
          f"{(nxt_bot - rows[0]['ts'] if nxt_bot else 0):>11.3f} "
          f"{(f'{nxt_bot - t:.3f}' if nxt_bot else '-'):>9}")

if deltas:
    print(f"\n打断延迟: n={len(deltas)} 最小={min(deltas)*1000:.0f}ms 最大={max(deltas)*1000:.0f}ms "
          f"均值={sum(deltas)/len(deltas)*1000:.0f}ms")
if stop_deltas:
    print(f"TTS 停播延迟(打断帧→TTSStoppedFrame): n={len(stop_deltas)} 最小={min(stop_deltas)*1000:.0f}ms "
          f"最大={max(stop_deltas)*1000:.0f}ms 均值={sum(stop_deltas)/len(stop_deltas)*1000:.0f}ms")

print("\n=== 打断后 TTS 音频是否继续（应立刻停） ===")
for i, t in enumerate(interrupts, 1):
    after = [a for a in audio if t < a <= t + 3.0]
    last_before = max([a for a in audio if a <= t], default=None)
    print(f"  打断#{i}: 打断前最后音频帧 {'%.3f' % (t - last_before) + 's 前' if last_before else '-'} | "
          f"打断后 3s 内音频帧数={len(after)} "
          f"{'(结束于 +%.2fs)' % (after[-1] - t) if after else '(无)'}")

unmatched = [t for t in vad_starts if not any(0 <= tt - t < 8.0 for tt in interrupts)]
print(f"\n=== 未产生打断的 VAD 起点: {len(unmatched)} 个"
      f"（同一 turn 内重复说话被官方 controller 去重 → 属预期）===")
