/**
 * Web UI 入口 —— 装配 SDK / Adapter / Store / Live2D / 对话 WebRTC，并渲染。
 *
 * 数据流向（单向）:
 *   Gateway WS → voice/* → ui/adapter.ts → ui/store.ts
 *        → ①DOM ②Live2D
 *   TalkSession (/api/offer) → bot MediaStream → Live2D.attachStream
 */
import { GatewayClient } from './voice/gateway';
import { CommandApi } from './voice/commands';
import { SessionTracker } from './voice/session';
import { VoiceUIAdapter } from './ui/adapter';
import { UiStore, type Live2dState } from './ui/store';
import { Live2DController } from './live2d/controller';
import { LIVE2D_STATE_LABEL } from './live2d/motions';
import { EventType } from './voice/protocol';
import { AvatarView } from './avatar/AvatarView';
import { switchAvatar } from './avatar/switch';
import { VoiceBars } from './ui/voice_bars';
import {
  TalkSession,
  loadAutoConnectPref,
  saveAutoConnectPref,
  type TalkStatus,
} from './voice/webrtc';

const q = new URLSearchParams(location.search);
const GATEWAY_URL = q.get('gateway') ?? `${location.protocol}//${location.hostname}:8000/gateway/ws`;
const KIND = q.get('kind') ?? 'web';
const LIVE2D_DISABLED = q.get('live2d') === '0';
const LIVE2D_MODEL = q.get('model') ?? undefined;
const autoPref = loadAutoConnectPref();

const store = new UiStore();
const sessions = new SessionTracker();
const adapter = new VoiceUIAdapter(store, sessions);
const gw = new GatewayClient({ url: GATEWAY_URL, kind: KIND, autoStart: autoPref });
const commands = new CommandApi(gw);
const talk = new TalkSession();

gw.onLog((e) => {
  store.logFromGateway(e);
  if (e.level === 'warn' && e.msg.includes('忽略无法解析的帧')) adapter.noteFrameError();
});
gw.onState((s) => {
  adapter.applyConnState(s, { generation: gw.generation, reconnects: gw.stats.reconnects });
  store.patchConnection({ endpoint: gw.endpoint });
  if (s === 'connected') {
    store.appendLog({ t: Date.now(), kind: 'conn', text: `观察通道已连接 generation=${gw.generation}` });
    void refreshStatus('reconnect');
  }
});
gw.onHello((h) => adapter.applyHello(h));
gw.onEvent((ev) => {
  if (ev.type === EventType.SYSTEM_READY) return;
  if (ev.type === EventType.AVATAR_STATUS) {
    avatarView.applyAvatarStatus(ev.data as Record<string, unknown>);
  }
  adapter.ingest(ev);
  store.patchConnection({ endpoint: gw.endpoint });
});

async function refreshStatus(why: string): Promise<void> {
  try {
    const snap = await commands.getStatus();
    adapter.applySnapshot(snap, why === 'reconnect' ? 'reconnect' : 'get_status');
    store.appendLog({ t: Date.now(), kind: 'cmd', text: `command.get_status OK（${why}）` });
  } catch (e) {
    store.appendLog({ t: Date.now(), kind: 'error', text: `get_status 失败: ${String(e)}` });
  }
}

const glCanvas = document.getElementById('live2d-canvas') as HTMLCanvasElement;
const fbCanvas = document.getElementById('fallback-canvas') as HTMLCanvasElement;
const live2d = new Live2DController(store, {
  glCanvas,
  fallbackCanvas: fbCanvas,
  modelUrl: LIVE2D_MODEL,
  disabled: LIVE2D_DISABLED,
  onStatus: (s) => {
    store.appendLog({
      t: Date.now(),
      kind: s.kind === 'live2d' ? 'ui' : 'error',
      text: `Live2D 模式=${s.kind}${s.reason ? `（${s.reason}）` : ''}`,
    });
    render();
  },
});
void live2d.start();

const fpCanvas = document.getElementById('feather-canvas') as HTMLCanvasElement;
const avatarView = new AvatarView({
  glCanvas,
  fbCanvas,
  ftCanvas: fpCanvas,
  onLog: (text) => store.appendLog({ t: Date.now(), kind: 'ui', text }),
});
avatarView.initFromUrl();
const FT_URL = q.get('fturl');
if (FT_URL) avatarView.featherTalk.setFrameUrl(FT_URL);

const audioEl = document.getElementById('tts-audio') as HTMLAudioElement | null;
talk.bindAudioElement(audioEl);

