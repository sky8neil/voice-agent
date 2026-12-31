/**
 * VoiceUIAdapter —— Gateway Event → UI Store 的**唯一**解释点。
 *
 * 全前端只有这个文件允许对事件类型做分支。
 * 以后 Event Protocol v2 来了，只改这里（+ voice/protocol.ts 的字面量），
 * UI 组件与 Live2D 完全不用动。
 *
 * 写入规则:
 *   · voiceState  ← state.active / state.warm_idle / state.idle（事件为准）
 *   · speaking    ← tts.speaking(phase=start|stop)
 *   · live2dState ← 见 store.ts 顶部映射表（activity 优先于 ambient）
 */
import { EventType, type EventEnvelope, type StatusSnapshot, type VoiceState } from '../voice/protocol';
import { pickText, str } from '../voice/events';
import { describeEvent, type SessionTracker } from '../voice/session';
import type { ConnState, HelloInfo } from '../voice/gateway';
import type { Live2dState, UiStore } from './store';

/** 插话后「interrupted」姿态的保留时长，随后自动回 listening。 */
const INTERRUPT_LINGER_MS = 600;

export class VoiceUIAdapter {
  /** 环境态（由三态决定） */
  private ambient: Live2dState = 'idle';
  /** 活动态（由说话/唤醒/倾听/思考决定），优先于环境态 */
  private activity: Live2dState | null = null;
  private interruptTimer: number | null = null;
  private lastStateEventAt = 0;

  constructor(
    private readonly store: UiStore,
    private readonly sessions: SessionTracker,
  ) {}

  // ------------------------------------------------------------- 连接面
  applyHello(h: HelloInfo): void {
    this.store.patchConnection({ hello: h, endpoint: this.store.getState().connection.endpoint });
    this.sessions.setHandshake(h.clientId, h.sessionId, this.store.getState().connection.generation);
    this.store.appendLog({
      t: Date.now(),
      kind: 'conn',
      text: `握手 client_id=${h.clientId ?? '-'} role=${h.role ?? '-'}`,
      detail: `可用命令: ${(h.capabilities?.commands ?? []).join(', ')}`,
    });
    if (h.status) this.applySnapshot(h.status as unknown as StatusSnapshot, 'hello');
  }

  /** 帧无法解析（由 gateway 的 warn 日志转发）：计入 errors 计数 */
  noteFrameError(): void {
    this.store.bumpCounter('errors');
  }

  /**
   * 连接状态变化。`info` 由 main.ts 从 Gateway 传入真实代号/重连次数 ——
   * 不传时退回 store 旧值（否则 UI 的「第 N 代」永远是 1，真实缺陷已修）。
   */
  applyConnState(s: ConnState, info?: { generation?: number; reconnects?: number }): void {
    const prev = this.store.getState().connection.state;
    const cur = this.store.getState().connection;
    this.store.patchConnection({
      state: s,
      since: Date.now(),
      generation: info?.generation ?? cur.generation,
      reconnects: info?.reconnects ?? cur.reconnects,
    });
    if (s === 'connected') {
      // 重连成功后：三态标记为「待事件校准」，等首个 state.* 事件或 get_status 兜底
      if (prev === 'reconnecting' || prev === 'disconnected') {
        this.store.patch({ voiceStateSource: this.store.getState().voiceStateSource });
      }
    }
    if (s === 'reconnecting' || s === 'disconnected') {
      this.activity = null;
      this.speaking(false);
    }
  }

  /** 快照兜底：仅当尚无事件级三态时采用（并在 UI 标注 source）。 */
  applySnapshot(snap: StatusSnapshot, why: 'hello' | 'get_status' | 'reconnect' = 'get_status'): void {
    this.store.patch({ status: snap });
    // 快照兜底会话标识（重连后也能显示 session_id）
    this.sessions.fromSnapshot(snap as never);
    this.store.patch({ session: this.sessions.current });
    const coarse = (snap as unknown as { core?: { state?: string } }).core?.state;
    if (!coarse) return;
    const mapped: VoiceState = coarse === 'ACTIVE' ? 'ACTIVE' : 'IDLE';
    const cur = this.store.getState();
    if (cur.voiceStateSource !== 'event') {
      this.store.patch({ voiceState: mapped, voiceStateSource: 'snapshot' });
      this.ambient = mapped === 'ACTIVE' ? 'idle' : 'deep_idle';
      this.sync();
      this.store.appendLog({
        t: Date.now(),
        kind: 'ui',
        text: `快照兜底三态=${mapped}（${why}，粗粒度；等待 state.* 事件校准）`,
      });
    }
    this.applyCountersFromSnapshot(snap);
  }

