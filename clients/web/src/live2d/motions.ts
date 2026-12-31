/**
 * 状态 → 动作映射（纯数据，不含任何 SDK 调用）。
 *
 * 这是用户映射表的**唯一落点**；换模型/换 SDK 都不用改这里，
 * 只要 adapter.ts 能把下面的语义组名解析到具体模型的动作。
 */
import type { Live2dState } from '../ui/store';

export interface MotionSpec {
  /** 语义动作组名（见 SEMANTIC_GROUPS） */
  group: SemanticMotion;
  /** 是否循环 */
  loop: boolean;
  /** 是否要驱动嘴型 */
  mouth: boolean;
  /** 待机呼吸/摆幅强度（0..1） */
  idleIntensity: number;
  /** 建议表情（语义名；模型没有对应表情则忽略） */
  expression?: SemanticExpression;
  /** 一次性动作播完是否回到 ambient */
  transient?: boolean;
}

export type SemanticMotion =
  | 'Idle'        // 待机
  | 'DeepIdle'    // 深待机
  | 'LightIdle'   // 轻待机
  | 'Wake'        // 唤醒
  | 'Listen'      // 倾听
  | 'Think'       // 思考
  | 'Talk'        // 说话
  | 'Surprise';   // 被插话

/** 语义表情（同样与具体模型解耦） */
export type SemanticExpression = 'neutral' | 'happy' | 'listen' | 'think' | 'talk' | 'surprise';

/**
 * 用户给定的映射表（逐条对应）:
 *   state.idle            → 待机动作
 *   state.warm_idle       → 轻待机
 *   state.idle            → 深待机
 *   wake.detected         → 唤醒动作
 *   user.speech_start     → 倾听动作
 *   assistant.thinking    → 思考动作
 *   tts.speaking          → 说话动作 + 嘴型
 *   assistant.interrupted → 立即停止嘴型，回 listening/idle
 */
export const MOTION_MAP: Record<Live2dState, MotionSpec> = {
  idle:        { group: 'Idle',     loop: true,  mouth: false, idleIntensity: 0.45, expression: 'neutral' },
  deep_idle:   { group: 'DeepIdle', loop: true,  mouth: false, idleIntensity: 0.18, expression: 'neutral' },
  warm_idle:   { group: 'LightIdle', loop: true, mouth: false, idleIntensity: 0.32, expression: 'neutral' },
  wake:        { group: 'Wake',     loop: false, mouth: false, idleIntensity: 0.5,  expression: 'happy',   transient: true },
  listening:   { group: 'Listen',   loop: true,  mouth: false, idleIntensity: 0.3,  expression: 'listen' },
  thinking:    { group: 'Think',    loop: true,  mouth: false, idleIntensity: 0.25, expression: 'think' },
  speaking:    { group: 'Talk',     loop: true,  mouth: true,  idleIntensity: 0.5,  expression: 'talk' },
  interrupted: { group: 'Surprise', loop: false, mouth: false, idleIntensity: 0.4,  expression: 'surprise', transient: true },
};

/**
 * 不同 Live2D 模型的动作组命名差异很大（haru_greeter 用 "Idle"/"Tap"，
 * 别的模型用 "idle_00"/"m01"/"DA_IDLE"...）。这里给「语义组 → 候选真实组名」，
 * adapter.ts 依次尝试，全都没有就退化为「只保持呼吸 + 嘴型，不播动作」。
 */
export const MOTION_ALIASES: Record<SemanticMotion, string[]> = {
  Idle:      ['Idle', 'idle', 'Idle_00', 'idle_00', 'DA_IDLE', 'm01'],
  DeepIdle:  ['Idle', 'idle', 'Idle_00', 'DA_IDLE'],
  LightIdle: ['Idle', 'idle', 'Idle_00', 'Idle_01', 'DA_IDLE'],
  Wake:      ['Wake', 'wake', 'Tap', 'TapBody', 'Idle_01', 'm02'],
  Listen:    ['Listen', 'listen', 'Idle', 'idle', 'Idle_01', 'm03'],
  Think:     ['Think', 'think', 'Idle', 'idle', 'Idle_01', 'm04'],
  Talk:      ['Talk', 'talk', 'Idle', 'idle', 'Idle_01', 'm05'],
  Surprise:  ['Surprise', 'surprise', 'Tap', 'TapBody', 'Idle_01', 'm06'],
};

/**
 * 语义表情 → 候选真实表情名。
 * haru_greeter 的真实名字是 f00..f07，其它模型常见 exp_01 / happy 等。
 */
export const EXPRESSION_ALIASES: Record<SemanticExpression, string[]> = {
  neutral:  ['f00', 'neutral', 'exp_01', 'default'],
  happy:    ['f01', 'happy', 'smile', 'exp_02', 'f02'],
  listen:   ['f03', 'listen', 'exp_03', 'f01'],
  think:    ['f02', 'think', 'exp_04', 'f04'],
  talk:     ['f04', 'talk', 'exp_05', 'f01'],
  surprise: ['f05', 'surprise', 'exp_06', 'f06'],
};

export function specFor(state: Live2dState): MotionSpec {
  return MOTION_MAP[state] ?? MOTION_MAP.idle;
}

/** UI 上的中文标签（给验收日志/面板用） */
export const LIVE2D_STATE_LABEL: Record<Live2dState, string> = {
  idle: '待机',
  deep_idle: '深待机',
  warm_idle: '轻待机',
  wake: '唤醒',
  listening: '倾听',
  thinking: '思考',
  speaking: '说话',
  interrupted: '被插话',
};
