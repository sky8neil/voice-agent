"""Pipecat 帧观察器 → Core EventBus（Stage 2 核心桥接）。

**非侵入式**：使用 Pipecat 1.8.1 官方 observer API（`PipelineWorker(observers=[...])`），
不新增/修改任何处理器，不改变 pipeline 结构与帧时序。
observer 内部异常**全部吞掉**：EventBus 故障不得影响 ASR/TTS/Pipeline/session。

⚠️ 打断语义（用户 2026-09-11 明确）:
    本模块**只观察并广播**：
        Pipecat 已发生 InterruptionFrame
          -> observer 捕获
          -> emit assistant.interrupted
          -> Gateway -> UI
    **不重新实现打断、不修改 VAD/Frame 时序。**
    core/interrupt/ 的真正控制抽象留待后续独立 Stage 专项回归。

帧 → 事件映射（Stage 5.1 修正：以**线上真实帧**为准）:
    线上 Pipeline 的 VAD 由一个 `VADProcessor` 驱动，它通过
    `broadcast_frame()` 发出的是 **VADUserStartedSpeakingFrame /
    VADUserStoppedSpeakingFrame**（`pipecat/processors/audio/vad_processor.py`
    的 on_speech_started / on_speech_stopped 回调）。

    旧版 `UserStartedSpeakingFrame` / `UserStoppedSpeakingFrame` 在本 pipeline 中
    **无人发出**（全包 grep 仅 `turns/user_turn_processor.py`、`llm_response_universal.py`
    引用，二者都不在本 pipeline 里），但为兼容其它 Pipecat 版本仍保留映射。

    VADUserStartedSpeakingFrame  -> user.speech_start     ← 线上真实来源
    VADUserStoppedSpeakingFrame  -> user.speech_end       ← 线上真实来源
    UserStartedSpeakingFrame     -> user.speech_start     ← 兼容旧帧（与上面互斥去重）
    UserStoppedSpeakingFrame     -> user.speech_end       ← 兼容旧帧（与上面互斥去重）
    InterimTranscriptionFrame    -> user.transcript.partial
    TranscriptionFrame           -> user.transcript.final
    LLMFullResponseStartFrame    -> assistant.thinking
    TextFrame (LLM 输出)          -> assistant.text.delta
    LLMFullResponseEndFrame      -> assistant.text.done
    BotStartedSpeakingFrame      -> tts.speaking {phase:start}
    BotStoppedSpeakingFrame      -> tts.speaking {phase:stop}
    InterruptionFrame            -> assistant.interrupted

三个去重层（Stage 5.1 要求「一次真实事件只 emit 一次」）:
    1. 帧实例去重：`on_push_frame` 每经过一个处理器都会触发（同一实例被多次 push）。
       按 Frame.id 去重。注意**不能**用内置 id(frame) —— 帧对象回收后地址会被复用，
       会把不同帧误判为重复（Stage 2 自检抓出过该 bug）。
    2. 广播兄弟帧去重：`FrameProcessor.broadcast_frame()` 会创建**上下行两个实例**并互相
       写入 `broadcast_sibling_id`。VAD 帧正是这样发出的 —— 不去重会一次说话发两个事件。
    3. 语义兼容去重：VAD 帧与旧 User* 帧若描述同一次说话（不同族、窗口内），只取先到者。

去重只做「同一真实事件的合并」，**不吞并真实的连续事件**：同族重复（例如两次独立唤醒、
两次真实打断）依旧各发一次。
"""
from __future__ import annotations

import time
from collections import deque
from typing import Any, Optional

from loguru import logger

from core.events.bus import safe_emit
from core.events.protocol import EventType

# 语义兼容去重窗口：同一次说话，VAD 帧与旧 User* 帧若在这个窗口内先后到达，只发先到的那个。
SPEECH_COMPAT_WINDOW_MS = 750
# 打断去重窗口：一次真实 barge-in 若被多个处理器广播（不同帧实例），窗口内只发一次。
INTERRUPT_COALESCE_MS = 250


