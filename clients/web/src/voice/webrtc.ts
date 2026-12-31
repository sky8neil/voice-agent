/**
 * 对话 WebRTC —— 8090 作为唯一日常说话端。
 *
 * 与现网 e2e（tools/live2d_tts_e2e.py）同一条协议：
 *   getUserMedia(audio) → RTCPeerConnection.addTrack → POST /api/offer → 远端 bot 音轨
 *
 * 边界：
 *   · 只打 Core 的公开 /api/offer，不碰 ASR/TTS/KWS 内部端口
 *   · 麦克风失败必须把原因交给 UI，禁止静默重试
 */
export type TalkState = 'idle' | 'connecting' | 'connected' | 'failed' | 'closed';

export interface TalkStatus {
  state: TalkState;
  micEnabled: boolean;
  speakerEnabled: boolean;
  lipMode: 'none' | 'stream';
  error: string | null;
  insecureHint: boolean;
}

type StatusHandler = (s: TalkStatus) => void;
type BotStreamHandler = (stream: MediaStream | null) => void;
type MicStreamHandler = (stream: MediaStream | null) => void;

const LS_AUTO = 'skyvoice.autoConnect';

export function isSecureContextForMic(): boolean {
  if (typeof window === 'undefined') return false;
  if (window.isSecureContext) return true;
  const h = location.hostname;
  return h === 'localhost' || h === '127.0.0.1' || h === '[::1]';
}

export function loadAutoConnectPref(): boolean {
  try {
    return localStorage.getItem(LS_AUTO) === '1';
  } catch {
    return false;
  }
}

export function saveAutoConnectPref(on: boolean): void {
  try {
    localStorage.setItem(LS_AUTO, on ? '1' : '0');
  } catch {
    /* ignore quota / private mode */
  }
}

function offerUrl(): string {
  const q = new URLSearchParams(location.search).get('offer');
  if (q) return q;
  return `${location.protocol}//${location.hostname}:8000/api/offer`;
}

function insecureHintText(): string {
  return '麦克风需要安全上下文。请用本机 http://127.0.0.1:8090 ，或把该源加入 chrome://flags/#unsafely-treat-insecure-origin-as-secure。不要静默重试。';
}

export class TalkSession {
  private pc: RTCPeerConnection | null = null;
  private localStream: MediaStream | null = null;
  private audioEl: HTMLAudioElement | null = null;
  private status: TalkStatus = {
    state: 'idle',
    micEnabled: true,
    speakerEnabled: true,
    lipMode: 'none',
    error: null,
    insecureHint: false,
  };
  private onStatusH: StatusHandler[] = [];
  private onBotH: BotStreamHandler[] = [];
  private onMicH: MicStreamHandler[] = [];

  onStatus(fn: StatusHandler): void { this.onStatusH.push(fn); }
  onBotStream(fn: BotStreamHandler): void { this.onBotH.push(fn); }
  onMicStream(fn: MicStreamHandler): void { this.onMicH.push(fn); }
  getStatus(): TalkStatus { return this.status; }

  bindAudioElement(el: HTMLAudioElement | null): void {
    this.audioEl = el;
  }

  async connect(): Promise<void> {
    if (this.status.state === 'connecting' || this.status.state === 'connected') return;
    this.patch({ state: 'connecting', error: null, insecureHint: false, lipMode: 'none' });

    if (!navigator.mediaDevices?.getUserMedia) {
      this.fail('当前浏览器不支持麦克风。', !isSecureContextForMic());
      return;
    }
    if (!isSecureContextForMic()) {
      this.fail(insecureHintText(), true);
      return;
    }

    let mic: MediaStream;
    try {
      mic = await navigator.mediaDevices.getUserMedia({
        // P0: 关 AGC。Chrome 安静时会把增益拧满，键盘/鼠标脉冲被放大。
        // 回声消除和外放抗啸叫仍开；噪声抑制先留着。
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: false },
        video: false,
      });
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      const insecure = /secure|NotAllowedError|Permission|getUserMedia/i.test(msg) && !isSecureContextForMic();
      this.fail(
        insecure ? insecureHintText() : `麦克风授权失败：${msg}。请允许麦克风后点「连接」。`,
        insecure || !isSecureContextForMic(),
      );
      return;
    }

