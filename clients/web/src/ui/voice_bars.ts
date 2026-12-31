/**
 * 音量条动画 —— 对齐 8000 页 Pipecat VoiceVisualizer 的行为：
 * 对 MediaStream 做 AnalyserNode 频段能量，画成随音量起伏的圆头竖条。
 * 不碰 Gateway / ASR / TTS 内部端口。
 */
export interface VoiceBarsOptions {
  barCount?: number;
  barColor?: string;
  idleColor?: string;
}

interface Band {
  startFreq: number;
  endFreq: number;
  smooth: number;
}

export class VoiceBars {
  private canvas: HTMLCanvasElement | null = null;
  private ctx: CanvasRenderingContext2D | null = null;
  private audioCtx: AudioContext | null = null;
  private analyser: AnalyserNode | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  private freq: Uint8Array<ArrayBuffer> | null = null;
  private bands: Band[] = [];
  private raf = 0;
  private barCount: number;
  private barColor: string;
  private idleColor: string;

  constructor(opts: VoiceBarsOptions = {}) {
    this.barCount = opts.barCount ?? 7;
    this.barColor = opts.barColor ?? '#6b8cae';
    this.idleColor = opts.idleColor ?? '#d9d0c2';
  }

  bind(canvas: HTMLCanvasElement | null): void {
    this.canvas = canvas;
    this.ctx = canvas?.getContext('2d') ?? null;
    this.layout();
    this.ensureLoop();
  }

  attach(stream: MediaStream | null): void {
    this.detachGraph();
    if (!stream || stream.getAudioTracks().length === 0) {
      this.bands.forEach((b) => { b.smooth = 0; });
      return;
    }
    try {
      const Ctor = window.AudioContext ?? (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
      if (!Ctor) return;
      this.audioCtx = this.audioCtx ?? new Ctor();
      void this.audioCtx.resume().catch(() => { /* gesture already happened on Connect */ });
      this.analyser = this.audioCtx.createAnalyser();
      this.analyser.fftSize = 1024;
      this.analyser.smoothingTimeConstant = 0.55;
      this.source = this.audioCtx.createMediaStreamSource(stream);
      this.source.connect(this.analyser);
      this.freq = new Uint8Array(new ArrayBuffer(this.analyser.frequencyBinCount));
      this.bands = makeBands(this.barCount);
    } catch {
      this.detachGraph();
    }
  }

  detach(): void {
    this.attach(null);
  }

  destroy(): void {
    if (this.raf) cancelAnimationFrame(this.raf);
    this.raf = 0;
    this.detachGraph();
    try { void this.audioCtx?.close(); } catch { /* ignore */ }
    this.audioCtx = null;
  }

  private detachGraph(): void {
    try { this.source?.disconnect(); } catch { /* ignore */ }
    this.source = null;
    this.analyser = null;
    this.freq = null;
  }

  private layout(): void {
    const c = this.canvas;
    if (!c) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = Math.max(80, c.clientWidth || 220);
    const h = Math.max(36, c.clientHeight || 48);
    c.width = Math.round(w * dpr);
    c.height = Math.round(h * dpr);
  }

  private ensureLoop(): void {
    if (this.raf) return;
    const tick = () => {
      this.raf = requestAnimationFrame(tick);
      this.draw();
    };
    this.raf = requestAnimationFrame(tick);
  }

  private draw(): void {
    const c = this.canvas;
    const g = this.ctx;
    if (!c || !g) return;
    if (c.width !== Math.round((c.clientWidth || 220) * Math.min(2, window.devicePixelRatio || 1))) {
      this.layout();
    }
    const w = c.width;
    const h = c.height;
    g.clearRect(0, 0, w, h);

    const n = this.barCount;
    const gap = Math.max(4, w * 0.035);
    const barW = Math.max(4, (w - gap * (n + 1)) / n);
    const midY = h / 2;
    const maxH = h * 0.82;

    if (this.analyser && this.freq && this.audioCtx) {
      this.analyser.getByteFrequencyData(this.freq);
      const nyquist = this.audioCtx.sampleRate / 2;
      const binOf = (hz: number) => Math.round(hz / nyquist * (this.freq!.length - 1));
      this.bands.forEach((b) => {
        const a = binOf(b.startFreq);
        const z = Math.max(a + 1, binOf(b.endFreq));
        let sum = 0;
        for (let i = a; i < z && i < this.freq!.length; i++) sum += this.freq![i];
        const avg = sum / Math.max(1, z - a);
        if (avg < 2) b.smooth = Math.max(0, b.smooth - 18);
        else b.smooth += (avg - b.smooth) * 0.28;
      });
    } else {
      this.bands = this.bands.length ? this.bands : makeBands(n);
      this.bands.forEach((b) => { b.smooth = Math.max(0, b.smooth - 12); });
    }

    this.bands.forEach((b, i) => {
      const x = gap + i * (barW + gap) + barW / 2;
      const mag = Math.min(1, b.smooth / 180);
      const bh = Math.max(barW * 0.35, mag * maxH);
      const color = mag > 0.04 ? this.barColor : this.idleColor;
      g.beginPath();
      g.strokeStyle = color;
      g.lineWidth = barW;
      g.lineCap = 'round';
      g.moveTo(x, midY - bh / 2);
      g.lineTo(x, midY + bh / 2);
      g.stroke();
    });
  }
}

function makeBands(n: number): Band[] {
  const lo = 80;
  const hi = 7500;
  const toMel = (hz: number) => 2595 * Math.log10(1 + hz / 700);
  const fromMel = (m: number) => 700 * (10 ** (m / 2595) - 1);
  const m0 = toMel(lo);
  const m1 = toMel(hi);
  const step = (m1 - m0) / n;
  return Array.from({ length: n }, (_, i) => ({
    startFreq: fromMel(m0 + i * step),
    endFreq: fromMel(m0 + (i + 1) * step),
    smooth: 0,
  }));
}