try:  # 允许在无 pipecat 环境下 import（便于单测）
    from pipecat.frames.frames import (
        BotStartedSpeakingFrame,
        BotStoppedSpeakingFrame,
        InterruptionFrame,
        InterimTranscriptionFrame,
        LLMFullResponseEndFrame,
        LLMFullResponseStartFrame,
        TextFrame,
        TranscriptionFrame,
        UserStartedSpeakingFrame,
        UserStoppedSpeakingFrame,
    )
    from pipecat.observers.base_observer import BaseObserver, FramePushed

    _PIPECAT_OK = True
except Exception:  # noqa: BLE001
    BaseObserver = object  # type: ignore[assignment,misc]
    FramePushed = Any  # type: ignore[assignment,misc]
    _PIPECAT_OK = False


def _load_frames() -> dict[str, Any]:
    """只用于载入**可选**帧（线上真实来源，但老版本 pipecat 里可能不存在）。"""
    out: dict[str, Any] = {}
    try:
        from pipecat.frames import frames as _f

        for name in (
            "VADUserStartedSpeakingFrame",
            "VADUserStoppedSpeakingFrame",
        ):
            out[name] = getattr(_f, name, None)
    except Exception:  # noqa: BLE001
        pass
    return out


_FRAMES = _load_frames()


def _tuple_of(*names: str) -> tuple:
    """把存在的帧类组成 isinstance 用的元组（缺类自动跳过）。"""
    return tuple(c for c in (_FRAMES.get(n) for n in names) if isinstance(c, type))


VAD_START = _tuple_of("VADUserStartedSpeakingFrame")
VAD_STOP = _tuple_of("VADUserStoppedSpeakingFrame")


DEDUP_SIZE = 1024


def _session_id() -> Optional[str]:
    try:
        from core.session.registry import get_registry

        return get_registry().active_session_id
    except Exception:  # noqa: BLE001
        return None


