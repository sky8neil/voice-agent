"""帧普查仪器（Stage 5.1 诊断用）——**默认不启用，不影响生产**。

用途：回答「线上 pipeline 到底真实流过了哪些帧」，特别是：
    · user.speech_start 的真实来源帧是哪一个？
    · barge-in（用户打断播报）时 Pipecat 到底有没有发出 interruption 帧？

启用方式（仅在需要诊断时）：
    VOICE_FRAME_TRACE=/tmp/frame_trace.jsonl   # 由 core.controller.bootstrap 读取
不设置该环境变量时，本模块**不会被实例化、不会被挂载**。

设计约束：
    · 只读：只记录，绝不 push/queue 任何帧，不改变时序。
    · 去重与 observer.py 一致（帧实例 id + 广播兄弟帧 broadcast_sibling_id），
      否则 broadcast_frame() 的上下行两个实例会被算成两帧。
    · 写入失败只计数，绝不抛异常（不得影响 pipeline）。
"""
from __future__ import annotations

import json
import os
import time
from collections import Counter
from typing import Any, Optional

from loguru import logger

try:
    from pipecat.observers.base_observer import BaseObserver, FramePushed

    _OK = True
except Exception:  # noqa: BLE001
    BaseObserver = object  # type: ignore[assignment,misc]
    FramePushed = Any  # type: ignore[assignment,misc]
    _OK = False


DEDUP_SIZE = 4096


class FrameTraceObserver(BaseObserver):  # type: ignore[misc]
    """把每一帧（去重后）追写进 JSONL，并在 stats() 里给出帧类型直方图。"""

    def __init__(self, path: str, *, dedup_size: int = DEDUP_SIZE) -> None:
        super().__init__()
        self.path = path
        self.counts: Counter[str] = Counter()
        self.directions: Counter[str] = Counter()
        self.seen_ids: set[int] = set()
        self._order: list[int] = []
        self._maxlen = dedup_size
        self.collapsed_broadcast = 0
        self.deduped = 0
        self.write_errors = 0
        self.total_frames = 0
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"_trace_start": time.time()}) + "\n")
        except Exception:  # noqa: BLE001
            self.write_errors += 1

    async def on_push_frame(self, data: "FramePushed"):  # noqa: ANN201
        try:
            frame = getattr(data, "frame", None)
            if frame is None:
                return
            key = getattr(frame, "id", None)
            if key is None:
                key = id(frame)
            if key in self.seen_ids:
                self.deduped += 1
                return
            sibling = getattr(frame, "broadcast_sibling_id", None)
            if sibling is not None and sibling in self.seen_ids:
                self.collapsed_broadcast += 1
                return
            if len(self._order) == self._maxlen:
                old = self._order.pop(0)
                self.seen_ids.discard(old)
            self._order.append(key)
            self.seen_ids.add(key)

            name = type(frame).__name__
            direction = getattr(data, "direction", None)
            dname = getattr(direction, "name", str(direction))
            self.counts[name] += 1
            self.directions[dname] += 1
            self.total_frames += 1
            src = getattr(getattr(data, "source", None), "name", None)
            dst = getattr(getattr(data, "destination", None), "name", None)
            rec = {
                "ts": round(time.time(), 3),
                "frame": name,
                "dir": dname,
                "src": src,
                "dst": dst,
            }
            for extra in ("text", "phase", "start_secs", "stop_secs"):
                if hasattr(frame, extra):
                    try:
                        rec[extra] = getattr(frame, extra)
                    except Exception:  # noqa: BLE001
                        pass
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001 — 诊断绝不能影响 pipeline
            self.write_errors += 1
            try:
                logger.debug("FRAME_TRACE: record error (ignored)")
            except Exception:  # noqa: BLE001
                pass

    def stats(self) -> dict[str, Any]:
        return {
            "total_frames": self.total_frames,
            "deduped": self.deduped,
            "collapsed_broadcast": self.collapsed_broadcast,
            "write_errors": self.write_errors,
            "frame_types": dict(self.counts.most_common()),
            "directions": dict(self.directions),
        }


def trace_path_from_env() -> Optional[str]:
    """环境变量未设置/为空/为 0 时返回 None（= 不挂载）。"""
    raw = (os.environ.get("VOICE_FRAME_TRACE") or "").strip()
    if not raw or raw.lower() in ("0", "false", "no", "off"):
        return None
    return raw