    this.localStream = mic;
    this.onMicH.forEach((h) => h(mic));
    const pc = new RTCPeerConnection({ iceServers: [] });
    this.pc = pc;
    for (const t of mic.getAudioTracks()) {
      t.enabled = this.status.micEnabled;
      pc.addTrack(t, mic);
    }

    pc.ontrack = (ev) => {
      const stream = ev.streams[0] ?? new MediaStream([ev.track]);
      if (ev.track.kind !== 'audio') return;
      if (this.audioEl) {
        this.audioEl.srcObject = stream;
        this.audioEl.muted = !this.status.speakerEnabled;
        void this.audioEl.play().catch(() => { /* autoplay may need gesture; connect is a gesture */ });
      }
      this.patch({ lipMode: 'stream' });
      this.onBotH.forEach((h) => h(stream));
      const drop = () => {
        if (this.status.lipMode !== 'stream') return;
        this.patch({ lipMode: 'none' });
        this.onBotH.forEach((h) => h(null));
      };
      ev.track.addEventListener('ended', drop);
    };

    pc.onconnectionstatechange = () => {
      const st = pc.connectionState;
      if (st === 'failed' || st === 'disconnected' || st === 'closed') {
        if (this.status.lipMode === 'stream') {
          this.patch({ lipMode: 'none' });
          this.onBotH.forEach((h) => h(null));
        }
        if (st === 'failed' || st === 'disconnected') {
          if (this.status.state === 'connected') {
            this.fail('通话链路断开，请再点「连接」。', false);
          }
        }
      }
    };

    try {
      const offer = await pc.createOffer({ offerToReceiveAudio: true, offerToReceiveVideo: false });
      await pc.setLocalDescription(offer);
      await waitIceComplete(pc);
      const body = {
        sdp: pc.localDescription?.sdp,
        type: pc.localDescription?.type,
      };
      const res = await fetch(offerUrl(), {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const txt = await res.text().catch(() => '');
        throw new Error(`offer HTTP ${res.status} ${txt.slice(0, 180)}`);
      }
      const ans = await res.json() as { sdp: string; type: RTCSdpType };
      await pc.setRemoteDescription({ sdp: ans.sdp, type: ans.type });
      this.patch({ state: 'connected', error: null });
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      this.fail(`连接通话失败：${msg}`, false);
    }
  }

  async disconnect(): Promise<void> {
    this.teardown();
    this.patch({ state: 'closed', lipMode: 'none', error: null, insecureHint: false });
    this.onBotH.forEach((h) => h(null));
    this.onMicH.forEach((h) => h(null));
  }

  setMicEnabled(on: boolean): void {
    this.patch({ micEnabled: on });
    this.localStream?.getAudioTracks().forEach((t) => { t.enabled = on; });
  }

  setSpeakerEnabled(on: boolean): void {
    this.patch({ speakerEnabled: on });
    if (this.audioEl) this.audioEl.muted = !on;
  }

  private fail(error: string, insecureHint: boolean): void {
    this.teardown();
    this.patch({ state: 'failed', error, insecureHint, lipMode: 'none' });
    this.onBotH.forEach((h) => h(null));
    this.onMicH.forEach((h) => h(null));
  }

  private teardown(): void {
    try { this.pc?.close(); } catch { /* ignore */ }
    this.pc = null;
    this.localStream?.getTracks().forEach((t) => t.stop());
    this.localStream = null;
    if (this.audioEl) {
      this.audioEl.pause();
      this.audioEl.srcObject = null;
    }
  }

  private patch(p: Partial<TalkStatus>): void {
    this.status = { ...this.status, ...p };
    this.onStatusH.forEach((h) => h(this.status));
  }
}

function waitIceComplete(pc: RTCPeerConnection, timeoutMs = 2500): Promise<void> {
  if (pc.iceGatheringState === 'complete') return Promise.resolve();
  return new Promise((resolve) => {
    const t = window.setTimeout(() => {
      pc.removeEventListener('icegatheringstatechange', onChange);
      resolve();
    }, timeoutMs);
    const onChange = () => {
      if (pc.iceGatheringState === 'complete') {
        window.clearTimeout(t);
        pc.removeEventListener('icegatheringstatechange', onChange);
        resolve();
      }
    };
    pc.addEventListener('icegatheringstatechange', onChange);
  });
}
