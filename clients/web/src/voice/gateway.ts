/**
 * Gateway 连接层 —— UI 与后端之间**唯一**的通道。
 *
 * 职责:
 *   · 自动连接 / 自动重连（指数退避 + 抖动）
 *   · ping/pong 心跳（超时判定为假死 → 强制重连）
 *   · 事件分发（onEvent）与命令应答配对（request/awaitReply）
 *   · 连接状态机 + 结构化日志
 *
 * 明确不做（Stage 5 铁律）:
 *   · 不创建 session、不结束 session
 *   · 不接触 ASR/TTS/KWS/supervisor/GPU
 *   · 只连 Gateway 的 /gateway/ws
 */
import { EventType, PROTOCOL_VERSION, SAFE_COMMANDS, type EventEnvelope } from './protocol';
import { parseFrame, readHello } from './events';

export type ConnState = 'idle' | 'connecting' | 'connected' | 'reconnecting' | 'disconnected';

export interface GatewayLogEntry {
  t: number;
  level: 'info' | 'warn' | 'error';
  msg: string;
}

export interface GatewayOptions {
  /** ws://127.0.0.1:8000/gateway/ws（可传 http(s) URL，会自动换协议） */
  url: string;
  /** 自报身份：web / live2d / generic（后端仅用于统计，role 会被强制为 observer） */
  kind?: string;
  /** 心跳间隔（ms） */
  pingIntervalMs?: number;
  /** pong 超时（ms），超过即认为链路假死 */
  pongTimeoutMs?: number;
  /** 退避参数 */
  backoffBaseMs?: number;
  backoffFactor?: number;
  backoffMaxMs?: number;
  /** 是否构造即连接 */
  autoStart?: boolean;
}

export interface HelloInfo {
  clientId: string | null;
  sessionId: string | null;
  status: Record<string, unknown> | null;
  capabilities: { events: boolean; commands: string[]; reserved_commands: string[] } | null;
  kind: string | null;
  role: string | null;
}

type Handler<T> = (payload: T) => void;

interface Pending {
  resolve: (data: unknown) => void;
  reject: (err: Error) => void;
  timer: number;
  /** 发出时刻，用于统一统计 RTT（所有命令，不只心跳） */
  sentAt: number;
}

export class GatewayClient {
  readonly opts: Required<Omit<GatewayOptions, 'url' | 'kind'>> & { url: string; kind: string };

  private ws: WebSocket | null = null;
  private state: ConnState = 'idle';
  private attempt = 0;
  private pingTimer: number | null = null;
  private pongTimer: number | null = null;
  private reconnectTimer: number | null = null;
  private manualClose = false;
  private pending = new Map<string, Pending>();
  private reqSeq = 0;

  /** 最近一次握手信息（client_id / 快照） */
  hello: HelloInfo | null = null;
  /** 连接代次：每次成功连接 +1（UI 可据此重置会话视图） */
  generation = 0;
  /** 最近一次 pong 的往返延迟（ms） */
  lastRttMs: number | null = null;
  /** 收到的帧统计（验收/诊断用） */
  readonly stats = { events: 0, replies: 0, unknown: 0, reconnects: 0, pongs: 0, pings: 0 };

  private onEventH: Handler<EventEnvelope>[] = [];
  private onStateH: Handler<ConnState>[] = [];
  private onHelloH: Handler<HelloInfo>[] = [];
  private onLogH: Handler<GatewayLogEntry>[] = [];

  constructor(options: GatewayOptions) {
    this.opts = {
      url: toWsUrl(options.url),
      kind: options.kind ?? 'web',
      pingIntervalMs: options.pingIntervalMs ?? 15000,
      pongTimeoutMs: options.pongTimeoutMs ?? 5000,
      backoffBaseMs: options.backoffBaseMs ?? 500,
      backoffFactor: options.backoffFactor ?? 1.6,
      backoffMaxMs: options.backoffMaxMs ?? 15000,
      autoStart: options.autoStart ?? true,
    };
    if (this.opts.autoStart) this.connect();
  }

  // ---------------------------------------------------------------- 订阅
  onEvent(h: Handler<EventEnvelope>) { this.onEventH.push(h); return this; }
  onState(h: Handler<ConnState>) { this.onStateH.push(h); return this; }
  onHello(h: Handler<HelloInfo>) { this.onHelloH.push(h); return this; }
  onLog(h: Handler<GatewayLogEntry>) { this.onLogH.push(h); return this; }

  get connectionState(): ConnState { return this.state; }

  /** 实际连接的 URL（含 kind 参数） */
  get endpoint(): string {
    const sep = this.opts.url.includes('?') ? '&' : '?';
    return `${this.opts.url}${sep}kind=${encodeURIComponent(this.opts.kind)}&role=observer`;
  }

