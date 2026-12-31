/**
 * 嘴型驱动 —— 优先用**前端实际播放的 TTS 音频**做 WebAudio 分析。
 *
 * 铁律（用户明确要求）:
 *   · 后端**不**为嘴型额外跑音频分析
 *   · 前端只分析「自己正在播放」的音频（WebAudio AnalyserNode）
 *
 * 音频源：
 *   1) stream / displayMedia —— WebRTC 收到的 TTS 轨
 *   2) element               —— <audio id="tts-audio">
 *   无真实音轨 → 闭嘴（mode=none / no-audio-source）。
 *   禁止用 tts.speaking 驱动随机音节装成「已同步」。
 *
 * 信号处理（audio 模式）:
 *   · 时域 RMS（叠加 300–3400Hz 语音带能量抑制低频噪声误驱动）
 *   · noise gate：自适应底噪（静音期 EMA），RMS < 底噪 + 6dB 视为静音 → open=0
 *   · normalize：自适应峰值（recent-max EMA）增益，避免小声张不开
 *   · smoothing：单极平滑 attack ~30ms / release ~150ms，避免抖动
 *   · barge-in：closeNow() 立即归零并挂起 muteHold，不被 release 平滑拖尾
 */

export type LipSyncMode = 'audio' | 'none';
export type AudioSourceType = 'element' | 'stream' | 'displayMedia';

export interface LipSyncOptions {
  /** 最大张口（1 = 完全张开） */
  max?: number;
  /** 起音平滑时间常数（ms），默认 30 */
  attackMs?: number;
  /** 释放平滑时间常数（ms），默认 90（150 会在停顿后拖尾） */
  releaseMs?: number;
  /** 噪声门阈值（底噪 + gateDb），默认 6dB */
  gateDb?: number;
}

export class LipSync {
  private ctx: AudioContext | null = null;
  private analyser: AnalyserNode | null = null;
  private sourceNode: AudioNode | null = null;
  /** createMediaElementSource 对同一元素只能成功一次 → 每元素缓存复用 */
  private elementSources = new WeakMap<HTMLMediaElement, MediaElementAudioSourceNode>();
  private timeBuf: Uint8Array<ArrayBuffer> | null = null;
  private freqBuf: Uint8Array<ArrayBuffer> | null = null;

  private speaking = false;
  /** barge-in 闭嘴锁：closeNow() 置位，setSpeaking(true) 清除 */
  private muteHold = false;
  private open = 0;

  // 自适应信号状态
  private noiseFloor = 0.002;   // 底噪（线性 RMS）估计：静音期慢速 EMA
  private noiseFloorInit = false;
  private peak = 0.02;          // 近期峰值估计（归一化用），慢速衰减
  private gateOpen = false;     // 噪声门迟滞状态

  private readonly attackMs: number;
  private readonly releaseMs: number;
  private readonly gateDb: number;
  private readonly max: number;

  mode: LipSyncMode = 'none';
  sourceType: AudioSourceType | null = null;

  constructor(opts: LipSyncOptions = {}) {
    this.attackMs = opts.attackMs ?? 30;
    this.releaseMs = opts.releaseMs ?? 90;
    this.gateDb = opts.gateDb ?? 6;
    this.max = opts.max ?? 1;
  }

  /** 当前嘴张开量 0..1 */
  get value(): number { return this.open; }

  // ------------------------------------------------------------- 音频源
  /** 接一个正在播放的 MediaStream（例如 WebRTC 收到的 TTS 轨）。 */
  attachStream(stream: MediaStream, sourceType: AudioSourceType = 'stream'): void {
    const ctx = this.ensureCtx();
    if (!ctx) return;
    this.teardownSource();
    try {
      this.sourceNode = ctx.createMediaStreamSource(stream);
      this.wireAnalyser(ctx, this.sourceNode);
      this.becomeAudio(sourceType);
    } catch (e) {
      console.warn('[lip_sync] attachStream 失败，闭嘴:', e);
      this.becomeNone('attach-failed');
    }
  }