class VoiceEventObserver(BaseObserver):  # type: ignore[misc]
    """把 pipeline 帧翻译成 v1 事件。"""

    def __init__(self, *, dedup_size: int = DEDUP_SIZE) -> None:
        super().__init__()
        self._seen: deque[int] = deque(maxlen=dedup_size)
        self._seen_set: set[int] = set()
        # kind -> (最后一次 emit 的时刻, 帧族)，用于「语义兼容去重」
        self._last_emit: dict[str, tuple[float, str]] = {}
        self.emitted = 0
        self.deduped = 0
        self.collapsed_broadcast = 0  # 广播兄弟帧被合并的次数
        self.collapsed_compat = 0  # VAD/旧帧语义重复被合并的次数
        self.collapsed_window = 0  # 同族窗口内重复被合并的次数（打断）
        self.errors = 0
        self.interruptions = 0
        self.speech_starts = 0
        self.speech_ends = 0
        self.llm_response_text_len = 0
        self.suppressed_legacy = 0  # 旧 User* 帧被当作回声丢弃的次数
        self._vad_seen = False  # 是否见过 VAD 帧（决定旧帧是否只是回声）

    # ---------------------------------------------------------------- 去重
    def reset_dedup(self) -> None:
        """清空全部去重状态（测试用；也会重置「是否见过 VAD 帧」）。"""
        self._seen.clear()
        self._seen_set.clear()
        self._last_emit.clear()
        self._vad_seen = False

    def _is_dup(self, frame: Any) -> bool:
        """第 1+2 层去重：帧实例 & 广播兄弟帧。

        ⚠️ 不能用内置 id(frame)：帧对象在 push 返回后可能被回收，
           CPython 会复用内存地址 → 会把**不同的**帧误判为重复而丢事件
           （本 bug 由 tools/stage2_selftest.py 第 6 节实测抓出）。
           Pipecat Frame 自带 `id: int = obj_id()`，全局唯一且不随回收变化。
        """
        key = getattr(frame, "id", None)
        if key is None:
            key = f"obj:{id(frame)}"
        if key in self._seen_set:
            self.deduped += 1
            return True
        # 广播兄弟帧：broadcast_frame() 生成上下行两个实例，同属一次真实事件
        sibling = getattr(frame, "broadcast_sibling_id", None)
        if sibling is not None and sibling in self._seen_set:
            self.collapsed_broadcast += 1
            return True
        if len(self._seen) == self._seen.maxlen:
            old = self._seen.popleft()
            self._seen_set.discard(old)
        self._seen.append(key)
        self._seen_set.add(key)
        return False

    def _suppressed_by_compat(self, kind: str, family: str, window_ms: int) -> bool:
        """第 3 层去重：同一语义事件若由**不同帧族**在窗口内重复触发，只发先到的。

        同族重复不在此列（那是真实事件，例如两次独立唤醒）。
        """
        now = time.monotonic()
        prev = self._last_emit.get(kind)
        if prev is not None:
            prev_ts, prev_family = prev
            if prev_family != family and (now - prev_ts) * 1000.0 < window_ms:
                self.collapsed_compat += 1
                return True
        self._last_emit[kind] = (now, family)
        return False

    def _coalesce_window(self, kind: str, window_ms: int) -> bool:
        """第 3 层去重（严格版）：**同族**在窗口内重复也合并。

        只用于打断：一次真实 barge-in 可能被多个处理器各自 broadcast（不同帧实例、
        同属一次打断），此时必须只发一次。250ms 远小于人类两次真实插话的最小间隔。
        """
        now = time.monotonic()
        prev = self._last_emit.get(kind)
        if prev is not None and (now - prev[0]) * 1000.0 < window_ms:
            self.collapsed_window += 1
            return True
        self._last_emit[kind] = (now, "any")
        return False

    def _emit(self, type_: str, data: dict[str, Any]) -> None:
        try:
            safe_emit(type_, data=data, session_id=_session_id())
            self.emitted += 1
        except Exception:  # noqa: BLE001
            self.errors += 1

    # ---------------------------------------------------------------- 入口
    async def on_push_frame(self, data: "FramePushed"):  # noqa: ANN201
        try:
            frame = getattr(data, "frame", None)
            if frame is None or self._is_dup(frame):
                return
            self._translate(frame)
        except Exception as e:  # noqa: BLE001 — observer 异常绝不外泄
            self.errors += 1
            try:
                logger.debug(f"EVENT_OBSERVER: translate error (ignored): {type(e).__name__}: {e}")
            except Exception:  # noqa: BLE001
                pass

    def _translate(self, frame: Any) -> None:  # noqa: C901
        fname = type(frame).__name__

        # --- 打断（Pipecat 原生帧；本模块不制造）------------------------------
        if isinstance(frame, InterruptionFrame):
            if self._coalesce_window(EventType.ASSISTANT_INTERRUPTED, INTERRUPT_COALESCE_MS):
                return
            self.interruptions += 1
            self._emit(EventType.ASSISTANT_INTERRUPTED, {
                "source": "pipecat", "mechanism": "builtin-vad", "frame": fname,
                "note": "observed only; timing not modified",
            })
            return

        # --- 说话开始/结束：VAD 帧（线上真实） + 旧 User* 帧（兼容）-----------
        # 单源规则：本 pipeline 的真实来源是 VAD 帧。一旦见过 VAD 帧，
        # 旧 User* 帧一律视为「回声」丢弃（Pipecat 的 UserTurnProcessor 会广播
        # UserStarted/StoppedSpeakingFrame 作为 turn 事件，那是回声不是新事件）。
        if VAD_START and isinstance(frame, VAD_START):
            self._vad_seen = True
            if self._suppressed_by_compat(EventType.USER_SPEECH_START, "vad", SPEECH_COMPAT_WINDOW_MS):
                return
            self.speech_starts += 1
            self._emit(EventType.USER_SPEECH_START, {
                "source": "vad", "frame": fname,
                "start_secs": getattr(frame, "start_secs", None),
            })
            return
        if VAD_STOP and isinstance(frame, VAD_STOP):
            self._vad_seen = True
            if self._suppressed_by_compat(EventType.USER_SPEECH_END, "vad", SPEECH_COMPAT_WINDOW_MS):
                return
            self.speech_ends += 1
            self._emit(EventType.USER_SPEECH_END, {
                "source": "vad", "frame": fname,
                "stop_secs": getattr(frame, "stop_secs", None),
            })
            return
        if isinstance(frame, UserStartedSpeakingFrame):
            if self._vad_seen:  # VAD 已提供真源 → 旧帧是回声
                self.suppressed_legacy += 1
                return
            if self._suppressed_by_compat(EventType.USER_SPEECH_START, "legacy", SPEECH_COMPAT_WINDOW_MS):
                return
            self.speech_starts += 1
            self._emit(EventType.USER_SPEECH_START, {"source": "pipecat-legacy", "frame": fname})
            return
        if isinstance(frame, UserStoppedSpeakingFrame):
            if self._vad_seen:  # 同上：turn 结束回声不得产生额外 speech_end
                self.suppressed_legacy += 1
                return
            if self._suppressed_by_compat(EventType.USER_SPEECH_END, "legacy", SPEECH_COMPAT_WINDOW_MS):
                return
            self.speech_ends += 1
            self._emit(EventType.USER_SPEECH_END, {"source": "pipecat-legacy", "frame": fname})
            return

        # 顺序敏感：TranscriptionFrame 继承自 TextFrame，必须先判子类
        if isinstance(frame, InterimTranscriptionFrame):
            self._emit(EventType.USER_TRANSCRIPT_PARTIAL, {"text": getattr(frame, "text", "")})
            return
        if isinstance(frame, TranscriptionFrame):
            self._emit(EventType.USER_TRANSCRIPT_FINAL, {"text": getattr(frame, "text", "")})
            return
        if isinstance(frame, LLMFullResponseStartFrame):
            self.llm_response_text_len = 0
            self._emit(EventType.ASSISTANT_THINKING, {})
            return
        if isinstance(frame, LLMFullResponseEndFrame):
            self._emit(EventType.ASSISTANT_TEXT_DONE, {"chars": self.llm_response_text_len})
            return
        if isinstance(frame, BotStartedSpeakingFrame):
            self._emit(EventType.TTS_SPEAKING, {"phase": "start"})
            return
        if isinstance(frame, BotStoppedSpeakingFrame):
            self._emit(EventType.TTS_SPEAKING, {"phase": "stop"})
            return
        if isinstance(frame, TextFrame):
            txt = getattr(frame, "text", "") or ""
            # 只统计 LLM 产生的文本增量（排除转写帧，上面已 return）
            self.llm_response_text_len += len(txt)
            self._emit(EventType.ASSISTANT_TEXT_DELTA, {"text": txt})
            return

    def stats(self) -> dict[str, int]:
        return {
            "emitted": self.emitted,
            "deduped": self.deduped,
            "collapsed_broadcast": self.collapsed_broadcast,
            "collapsed_compat": self.collapsed_compat,
            "collapsed_window": self.collapsed_window,
            "suppressed_legacy": self.suppressed_legacy,
            "vad_source_seen": int(self._vad_seen),
            "errors": self.errors,
            "interruptions": self.interruptions,
            "speech_starts": self.speech_starts,
            "speech_ends": self.speech_ends,
        }


_OBSERVER: Optional[VoiceEventObserver] = None


def get_observer() -> VoiceEventObserver:
    global _OBSERVER
    if _OBSERVER is None:
        _OBSERVER = VoiceEventObserver()
    return _OBSERVER


def pipecat_available() -> bool:
    return _PIPECAT_OK
