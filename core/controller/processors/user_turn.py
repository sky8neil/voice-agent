"""Stage 5.2：Pipecat 原生插话链路（turn-taking → interruption）。

**只做一件事**：让 Pipecat 自己 `broadcast_interruption()`，而不是由 observer 伪造。

    VADUserStartedSpeakingFrame          (VADProcessor，已有)
        → VADUserTurnStartStrategy       (官方 start 策略)
        → UserTurnProcessor              (官方处理器)
        → broadcast_interruption()       (官方打断)
        → InterruptionFrame              (官方帧)
        → 现有 Pipeline：输出传输清空播放缓冲 + TTS 丢弃当前音频上下文
        → core/events/observer.py        (只见证，不制造)
        → assistant.interrupted → Gateway → Web UI / Live2D

## 放置位置

`stt` 之后、`state_gate` 之前。原因：
  · 必须收到 `VADUserStartedSpeakingFrame`：由上游 VADProcessor 发起，
    STTService 基类会把它继续下发（services/stt_service.py 显式 push），
    因此放在 STT 之后依然能看到。
  · 必须收到 `TranscriptionFrame`：stop 策略靠既有转写信号判定「用户说完了」。

## 最小化原则（本模块的全部新增）

  · start 策略：只用 `VADUserTurnStartStrategy`（任务指定）。
  · stop 策略：`ExternalUserTurnStopStrategy` —— 官方「外部信号」实现，
    只读既有 VAD/转写帧，**不引入新检测模型、不改 VAD 参数**。
    它只影响 UserTurnProcessor 内部的 turn 开关（决定下一次插话能否再次打断），
    **不改变业务侧 end-of-speech 语义**：何时调用 LLM 仍由 state_gate / user_bridge 决定。
  · 任何 import/构造失败 → 返回 None，pipeline 照常建立（自动退回 Stage 5.1 行为）。

## 明确不做

  · 不调用 TTS stop（打断由官方帧链路完成）
  · 不在 observer 里制造 InterruptionFrame
  · 不碰 VAD 阈值、ASR、KWS、Facade、Supervisor、Gateway/Event Protocol
  · 不用已废弃的 `PipelineParams.allow_interruptions`
"""

from __future__ import annotations

from typing import Any, Optional

from loguru import logger


def build_user_turn_processor() -> Optional[Any]:
    """装配官方 turn-taking 处理器；失败返回 None（降级，不影响语音链路）。"""
    try:
        from pipecat.turns.user_start import VADUserTurnStartStrategy
        from pipecat.turns.user_stop import ExternalUserTurnStopStrategy
        from pipecat.turns.user_turn_processor import UserTurnProcessor
        from pipecat.turns.user_turn_strategies import UserTurnStrategies

        strategies = UserTurnStrategies(
            start=[VADUserTurnStartStrategy()],
            stop=[ExternalUserTurnStopStrategy()],
        )
        proc = UserTurnProcessor(
            user_turn_strategies=strategies,
            name="PipecatUserTurn",
        )
        logger.info(
            "STAGE5.2: UserTurnProcessor 已装配 "
            "(start=VADUserTurnStartStrategy / stop=ExternalUserTurnStopStrategy)"
        )
        return proc
    except Exception as e:  # noqa: BLE001 — 装配失败必须降级，不能影响 pipeline 建立
        logger.warning(f"STAGE5.2: UserTurnProcessor 装配失败(降级跳过): {type(e).__name__}: {e}")
        return None