  /** 接一个正在播放的 <audio>/<video> 元素（例如本地播放的 TTS 音频）。 */
  attachAudioElement(el: HTMLMediaElement): void {
    const ctx = this.ensureCtx();
    if (!ctx) return;
    // 已是同一元素的 MediaElementSource：pause/ended 不解绑、不重建，直接保持 audio 模式
    if (this.sourceType === 'element' && this.sourceNode && this.elementSources.get(el) === this.sourceNode) {
      this.becomeAudio('element');
      return;
    }
    try {
      // 切换元素/源：断开旧节点，避免音频图里堆积
      this.teardownSource();
      let node = this.elementSources.get(el);
      if (!node) {
        node = ctx.createMediaElementSource(el); // 每元素只能成功一次，缓存
        this.elementSources.set(el, node);
      }
      this.sourceNode = node;
      this.wireAnalyser(ctx, this.sourceNode);
      // 必须再连回 destination，否则用户听不到声音
      this.sourceNode.connect(ctx.destination);
      this.becomeAudio('element');
    } catch (e) {
      console.warn('[lip_sync] attachAudioElement 失败，闭嘴:', e);
      this.becomeNone('attach-failed');
    }
  }

  detachAudio(): void {
    this.teardownSource();
    this.becomeNone('detachAudio');
  }

  private becomeAudio(sourceType: AudioSourceType): void {
    const changed = this.mode !== 'audio' || this.sourceType !== sourceType;
    this.mode = 'audio';
    this.sourceType = sourceType;
    this.noiseFloorInit = false;
    this.noiseFloor = 0.002;
    this.peak = 0.02;
    this.gateOpen = false;
    if (changed) {
      console.info(`[lip_sync] mode=audio source=${sourceType} → 真实 TTS 振幅驱动嘴型`);
    }
  }

  private becomeNone(reason = 'no-audio-source'): void {
    const changed = this.mode !== 'none';
    this.mode = 'none';
    this.sourceType = null;
    this.open = 0;
    if (changed) {
      console.info(`[lip_sync] mode=none source=none reason=${reason} → 无音轨闭嘴`);
    }
  }

