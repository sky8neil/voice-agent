/**
 * 会话标识跟踪 —— **只读**。
 *
 * Stage 2 语义（必须原样遵守）:
 *   session_id = 一次真实对话（由后端 SessionRegistry 维护）
 *   client_id  = 一个 UI/Gateway 连接（握手时后端分配）
 *
 * 本类**绝不**创建/结束 session —— 它只是把发生在别处的事实记下来，
 * 供 UI 显示。多个 UI 可以共享同一个 session_id。
 */
import { EventType, type EventEnvelope } from './protocol';
import { str } from './events';

export interface SessionView {
  /** 当前阶段活动 session（来自 session.started / 事件信封） */
  sessionId: string | null;
  /** 本连接自己的 client_id（来自握手） */
  clientId: string | null;
  /** 本连接第几代（重连 +1） */
  generation: number;
  /** 本连接累计观察到的 session 数（用于验证「第二个客户端不新建管线」） */
  observedSessions: number;
  /** 最近一次 session 开始时间 */
  sessionStartedAt: number | null;
  /** 最近一次 session 结束时间 */
  sessionEndedAt: number | null;
}

export class SessionTracker {
  private readonly view: SessionView = {
    sessionId: null,
    clientId: null,
    generation: 0,
    observedSessions: 0,
    sessionStartedAt: null,
    sessionEndedAt: null,
  };
  private listeners: ((v: SessionView) => void)[] = [];

  onChange(fn: (v: SessionView) => void) { this.listeners.push(fn); return this; }
  get current(): Readonly<SessionView> { return this.view; }

  private emit() { this.listeners.forEach((f) => f(this.view)); }

  setHandshake(clientId: string | null, sessionId: string | null, generation: number): void {
    this.view.clientId = clientId;
    if (sessionId) this.view.sessionId = sessionId;
    this.view.generation = generation;
    this.emit();
  }

  /** 喂入一条事件；只关心与会话相关的事实。 */
  ingest(ev: EventEnvelope): void {
    if (ev.session_id) this.view.sessionId = ev.session_id;
    switch (ev.type) {
      case EventType.SESSION_STARTED:
        this.view.sessionId = ev.session_id ?? this.view.sessionId;
        this.view.sessionStartedAt = ev.timestamp ?? Date.now();
        this.view.observedSessions += 1;
        break;
      case EventType.SESSION_ENDED:
        this.view.sessionEndedAt = ev.timestamp ?? Date.now();
        break;
      case EventType.CLIENT_DISCONNECTED:
        // 只是别的 UI 断开，**不影响** session 归属
        break;
      default:
        if (ev.session_id) this.view.sessionId = ev.session_id;
        break;
    }
    this.emit();
  }

  /** 从快照兜底填充（重连后 get_status）。字段路径以 /gateway/status 实际结构为准。 */
  fromSnapshot(snap: {
    sessions?: {
      active_session_id?: string | null;
      session?: { session_id?: string | null } | null;
    } | null;
    gateway?: { session_id?: string | null; client_id?: string | null } | null;
  } | null): void {
    if (!snap) return;
    const sid =
      snap.sessions?.active_session_id ?? snap.sessions?.session?.session_id ?? snap.gateway?.session_id ?? null;
    if (sid) this.view.sessionId = sid;
    if (snap.gateway?.client_id) this.view.clientId = snap.gateway.client_id;
    this.emit();
  }
}

/** 供日志/调试：把一个事件压成一行可读文本。 */
export function describeEvent(ev: EventEnvelope): string {
  const d = (ev.data ?? {}) as Record<string, unknown>;
  switch (ev.type) {
    case EventType.WAKE_DETECTED:
      return `keyword=${str(d.keyword, '?')} score=${String(d.score ?? '?')}`;
    case EventType.USER_TRANSCRIPT_PARTIAL:
    case EventType.USER_TRANSCRIPT_FINAL:
    case EventType.ASSISTANT_TEXT_DELTA:
      return JSON.stringify(str(d.text));
    case EventType.ASSISTANT_TEXT_DONE:
      return `chars=${String(d.chars ?? '?')}`;
    case EventType.TTS_SPEAKING:
      return `phase=${str(d.phase, '?')}`;
    case EventType.STATE_ACTIVE:
    case EventType.STATE_WARM_IDLE:
    case EventType.STATE_IDLE:
      return `${str(d.from, '?')}→${str(d.to, '?')} reason=${str(d.reason, '-')}`;
    case EventType.SESSION_STARTED:
    case EventType.SESSION_ENDED:
      return `source=${str(d.source, '?')}`;
    case EventType.CLIENT_CONNECTED:
    case EventType.CLIENT_DISCONNECTED:
      return `kind=${str(d.kind, '?')}`;
    default:
      return Object.keys(d).length ? JSON.stringify(d).slice(0, 160) : '';
  }
}
