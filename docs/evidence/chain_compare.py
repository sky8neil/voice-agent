"""直接对比 5.1 / 5.2 的语音链路时序（帧级，同一套 5 轮协议）。

  TranscriptionFrame(ASR final) → LLMFullResponseStartFrame  ：派发延迟
  LLMFullResponseStartFrame     → 首个 TTSAudioRawFrame       ：LLM+TTS 起播延迟
"""
import bisect
import json
import statistics as st


def load(path):
    rows = []
    for line in open(path, encoding="utf-8"):
        try:
            d = json.loads(line)
        except Exception:
            continue
        if "frame" in d:
            rows.append(d)
    return rows


def chain(path, label):
    rows = load(path)
    ts = lambda n: [r["ts"] for r in rows if r["frame"] == n]
    tr, llm_start, audio = ts("TranscriptionFrame"), ts("LLMFullResponseStartFrame"), ts("TTSAudioRawFrame")
    disp, tts = [], []
    for t in tr:
        j = bisect.bisect_left(llm_start, t)
        if j < len(llm_start) and llm_start[j] - t < 10:
            disp.append(llm_start[j] - t)
            k = bisect.bisect_left(audio, llm_start[j])
            if k < len(audio) and audio[k] - llm_start[j] < 60:
                tts.append(audio[k] - llm_start[j])
    print(f"\n{label}  (帧记录 {len(rows)})")
    for name, v in (("派发 ASR final→LLM start", disp), ("起播 LLM start→首音频", tts)):
        if v:
            print(f"  {name:24s} n={len(v):3d} min={min(v)*1000:6.0f}ms "
                  f"中位={st.median(v)*1000:6.0f}ms max={max(v)*1000:6.0f}ms")


chain("/tmp/stage51/frame_trace.jsonl", "Stage 5.1（无 UserTurnProcessor）")
chain("/tmp/stage51/frame_trace2.jsonl", "Stage 5.2（含 UserTurnProcessor）")
