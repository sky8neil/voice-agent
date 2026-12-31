/**
 * UI Store —— 前端唯一的**状态真相**。
 *
 * 只被 ui/adapter.ts 写入；UI 组件与 Live2D 只读订阅。
 * 这里不含任何后端概念（不碰 PID/GPU/端口），只有 UI 需要的东西。
 */
import type { ConnState, HelloInfo, GatewayLogEntry } from '../voice/gateway';
import type { SessionView } from '../voice/session';
import type { StatusSnapshot, VoiceState } from '../voice/protocol';

/**
 * Live2D 状态（UI 语义，与后端无关）。
 * 用户映射表:
 *   state.idle            → deep_idle  深待机
 *   state.warm_idle       → warm_idle  轻待机
 *   wake.detected         → wake       唤醒
 *   user.speech_start     → listening  倾听
 *   assistant.thinking    → thinking   思考
 *   tts.speaking(start)   → speaking   说话 + 嘴型
 *   assistant.interrupted → interrupted（立即闭嘴）随后回 listening
 *   （初始/无状态）        → idle       待机
 */
export type Live2dState =
  | 'idle'
  | 'wake'
  | 'listening'
  | 'thinking'
  | 'speaking'
  | 'interrupted'
  | 'warm_idle'
  | 'deep_idle';

export interface LogRow {
  t: number;
  kind: 'event' | 'conn' | 'cmd' | 'error' | 'ui';
  text: string;
  detail?: string;
}

export interface ConnectionView {
  state: ConnState;
  endpoint: string;
  generation: number;
  rttMs: number | null;
  since: number | null;
  hello: HelloInfo | null;
  /** 自动重连统计 */
  reconnects: number;
}

export interface UiState {
  connection: ConnectionView;
  /** 真三态：以事件为准，快照兜底（兜底时 source='snapshot' 并在 UI 标注） */
  voiceState: VoiceState | null;
  voiceStateSource: 'event' | 'snapshot' | null;
  /** 用户转写 */
  transcript: { partial: string; finals: string[] };
  /** assistant 文本（流式拼接） */
  assistantText: { streaming: string; finals: string[] };
  /** 后端 TTS 是否在说话（来自 tts.speaking 事件，不是本地播放状态） */
  speaking: boolean;
  /**
   * 最近一次 assistant.interrupted 的本地接收时刻（ms）。
   * 事实字段：打断与随后的 tts.speaking(stop) 到达顺序不保证，
   * 用它判定「本次停嘴是打断还是正常播完」才可靠。
   */
  lastInterruptAt: number | null;
  /** Live2D 目标状态 */
  live2dState: Live2dState;
  /** 手动禁用 Live2D（验证「禁用后聊天正常」） */
  live2dEnabled: boolean;
  session: Readonly<SessionView>;
  status: StatusSnapshot | null;
  counters: { events: number; errors: number; reconnects: number; observers: number };
  log: LogRow[];
}

const MAX_LOG = 500;

export class UiStore {
  private state: UiState;
  private listeners: ((s: UiState) => void)[] = [];

  constructor(init: Partial<UiState> = {}) {
    this.state = {
      connection: {
        state: 'idle',
        endpoint: '',
        generation: 0,
        rttMs: null,
        since: null,
        hello: null,
        reconnects: 0,
      },
      voiceState: null,
      voiceStateSource: null,
      transcript: { partial: '', finals: [] },
      assistantText: { streaming: '', finals: [] },
      speaking: false,
      lastInterruptAt: null,
      live2dState: 'idle',
      live2dEnabled: true,
      session: {
        sessionId: null,
        clientId: null,
        generation: 0,
        observedSessions: 0,
        sessionStartedAt: null,
        sessionEndedAt: null,
      },
      status: null,
      counters: { events: 0, errors: 0, reconnects: 0, observers: 0 },
      log: [],
      ...init,
    };
  }

  getState(): Readonly<UiState> { return this.state; }
  subscribe(fn: (s: UiState) => void): () => void {
    this.listeners.push(fn);
    return () => { this.listeners = this.listeners.filter((f) => f !== fn); };
  }
  private notify(): void { this.listeners.forEach((f) => f(this.state)); }

  // ------------------------------------------------------------- 写入口
  patch(p: Partial<UiState>): void {
    this.state = { ...this.state, ...p };
    this.notify();
  }

  patchConnection(p: Partial<ConnectionView>): void {
    this.state = { ...this.state, connection: { ...this.state.connection, ...p } };
    this.notify();
  }

  bumpCounter(k: keyof UiState['counters'], by = 1): void {
    this.state = {
      ...this.state,
      counters: { ...this.state.counters, [k]: this.state.counters[k] + by },
    };
    this.notify();
  }

  /** 观察者总数（来自后端 client.connected/disconnected 的 observers_total）。 */
  setObservers(n: number): void {
    const v = Number.isFinite(n) ? n : 0;
    if (this.state.counters.observers === v) return;
    this.state = { ...this.state, counters: { ...this.state.counters, observers: v } };
    this.notify();
  }

  appendLog(row: LogRow): void {
    const log = this.state.log.length >= MAX_LOG ? this.state.log.slice(-MAX_LOG + 1) : this.state.log.slice();
    log.push(row);
    this.state = { ...this.state, log };
    this.notify();
  }

  logFromGateway(e: GatewayLogEntry): void {
    this.appendLog({
      t: e.t,
      kind: e.level === 'error' ? 'error' : 'conn',
      text: e.msg,
    });
  }

  /** 把内部状态导出成可断言的 JSON（验收脚本用）。 */
  snapshotForAssert(): Record<string, unknown> {
    const s = this.state;
    return {
      connection: {
        state: s.connection.state,
        generation: s.connection.generation,
        rttMs: s.connection.rttMs,
        reconnects: s.connection.reconnects,
        endpoint: s.connection.endpoint,
      },
      voiceState: s.voiceState,
      voiceStateSource: s.voiceStateSource,
      transcript: s.transcript,
      assistantText: s.assistantText,
      speaking: s.speaking,
      live2dState: s.live2dState,
      live2dEnabled: s.live2dEnabled,
      session: s.session,
      counters: s.counters,
    };
  }
}