const micBars = new VoiceBars({ barColor: '#5a7a62', idleColor: '#d1cfc5' });
const ttsBars = new VoiceBars({ barColor: '#c96442', idleColor: '#d1cfc5' });
micBars.bind(document.getElementById('vu-mic') as HTMLCanvasElement | null);
ttsBars.bind(document.getElementById('vu-tts') as HTMLCanvasElement | null);

talk.onMicStream((stream) => {
  micBars.attach(stream);
});
talk.onBotStream((stream) => {
  ttsBars.attach(stream);
  if (stream) {
    live2d.attachStream(stream, 'stream');
    store.appendLog({ t: Date.now(), kind: 'ui', text: '已接入同页 TTS 音轨 → 嘴型=真实音频' });
  } else {
    live2d.detachStream();
    store.appendLog({ t: Date.now(), kind: 'ui', text: 'TTS 音轨已断开 → 嘴型未接入' });
  }
  render();
});

let talkStatus: TalkStatus = talk.getStatus();
talk.onStatus((s) => {
  talkStatus = s;
  render();
});

const el = (id: string) => document.getElementById(id);
const fmtTime = (t: number) => new Date(t).toLocaleTimeString('zh-CN', { hour12: false });

function hermesPhase(s: ReturnType<UiStore['getState']>): string {
  if (s.live2dState === 'thinking') return '思考中';
  if (s.live2dState === 'speaking' || s.speaking) return '回复中';
  if (s.live2dState === 'listening') return '在听你说';
  if (s.live2dState === 'wake') return '已唤醒';
  if (s.assistantText.streaming) return '回复中';
  return '等待中';
}

function connLabel(s: TalkStatus): string {
  if (s.state === 'connected') return '已连接';
  if (s.state === 'connecting') return '连接中';
  if (s.state === 'failed') return '连接失败';
  return '未连接';
}