  private ensureCtx(): AudioContext | null {
    if (this.ctx) return this.ctx;
    try {
      const AC: typeof AudioContext =
        (window as unknown as { AudioContext: typeof AudioContext }).AudioContext ??
        (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      this.ctx = new AC();
      this.analyser = this.ctx.createAnalyser();
      this.analyser.fftSize = 512;
      this.analyser.smoothingTimeConstant = 0.5;
      // 显式用 ArrayBuffer 构造，避免 TS 5.7+ 的 Uint8Array<ArrayBufferLike> 变体不匹配
      this.timeBuf = new Uint8Array(new ArrayBuffer(this.analyser.fftSize));
      this.freqBuf = new Uint8Array(new ArrayBuffer(this.analyser.frequencyBinCount));
      return this.ctx;
    } catch (e) {
      console.warn('[lip_sync] 无法创建 AudioContext:', e);
      return null;
    }
  }

  private wireAnalyser(ctx: AudioContext, src: AudioNode): void {
    if (!this.analyser) return;
    src.connect(this.analyser);
    // 分析节点不连 destination，避免重复出声（元素自身已在播）
    void ctx;
  }

  private teardownSource(): void {
    try { this.sourceNode?.disconnect(); } catch { /* ignore */ }
    this.sourceNode = null;
  }

  // ------------------------------------------------------------- 驱动
  /** 后端 tts.speaking：audio 模式据此解除 muteHold；无音轨时保持闭嘴 */
  setSpeaking(on: boolean): void {
    if (this.speaking === on) return;
    this.speaking = on;
    if (on) {
      // 新一轮说话开始：解除 barge-in 闭嘴锁
      this.muteHold = false;
    } else {
      if (this.mode !== 'audio') this.open = 0;
    }
  }

  /** 立即闭嘴（插话时同步调用，不能等下一帧）；不被 release 平滑拖尾。 */
  closeNow(): void {
    this.open = 0;
    this.muteHold = true;
    this.speaking = false;
  }

  /**
   * 每渲染帧调用一次，推进包络。
   * @param dtMs 距上一帧的毫秒数
   */
  update(dtMs: number): void {
    if (this.muteHold) {
      // barge-in / 手动关闭：硬归零，不走 release 平滑
      this.open = 0;
      return;
    }
    const target = this.mode === 'audio' ? this.fromAudio() : 0;
    const tau = target > this.open ? this.attackMs : this.releaseMs;
    const a = 1 - Math.exp(-Math.max(0, dtMs) / tau); // 单极平滑
    this.open = this.open + (target - this.open) * a;
    if (this.open < 0.0015) this.open = 0;
  }

  /** 模式 1：真实音频 RMS + 语音带能量 + 噪声门 + 自适应归一化 */
  private fromAudio(): number {
    if (!this.analyser || !this.timeBuf || !this.freqBuf) return 0;
    this.analyser.getByteTimeDomainData(this.timeBuf);
    let sum = 0;
    for (let i = 0; i < this.timeBuf.length; i++) {
      const v = (this.timeBuf[i] - 128) / 128;
      sum += v * v;
    }
    const rms = Math.sqrt(sum / this.timeBuf.length);
    this.lastRms = rms;

    // 语音带（~300–3400Hz）能量，抑制低频噪声误驱动
    this.analyser.getByteFrequencyData(this.freqBuf);
    const nyq = (this.ctx?.sampleRate ?? 48000) / 2;
    const binHz = nyq / this.freqBuf.length;
    const lo = Math.max(0, Math.floor(300 / binHz));
    const hi = Math.min(this.freqBuf.length - 1, Math.ceil(3400 / binHz));
    let band = 0;
    for (let i = lo; i <= hi; i++) band += this.freqBuf[i];
    const bandAvg = band / Math.max(1, hi - lo + 1) / 255;

    // ---- noise gate：底噪自适应（静音期慢速 EMA, τ≈2s），阈值 底噪+6dB（≈×2），带迟滞
    const gateFactor = Math.pow(10, this.gateDb / 20);
    if (!this.gateOpen) {
      // 可能静音：更新底噪
      if (!this.noiseFloorInit) {
        this.noiseFloor = rms;
        this.noiseFloorInit = true;
      } else if (rms < this.noiseFloor) {
        this.noiseFloor += (rms - this.noiseFloor) * 0.02; // 环境变安静 → 快速下探（τ≈0.8s）
      } else {
        // 底噪之上但仍低于门限（如中途才开始捕获/稳态噪声）→ 慢速衰减，
        // 防止底噪被语音 RMS 撑高后门永远打不开（τ≈5.5s 自动恢复）
        this.noiseFloor *= 0.997;
      }
    }
    if (!this.gateOpen && rms > this.noiseFloor * gateFactor) this.gateOpen = true;
    else if (this.gateOpen && rms < this.noiseFloor * (1 + (gateFactor - 1) * 0.4)) this.gateOpen = false;

    if (!this.gateOpen) {
      this.peak = Math.max(this.peak * 0.9995, 0.01); // 静音期峰值缓慢衰减，避免增益漂死
      return 0;
    }

    // ---- normalize：自适应峰值增益（recent-max 快攻慢衰），保证小声也张得开
    this.peak = Math.max(this.peak * 0.9995, rms, 0.01);
    const normRms = Math.pow(clamp(rms / Math.max(this.peak, this.noiseFloor * 1.5), 0, 1), 0.8);

    // RMS 主导线性振幅（动态范围保真）；语音带用 byte（dB 压缩）尺度，只给极小权重
    const raw = normRms * 0.9 + bandAvg * 0.05;
    return clamp(raw, 0, this.max);
  }

  get analyserNode(): AnalyserNode | null { return this.analyser; }
  get audioContextState(): string { return this.ctx?.state ?? 'none'; }
  /** 便捷：开启 AudioContext（浏览器要求用户手势后才能 resume） */
  async resume(): Promise<void> {
    try { await this.ctx?.resume(); } catch { /* ignore */ }
  }

  /** 遥测：最近一次分析帧的原始 RMS（验收脚本用） */
  lastRms = 0;
}

function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}