  // ---------------------------------------------------------------- 连接
  connect(): void {
    if (this.ws && (this.state === 'connected' || this.state === 'connecting')) return;
    this.manualClose = false;
    this.setState(this.attempt === 0 ? 'connecting' : 'reconnecting');

    let ws: WebSocket;
    try {
      ws = new WebSocket(this.endpoint);
    } catch (e) {
      this.log('error', `WebSocket 构造失败: ${String(e)}`);
      this.scheduleReconnect();
      return;
    }
    this.ws = ws;

    ws.onopen = () => {
      this.attempt = 0;
      this.generation += 1;
      this.setState('connected');
      this.log('info', `已连接 ${this.endpoint}（第 ${this.generation} 代）`);
      this.startPing();
    };

    ws.onmessage = (ev: MessageEvent) => {
      const raw = typeof ev.data === 'string' ? ev.data : '';
      const parsed = parseFrame(raw);
      if (parsed.problem && parsed.kind === 'unknown') {
        this.stats.unknown += 1;
        this.log('warn', `忽略无法解析的帧: ${parsed.problem}`);
        return;
      }
      if (parsed.kind === 'reply' && parsed.reply) {
        this.stats.replies += 1;
        this.resolveReply(parsed.reply);
        return;
      }
      if (parsed.kind === 'event' && parsed.event) {
        this.stats.events += 1;
        const env = parsed.event;
        if (env.type === EventType.SYSTEM_READY) {
          const hello = readHello(env);
          this.hello = {
            clientId: env.client_id,
            sessionId: env.session_id,
            status: (hello.status as unknown as Record<string, unknown>) ?? null,
            capabilities: hello.capabilities,
            kind: hello.kind,
            role: hello.role,
          };
          this.onHelloH.forEach((h) => h(this.hello!));
          this.log(
            'info',
            `握手完成 client_id=${env.client_id} role=${hello.role} ` +
              `caps=[${(hello.capabilities?.commands ?? []).join(',')}]`,
          );
        }
        this.onEventH.forEach((h) => h(env));
        return;
      }
      this.stats.unknown += 1;
    };

    ws.onerror = () => {
      this.log('warn', 'WebSocket 错误（将进入重连）');
    };

    ws.onclose = (ev: CloseEvent) => {
      this.stopPing();
      this.ws = null;
      this.rejectAllPending(new Error('gateway disconnected'));
      if (this.manualClose) {
        this.setState('disconnected');
        this.log('info', `手动断开（code=${ev.code}）`);
        return;
      }
      this.log('warn', `连接断开 code=${ev.code}${ev.reason ? ` reason=${ev.reason}` : ''} → 自动重连`);
      this.scheduleReconnect();
    };
  }

  /** 手动断开：不再自动重连。 */
  /**
   * 【测试专用】模拟一次「非自愿断线」——直接掐掉底层 socket，
   * 用于验证自动重连与重连后 get_status。正常业务代码不要调用。
   */
  simulateDrop(reason = '模拟网络中断'): void {
    this.log('warn', `simulateDrop: ${reason}`);
    const ws = this.ws;
    if (!ws) return;
    this.manualClose = false; // 关键：走「非自愿断线」路径 → 自动重连
    try {
      ws.close();
    } catch {
      /* 已关闭 */
    }
  }

  close(): void {
    this.manualClose = true;
    this.stopPing();
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    try { this.ws?.close(1000, 'client-close'); } catch { /* ignore */ }
    this.ws = null;
    this.setState('disconnected');
  }

  /** 「手动重连」按钮用：重置退避后立刻重连。 */
  reconnectNow(): void {
    this.attempt = 0;
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    try { this.ws?.close(1000, 'manual-reconnect'); } catch { /* ignore */ }
    this.ws = null;
    this.manualClose = false;
    this.connect();
  }