function render(): void {
  const s = store.getState();
  const set = (id: string, v: string) => { const e = el(id); if (e && e.textContent !== v) e.textContent = v; };

  set('conn-state', connLabel(talkStatus));
  const connDot = el('conn-dot');
  if (connDot) {
    connDot.className = 'dot' + (
      talkStatus.state === 'connected' ? ' on' :
      talkStatus.state === 'connecting' ? ' busy' :
      talkStatus.state === 'failed' ? ' err' : ''
    );
  }

  const vs = s.voiceState ?? '—';
  set('voice-state', vs === 'ACTIVE' ? '倾听中' : vs === 'WARM_IDLE' ? '轻待机' : vs === 'IDLE' ? '休眠' : '—');
  const vd = el('voice-dot');
  if (vd) {
    vd.className = 'dot' + (vs === 'ACTIVE' ? ' on' : vs === 'WARM_IDLE' ? ' warn' : '');
  }
  set('activity-pill', LIVE2D_STATE_LABEL[s.live2dState as Live2dState] ?? '待机');

  const phase = hermesPhase(s);
  set('ops-voice', vs === 'ACTIVE' ? '倾听中 / ACTIVE' : vs === 'WARM_IDLE' ? '轻待机 / WARM_IDLE' : vs === 'IDLE' ? '休眠 / IDLE' : '—');
  set('ops-gw', s.connection.state);
  const briefEl = el('ops-brief');
  const errN = s.counters.errors;
  const brief = talkStatus.error
    ? `错误 · ${talkStatus.error}`
    : errN > 0
      ? `${LIVE2D_STATE_LABEL[s.live2dState as Live2dState] ?? '待机'} · 错误 ${errN} · 日志 ${s.log.length}`
      : `${LIVE2D_STATE_LABEL[s.live2dState as Live2dState] ?? '待机'} · ${phase} · 日志 ${s.log.length}`;
  set('ops-brief', brief);
  if (briefEl) briefEl.classList.toggle('err', Boolean(talkStatus.error) || errN > 0);

  set('transcript-final', s.transcript.finals.slice(-2).join('\n') || '还没开始');
  set('transcript-partial', s.transcript.partial ? `… ${s.transcript.partial}` : '');
  set('hermes-phase', hermesPhase(s));
  set('assistant-stream', s.assistantText.streaming || '');
  set('assistant-final', s.assistantText.finals.slice(-2).join('\n') || '还没有回复');

  set('tts-state', s.speaking ? '正在朗读' : '未朗读');

  const lipOk = talkStatus.lipMode === 'stream' && live2d.lipSyncMode === 'audio';
  const lipTel = live2d.lipTelemetry;
  set('l2d-lipsync', lipOk ? '真实音频' : talkStatus.state === 'connected' ? '等待音轨' : '无音轨');
  set('foot-lip', lipOk ? '嘴型：真实音频' : '嘴型：无音轨');
  set('lip-mode', lipTel.mode === 'audio' ? 'audio' : 'none / no-audio-source');
  set('lip-source', lipTel.sourceType ?? '-');
  set('lip-ctx', live2d.audioContextState);
  set('lip-param', lipTel.paramId);
  set('foot-voice', `Voice ${vs}`);

  const banner = el('mic-banner');
  if (banner) {
    if (talkStatus.error) {
      banner.textContent = talkStatus.error;
      banner.classList.add('show');
    } else {
      banner.textContent = '';
      banner.classList.remove('show');
    }
  }

  const btnC = el('btn-connect') as HTMLButtonElement | null;
  const btnD = el('btn-disconnect') as HTMLButtonElement | null;
  if (btnC) btnC.disabled = talkStatus.state === 'connecting' || talkStatus.state === 'connected';
  if (btnD) btnD.disabled = talkStatus.state !== 'connected' && talkStatus.state !== 'connecting';

  // 兼容隐藏诊断字段 / check_dom_ids
  const badge = el('conn-badge');
  if (badge) badge.className = `badge badge-${s.connection.state}`;
  set('conn-endpoint', s.connection.endpoint || '-');
  set('conn-rtt', s.connection.rttMs === null ? '-' : `${s.connection.rttMs} ms`);
  set('conn-gen', `第 ${s.connection.generation} 代 / 重连 ${s.connection.reconnects} 次`);
  set('conn-client', s.session.clientId ?? '-');
  const vsBadge = el('voice-badge');
  if (vsBadge) vsBadge.className = `badge vs-${(s.voiceState ?? 'none').toLowerCase()}`;
  set('voice-source', s.voiceStateSource === 'event' ? '事件校准' : s.voiceStateSource === 'snapshot' ? '快照兜底（粗粒度）' : '未同步');
  set('session-id', s.session.sessionId ?? '(无活动 session)');
  set('avatar-backend', avatarView.current);
  set('session-count', String(s.session.observedSessions));
  set('l2d-state', `${s.live2dState} / ${LIVE2D_STATE_LABEL[s.live2dState as Live2dState] ?? ''}`);
  set('l2d-mode', `${live2d.currentStatus.kind}${live2d.currentStatus.kind === 'live2d' ? '' : '（降级）'}`);
  set('l2d-mouth', `${(live2d.mouthValue * 100).toFixed(0)}%`);
  set('speaking', s.speaking ? 'SPEAKING' : 'silent');
  const sp = el('speaking-dot');
  if (sp) sp.className = s.speaking ? 'dot on' : 'dot';
  avatarView.featherTalk.setSpeaking(s.speaking);
  set('c-events', String(s.counters.events));
  set('c-errors', String(s.counters.errors));
  set('c-reconnects', String(s.counters.reconnects));
  set('c-observers', String(s.counters.observers));

  const logEl = el('log');
  if (logEl) {
    const rows = s.log.slice(-60).reverse();
    logEl.innerHTML = rows
      .map((r) => {
        const cls = r.kind === 'error' ? 'lg lg-err' : r.kind === 'event' ? 'lg lg-ev' : r.kind === 'conn' ? 'lg lg-conn' : 'lg';
        return `<div class="${cls}"><span class="lg-t">${fmtTime(r.t)}</span>` +
          `<span class="lg-k">${r.kind}</span><span>${esc(r.text)}</span>` +
          (r.detail ? `<span class="lg-d">${esc(r.detail)}</span>` : '') +
          `</div>`;
      })
      .join('');
  }
}

function esc(s: string): string {
  return s.replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c] as string));
}

store.subscribe(render);
render();

async function doConnect(): Promise<void> {
  if (gw.connectionState !== 'connected' && gw.connectionState !== 'connecting') {
    gw.reconnectNow();
  }
  await talk.connect();
}

async function doDisconnect(): Promise<void> {
  await talk.disconnect();
  gw.close();
}

el('btn-connect')?.addEventListener('click', () => { void doConnect(); });
el('btn-disconnect')?.addEventListener('click', () => { void doDisconnect(); });
el('btn-reconnect')?.addEventListener('click', () => {
  store.appendLog({ t: Date.now(), kind: 'conn', text: '手动重连观察通道' });
  gw.reconnectNow();
});