  applyCountersFromSnapshot(snap: StatusSnapshot): void {
    const eb = (snap as unknown as { eventbus?: { dropped?: number; errors?: number } }).eventbus;
    if (eb && ((eb.dropped ?? 0) > 0 || (eb.errors ?? 0) > 0)) {
      this.store.appendLog({
        t: Date.now(),
        kind: 'error',
        text: `EventBus 异常 dropped=${eb.dropped} errors=${eb.errors}`,
      });
    }
  }

  // ------------------------------------------------------------- 事件面
  ingest(ev: EventEnvelope): void {
    this.store.bumpCounter('events');
    const d = (ev.data ?? {}) as Record<string, unknown>;
    this.sessions.ingest(ev);
    // session 视图必须回写 store，否则 UI 永远看不到 session_id（真实缺陷，已修）
    this.store.patch({ session: this.sessions.current });

    switch (ev.type) {
      // ---------- 三态（事件为准，覆盖快照兜底） ----------
      // 顺序要紧：先更新 ambient 再 setState —— setState 内部会 sync()，
      // 否则 UI 会比真实状态慢一拍（真实缺陷，已修）。
      case EventType.STATE_ACTIVE:
        this.ambient = 'idle';
        this.setState('ACTIVE', 'event');
        break;
      case EventType.STATE_WARM_IDLE:
        this.ambient = 'warm_idle';
        this.setState('WARM_IDLE', 'event');
        break;
      case EventType.STATE_IDLE:
        this.ambient = 'deep_idle';
        this.setState('IDLE', 'event');
        break;

      // ---------- 唤醒 / 倾听 / 思考 / 说话 ----------
      case EventType.WAKE_DETECTED:
        this.setActivity('wake');
        break;
      case EventType.USER_SPEECH_START:
        this.setActivity('listening');
        break;
      case EventType.USER_SPEECH_END:
        // 保持 listening，等 assistant.thinking / tts.speaking 接手
        break;
      case EventType.ASSISTANT_THINKING:
        this.setActivity('thinking');
        break;
      case EventType.TTS_SPEAKING:
        if (str(d.phase) === 'stop') {
          this.speaking(false);
          // 一轮说完：会话仍在 ACTIVE 则回倾听，否则回环境态
          if (this.store.getState().voiceState === 'ACTIVE') this.setActivity('listening');
          else this.clearActivity();
        } else {
          this.speaking(true);
          this.setActivity('speaking');
        }
        break;

      // ---------- 文本 ----------
      case EventType.USER_TRANSCRIPT_PARTIAL:
        this.store.patch({
          transcript: { ...this.store.getState().transcript, partial: pickText(d) },
        });
        break;
      case EventType.USER_TRANSCRIPT_FINAL: {
        const t = pickText(d);
        const prev = this.store.getState().transcript;
        this.store.patch({ transcript: { partial: '', finals: t ? [...prev.finals, t] : prev.finals } });
        break;
      }
      case EventType.ASSISTANT_TEXT_DELTA: {
        const cur = this.store.getState().assistantText;
        this.store.patch({
          assistantText: { ...cur, streaming: cur.streaming + pickText(d) },
        });
        break;
      }
      case EventType.ASSISTANT_TEXT_DONE: {
        const cur = this.store.getState().assistantText;
        const text = cur.streaming.trim();
        this.store.patch({
          assistantText: { streaming: '', finals: text ? [...cur.finals, text] : cur.finals },
        });
        break;
      }

      // ---------- 插话：立即闭嘴 ----------
      case EventType.ASSISTANT_INTERRUPTED:
        // 先记「打断事实」：紧跟其后的 tts.speaking(stop) 到达顺序不保证，
        // Live2D 层据此把停嘴原因标成 interrupted（而不是 completed）。
        this.store.patch({ lastInterruptAt: Date.now() });
        this.speaking(false); // 同步写 store → Live2D 同步收到 → 嘴型立刻闭合
        this.setActivity('interrupted');
        if (this.interruptTimer !== null) window.clearTimeout(this.interruptTimer);
        this.interruptTimer = window.setTimeout(() => {
          this.interruptTimer = null;
          this.setActivity(this.store.getState().voiceState === 'ACTIVE' ? 'listening' : null);
        }, INTERRUPT_LINGER_MS);
        break;

      // ---------- 会话 ----------
      case EventType.SESSION_STARTED:
        this.clearActivity();
        this.speaking(false);
        this.store.patch({
          transcript: { partial: '', finals: [] },
          assistantText: { streaming: '', finals: [] },
        });
        break;
      case EventType.SESSION_ENDED:
        this.clearActivity();
        this.speaking(false);
        break;

      // ---------- TTS 生命周期（只显示，不介入） ----------
      case EventType.TTS_STARTING:
      case EventType.TTS_READY:
      case EventType.TTS_STOPPED:
        break;
      case EventType.TTS_ERROR:
        this.store.appendLog({ t: Date.now(), kind: 'error', text: `tts.error ${JSON.stringify(d).slice(0, 120)}` });
        break;

      // ---------- 多客户端 ----------
      // 只把「观察者总数」记下来给 UI 显示；不参与任何会话/管线逻辑。
      case EventType.CLIENT_CONNECTED:
      case EventType.CLIENT_DISCONNECTED: {
        const total = Number((d as { observers_total?: number })?.observers_total ?? 0);
        this.store.setObservers(total);
        break;
      }

      default: {
        // 未映射事件：只进日志，UI 不受影响。
        // 但若类型**根本不在协议里**（脏帧 / 版本不匹配）→ 计入 errors，
        // 否则 UI 的「错误」计数永远是 0，等于没有。
        if (!(Object.values(EventType) as string[]).includes(String(ev.type))) {
          this.store.bumpCounter('errors');
        }
        break;
      }
    }

    this.store.appendLog({
      t: ev.timestamp ?? Date.now(),
      kind: 'event',
      text: ev.type,
      detail: describeEvent(ev),
    });
  }

