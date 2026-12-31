/**
 * 帧解析 / 校验 —— 把 Gateway 的原始文本安全地变成结构化对象。
 *
 * 只做「形状判断」，不做业务解释（业务解释全部在 ui/adapter.ts）。
 * 任何异常输入都不抛，返回 null 或带 error 的结果 —— UI 不能因为脏帧崩掉。
 */
import {
  ALL_EVENT_TYPES,
  EventType,
  PROTOCOL_VERSION,
  type CommandReply,
  type EventEnvelope,
  type StatusSnapshot,
} from './protocol';

export type FrameKind = 'event' | 'reply' | 'unknown';

export interface ParsedFrame {
  kind: FrameKind;
  event?: EventEnvelope;
  reply?: CommandReply;
  /** 解析失败/协议不匹配时的可读原因（不等于错误事件） */
  problem?: string;
}

function isObject(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v);
}

/** 解析一帧文本；永不抛异常。 */
export function parseFrame(raw: string): ParsedFrame {
  let obj: unknown;
  try {
    obj = JSON.parse(raw);
  } catch {
    return { kind: 'unknown', problem: 'malformed json' };
  }
  if (!isObject(obj)) return { kind: 'unknown', problem: 'not an object' };

  const type = typeof obj.type === 'string' ? obj.type : '';
  const pv = obj.protocol_version;

  if (type === 'command.reply') {
    return { kind: 'reply', reply: obj as unknown as CommandReply };
  }
  if (type === EventType.SYSTEM_READY || ALL_EVENT_TYPES.includes(type)) {
    if (pv !== undefined && pv !== PROTOCOL_VERSION) {
      // 已知类型的协议版本不匹配：仍然投递（字段只增不改），但标记 problem
      return {
        kind: 'event',
        event: obj as unknown as EventEnvelope,
        problem: `protocol_version=${String(pv)} != ${PROTOCOL_VERSION}`,
      };
    }
    return { kind: 'event', event: obj as unknown as EventEnvelope };
  }
  return { kind: 'unknown', problem: `unknown type: ${type || '(empty)'}` };
}

/** system.ready 首帧：取出握手能力与状态快照。 */
export function readHello(ev: EventEnvelope): {
  status: StatusSnapshot | null;
  capabilities: { events: boolean; commands: string[]; reserved_commands: string[] } | null;
  kind: string | null;
  role: string | null;
} {
  const d = (ev.data ?? {}) as Record<string, unknown>;
  const status = isObject(d.status) ? (d.status as StatusSnapshot) : null;
  const caps = isObject(d.capabilities)
    ? {
        events: Boolean((d.capabilities as Record<string, unknown>).events),
        commands: toStringArray((d.capabilities as Record<string, unknown>).commands),
        reserved_commands: toStringArray(
          (d.capabilities as Record<string, unknown>).reserved_commands,
        ),
      }
    : null;
  return {
    status,
    capabilities: caps,
    kind: typeof d.kind === 'string' ? d.kind : null,
    role: typeof d.role === 'string' ? d.role : null,
  };
}

function toStringArray(v: unknown): string[] {
  return Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : [];
}

/** 从事件 data 里安全取字符串字段。 */
export function str(v: unknown, fallback = ''): string {
  return typeof v === 'string' ? v : fallback;
}

/** 从事件 data 里安全取文本（兼容 text / transcript / delta 等命名）。 */
export function pickText(data: Record<string, unknown> | undefined): string {
  if (!data) return '';
  for (const k of ['text', 'transcript', 'delta', 'content']) {
    const v = data[k];
    if (typeof v === 'string') return v;
  }
  return '';
}