async function doAvatarSwitch(backend: 'live2d' | 'feathertalk'): Promise<void> {
  store.appendLog({ t: Date.now(), kind: 'ui', text: `请求切换数字人 → ${backend}` });
  try {
    const body = backend === 'feathertalk'
      ? { backend: 'feathertalk' as const, avatar_id: 'lang' }
      : { backend: 'live2d' as const, avatar_id: 'live2d_haru' };
    const r = await switchAvatar(body);
    if (!r.ok) {
      store.appendLog({
        t: Date.now(),
        kind: 'error',
        text: `切换失败，留在 ${avatarView.current}`,
        detail: r.error || 'unknown',
      });
      return;
    }
    const cur = (r.current || {}) as {
      backend?: string;
      capabilities?: { video?: string; video_port?: number };
      video_port?: number;
      avatar_id?: string;
      state?: string;
      available?: boolean;
      display_name?: string;
    };
    const next = cur.backend === 'feathertalk' || backend === 'feathertalk' ? 'feathertalk' : 'live2d';
    avatarView.select(next, '用户切换');
    // 没连网关时没有 avatar.status。切到数字人必须立刻声明 mjpeg，否则永远 idle 占位。
    if (next === 'feathertalk') {
      avatarView.applyAvatarStatus({
        ...cur,
        backend: 'feathertalk',
        capabilities: { video: 'mjpeg', ...(cur.capabilities?.video_port ?? cur.video_port ? { video_port: cur.capabilities?.video_port ?? cur.video_port } : {}) },
        avatar_id: cur.avatar_id || 'lang',
        available: cur.available !== false,
        state: cur.state || 'idle',
      });
    } else if (r.current) {
      avatarView.applyAvatarStatus(cur);
    }
    store.appendLog({ t: Date.now(), kind: 'ui', text: `已切换 → ${avatarView.current}` });
  } catch (e) {
    store.appendLog({ t: Date.now(), kind: 'error', text: `切换异常: ${String(e)}` });
  }
  render();
}
el('btn-avatar-live2d')?.addEventListener('click', () => { void doAvatarSwitch('live2d'); });
el('btn-avatar-ft')?.addEventListener('click', () => { void doAvatarSwitch('feathertalk'); });

const chkAuto = el('chk-auto') as HTMLInputElement | null;
if (chkAuto) {
  chkAuto.checked = autoPref;
  chkAuto.addEventListener('change', () => {
    saveAutoConnectPref(chkAuto.checked);
    store.appendLog({ t: Date.now(), kind: 'ui', text: `自动连接 ${chkAuto.checked ? '开' : '关'}` });
  });
}

const chkMic = el('chk-mic') as HTMLInputElement | null;
if (chkMic) chkMic.addEventListener('change', () => talk.setMicEnabled(chkMic.checked));
const chkSpk = el('chk-spk') as HTMLInputElement | null;
if (chkSpk) chkSpk.addEventListener('change', () => talk.setSpeakerEnabled(chkSpk.checked));

const chk = el('chk-live2d') as HTMLInputElement | null;
if (chk) {
  chk.checked = !LIVE2D_DISABLED;
  chk.addEventListener('change', () => live2d.setEnabled(chk.checked));
}

const opsPanel = el('ops-panel') as HTMLDetailsElement | null;
if (opsPanel) {
  try {
    opsPanel.open = localStorage.getItem('skyvoice.opsOpen') === '1';
  } catch { /* ignore */ }
  opsPanel.addEventListener('toggle', () => {
    try { localStorage.setItem('skyvoice.opsOpen', opsPanel.open ? '1' : '0'); } catch { /* ignore */ }
  });
}

if (autoPref) {
  void doConnect();
}

(window as unknown as { __voice: unknown }).__voice = {
  store,
  gateway: gw,
  commands,
  live2d,
  adapter,
  sessions,
  talk,
  snapshot: () => ({
    ...store.snapshotForAssert(),
    talk: talk.getStatus(),
    lip: live2d.lipTelemetry,
  }),
  log: () => store.getState().log.map((r) => `${fmtTime(r.t)} ${r.kind.padEnd(5)} ${r.text}${r.detail ? ' | ' + r.detail : ''}`),
  tryReserved: (cmd: string) => {
    try {
      void commands.call(cmd);
      return { blocked: false };
    } catch (e) {
      return { blocked: true, error: String(e) };
    }
  },
};