  // ------------------------------------------------------------- 内部
  private setState(v: VoiceState, source: 'event' | 'snapshot'): void {
    this.lastStateEventAt = Date.now();
    // 状态机是**权威**：任何 state.* 迁移都终止「插话余韵」瞬态，
    // 否则 600ms 内的迁移会被 interrupted 挡住（真实缺陷，已修）。
    this.cancelInterruptTransient();
    this.activity = null;
    this.store.patch({ voiceState: v, voiceStateSource: source });
    this.sync();
  }

  private cancelInterruptTransient(): void {
    if (this.interruptTimer !== null) {
      window.clearTimeout(this.interruptTimer);
      this.interruptTimer = null;
    }
  }

  private speaking(on: boolean): void {
    if (this.store.getState().speaking !== on) this.store.patch({ speaking: on });
    this.sync();
  }

  private setActivity(a: Live2dState | null): void {
    this.activity = a;
    this.sync();
  }

  private clearActivity(): void {
    this.activity = null;
    this.sync();
  }

  /** activity 优先于 ambient —— 唯一的 live2dState 推导处。 */
  private sync(): void {
    const target: Live2dState = this.activity ?? this.ambient;
    if (this.store.getState().live2dState !== target) {
      this.store.patch({ live2dState: target });
    }
  }

  /** 诊断：最近一次事件级三态距今 ms（-1 表示从未收到） */
  stateFreshness(): number {
    return this.lastStateEventAt === 0 ? -1 : Date.now() - this.lastStateEventAt;
  }
}