  private scheduleReconnect(): void {
    if (this.manualClose || this.reconnectTimer !== null) return;
    this.stats.reconnects += 1;
    this.setState('reconnecting');
    const { backoffBaseMs, backoffFactor, backoffMaxMs } = this.opts;
    const raw = Math.min(backoffMaxMs, backoffBaseMs * Math.pow(backoffFactor, this.attempt));
    const jitter = 0.8 + Math.random() * 0.4; // ±20%
    const delay = Math.round(raw * jitter);
    this.attempt += 1;
    this.log('info', `第 ${this.attempt} 次重连将在 ${delay}ms 后尝试`);
    this.reconnectTimer = window.setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, delay);
  }

  private setState(s: ConnState): void {
    if (this.state === s) return;
    this.state = s;
    this.onStateH.forEach((h) => h(s));
  }

  // ---------------------------------------------------------------- 心跳
  private startPing(): void {
    this.stopPing();
    this.pingTimer = window.setInterval(() => {
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
      const rid = this.nextRequestId('ping');
      const sentAt = performance.now();
      this.stats.pings += 1;
      try {
        this.ws.send(JSON.stringify({ type: 'command.ping', request_id: rid }));
      } catch {
        return;
      }
      this.pending.set(rid, {
        resolve: () => {
          this.stats.pongs += 1;
          this.lastRttMs = Math.round(performance.now() - sentAt);
          this.clearPongTimer();
        },
        reject: () => { /* 超时由 pongTimer 处理 */ },
        timer: 0,
        sentAt,
      });
      // pong 超时 → 判定链路假死，强制重连
      this.clearPongTimer();
      this.pongTimer = window.setTimeout(() => {
        this.log('warn', `ping 超时（>${this.opts.pongTimeoutMs}ms）→ 强制重连`);
        this.pending.delete(rid);
        try { this.ws?.close(4000, 'pong-timeout'); } catch { /* ignore */ }
      }, this.opts.pongTimeoutMs);
    }, this.opts.pingIntervalMs);
  }

  private clearPongTimer(): void {
    if (this.pongTimer !== null) {
      window.clearTimeout(this.pongTimer);
      this.pongTimer = null;
    }
  }

  private stopPing(): void {
    if (this.pingTimer !== null) { window.clearInterval(this.pingTimer); this.pingTimer = null; }
    this.clearPongTimer();
  }

  // ---------------------------------------------------------------- 命令
  private nextRequestId(prefix: string): string {
    this.reqSeq += 1;
    return `${prefix}-${this.reqSeq}-${Math.random().toString(36).slice(2, 8)}`;
  }

  /**
   * 低层发送 + 等待应答。**只允许 SAFE_COMMANDS**（本地硬拦截）。
   */
  request<T = unknown>(type: string, payload: Record<string, unknown> = {}, timeoutMs = 5000): Promise<T> {
    if (!SAFE_COMMANDS.includes(type)) {
      return Promise.reject(
        new Error(`命令 ${type} 未在 Stage 5 白名单内（仅 ${SAFE_COMMANDS.join(', ')}）`),
      );
    }
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      return Promise.reject(new Error('gateway 未连接'));
    }
    const rid = this.nextRequestId(type.replace('command.', ''));
    const sentAt = performance.now();
    return new Promise<T>((resolve, reject) => {
      const timer = window.setTimeout(() => {
        this.pending.delete(rid);
        reject(new Error(`${type} 超时（${timeoutMs}ms）`));
      }, timeoutMs);
      this.pending.set(rid, {
        resolve: (d) => resolve(d as T),
        reject,
        timer,
        sentAt,
      });
      const frame = {
        type,
        request_id: rid,
        protocol_version: PROTOCOL_VERSION,
        data: payload,
      };
      try {
        this.ws!.send(JSON.stringify(frame));
      } catch (e) {
        window.clearTimeout(timer);
        this.pending.delete(rid);
        reject(new Error(`发送失败: ${String(e)}`));
      }
    });
  }

  private resolveReply(reply: { request_id: string | null; data?: { ok?: boolean; error?: string; data?: unknown } }): void {
    const rid = reply.request_id;
    if (rid === null) return;
    const p = this.pending.get(rid);
    if (!p) return;
    this.pending.delete(rid);
    window.clearTimeout(p.timer);
    // 统一 RTT 统计（心跳与业务命令都算）
    this.lastRttMs = Math.round(performance.now() - p.sentAt);
    const body = reply.data ?? {};
    if (body.ok === false) {
      p.reject(new Error(body.error || 'command failed'));
      return;
    }
    p.resolve(body.data ?? body);
  }

  private rejectAllPending(err: Error): void {
    this.pending.forEach((p) => {
      window.clearTimeout(p.timer);
      p.reject(err);
    });
    this.pending.clear();
  }

  private log(level: GatewayLogEntry['level'], msg: string): void {
    const entry: GatewayLogEntry = { t: Date.now(), level, msg };
    this.onLogH.forEach((h) => h(entry));
  }
}

/** http(s)/裸主机 → ws(s) */
export function toWsUrl(input: string): string {
  let u = (input || '').trim();
  if (!u) u = `${location.protocol}//${location.hostname}:8000/gateway/ws`;
  if (u.startsWith('ws://') || u.startsWith('wss://')) return u;
  if (u.startsWith('http://')) return 'ws://' + u.slice('http://'.length);
  if (u.startsWith('https://')) return 'wss://' + u.slice('https://'.length);
  if (u.startsWith('/')) {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    return `${proto}//${location.host}${u}`;
  }
  return `ws://${u}`;
}
