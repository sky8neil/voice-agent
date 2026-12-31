/**
 * Event Protocol v1 —— 前端侧镜像（只读）
 *
 * 权威定义在后端 `core/events/protocol.py`（PROTOCOL_VERSION = 1）。
 * 本文件是**唯一**允许出现事件字符串字面量的地方；前端其它模块一律引用这里。
 *
 * 协议稳定性承诺（后端 Stage 2 起生效，前端据此开发）:
 *   · 字段只增不改不删；新增字段必须可选
 *   · type 字符串只增不改（改名 = breaking change）
 *   · PROTOCOL_VERSION 在 breaking change 时 +1
 *
 * ⚠️ 前端**绝不能**因为 UI 需要而修改本文件的语义 —— 只跟着后端走。
 */

export const PROTOCOL_VERSION = 1;

/** 与后端 `EventType` 一一对应。 */
export const EventType = {
  // 系统
  SYSTEM_READY: 'system.ready',

  // 三态状态机
  STATE_ACTIVE: 'state.active',
  STATE_WARM_IDLE: 'state.warm_idle',
  STATE_IDLE: 'state.idle',

  // 唤醒
  WAKE_DETECTED: 'wake.detected',

  // 用户语音
  USER_SPEECH_START: 'user.speech_start',
  USER_SPEECH_END: 'user.speech_end',
  USER_TRANSCRIPT_PARTIAL: 'user.transcript.partial',
  USER_TRANSCRIPT_FINAL: 'user.transcript.final',

  // 助手思考/文本
  ASSISTANT_THINKING: 'assistant.thinking',
  ASSISTANT_TEXT_DELTA: 'assistant.text.delta',
  ASSISTANT_TEXT_DONE: 'assistant.text.done',

  // TTS 生命周期
  TTS_STARTING: 'tts.starting',
  TTS_READY: 'tts.ready',
  TTS_SPEAKING: 'tts.speaking',
  TTS_STOPPED: 'tts.stopped',
  TTS_ERROR: 'tts.error',

  // 打断
  ASSISTANT_INTERRUPTED: 'assistant.interrupted',

  // 会话
  SESSION_STARTED: 'session.started',
  SESSION_ENDED: 'session.ended',

  // 客户端连接
  CLIENT_CONNECTED: 'client.connected',
  CLIENT_DISCONNECTED: 'client.disconnected',

  // 错误
  ERROR: 'error',

  // 数字人（FeatherTalk Stage1：只读状态广播）
  AVATAR_STATUS: 'avatar.status',
} as const;

export type EventTypeName = (typeof EventType)[keyof typeof EventType];

export const ALL_EVENT_TYPES: readonly string[] = Object.values(EventType);

/** v1 envelope（后端 make_event 的线格式）。 */
export interface EventEnvelope<T = Record<string, unknown>> {
  type: string;
  /** epoch 秒（float）—— 后端保证，非 ISO8601 */
  timestamp: number;
  session_id: string | null;
  client_id: string | null;
  request_id: string | null;
  seq: number | null;
  protocol_version: number;
  data: T;
}

/** command.* 应答（后端 make_reply 的线格式）。type 固定 `command.reply`。 */
export interface CommandReply<T = unknown> {
  type: 'command.reply';
  timestamp: number;
  session_id: string | null;
  client_id: string | null;
  request_id: string | null;
  protocol_version: number;
  data: {
    ok: boolean;
    error?: string;
    data?: T;
  };
}

/** 对外三态（用户语义）。 */
export type VoiceState = 'ACTIVE' | 'WARM_IDLE' | 'IDLE';

/** 后端 SAFE_COMMANDS —— 本阶段**唯一**允许前端调用的命令。 */
export const SAFE_COMMANDS: readonly string[] = ['command.get_status', 'command.ping'];

/**
 * 后端 RESERVED_COMMANDS —— 已定义但本阶段禁用。
 * 前端不仅不调用，还在 commands.ts 做**本地硬拦截**（defense in depth）：
 * 即使有人误调，也到不了网络层。
 */
export const RESERVED_COMMANDS: readonly string[] = [
  'command.wake',
  'command.interrupt',
  'command.end_session',
  'command.send_text',
  'command.set_character',
  'command.set_voice',
  'command.set_mode',
];

export interface Capabilities {
  events: boolean;
  commands: string[];
  reserved_commands: string[];
}

/** system.ready 首帧 data.status 的形状（后端 build_status 的子集，字段可选）。 */
export interface StatusSnapshot {
  gateway?: {
    uptime_s?: number;
    pid?: number;
    ws_clients?: number;
    eventbus?: { published?: number; dropped?: number; errors?: number; subscribers?: number };
  };
  core?: {
    pid?: number;
    /** ⚠️ 粗粒度兜底标签（后端由 worker 状态推断），**不是**真三态 */
    state?: string;
    active_session_id?: string | null;
    sessions_total?: number;
  };
  workers?: { asr?: string; tts?: string };
  gpu?: Record<string, unknown>;
  sessions?: {
    clients_total?: number;
    observers?: number;
    audio_clients?: number;
    sessions_total?: number;
    active_session_id?: string | null;
  };
  protocol_version?: number;
}
