/**
 * Live2D 控制器 —— 把 store 里的 live2dState + 本地嘴型包络，落到角色身上。
 *
 * 生命周期铁律:
 *   · 加载失败/超时/@禁 用 → 自动降级为 Canvas 角色，**绝不影响聊天链路**
 *   · 只读 store，不反向写入任何状态
 *   · 不接触 ASR/TTS/KWS/GPU/session 逻辑
 */
import type { UiStore, Live2dState } from '../ui/store';
import { specFor } from './motions';
import { LipSync } from './lip_sync';
import { CanvasAvatarAdapter, Live2DAdapter, type AvatarAdapter } from './adapter';

export interface Live2DStatus {
  kind: 'live2d' | 'canvas' | 'off';
  reason?: string;
  modelUrl?: string;
}

export interface Live2DControllerOptions {
  /** 在哪个 canvas 上用 WebGL 渲染 Live2D */
  glCanvas: HTMLCanvasElement;
  /** 降级角色的 canvas（2D） */
  fallbackCanvas: HTMLCanvasElement;
  modelUrl?: string;
  /** 手动禁用（?live2d=0）—— 验证「Live2D 模块禁用后聊天正常」 */
  disabled?: boolean;
  onStatus?: (s: Live2DStatus) => void;
}

const DEFAULT_MODEL = 'models/haru/haru_greeter_t03.model3.json';
const LOAD_TIMEOUT_MS = 12000;
/** 打断后多久内的停嘴仍归因于「打断」（覆盖 interrupted 与其后的 tts.speaking(stop) 到达间隔） */
const INTERRUPT_REASON_MS = 1200;
/** 普通停嘴的定因窗口：窗口内没有打断事件即判 completed（只影响日志时刻，不影响嘴型） */
const STOP_REASON_WINDOW_MS = 250;

/** 我们对 pixi-live2d-display 的**最小**结构要求（只声明用到的部分）。 */
interface L2DModelLike {
  x: number;
  y: number;
  scale: { set(x: number, y?: number): void };
  anchor?: { set(x: number, y?: number): void };
  motion(group: string, index?: number, priority?: number): Promise<boolean>;
  expression(name?: string): Promise<boolean>;
  internalModel?: {
    width?: number;
    height?: number;
    coreModel?: {
      setParameterValueById?(id: string, v: number): void;
      addParameterValueById?(id: string, v: number): void;
    };
    motionManager?: { definitions?: Record<string, unknown> };
    expressionManager?: { definitions?: unknown[] };
  };
  destroy(options?: unknown): void;
}

export class Live2DController {
  private adapter: AvatarAdapter | null = null;
  private lip = new LipSync();
  private raf: number | null = null;
  private lastT = 0;
  private unsub: (() => void) | null = null;
  private lastState: Live2dState | null = null;
  private status: Live2DStatus = { kind: 'off' };
  /** 上一次「后端正在说话」的布尔，用于 tts_start/tts_stop 边沿日志 */
  private speakingOn = false;
  /** 停嘴已发生、但原因（completed/interrupted）尚未定：见 flushStop */
  private stopPending = false;
  private stopTimer: number | null = null;

  constructor(private readonly store: UiStore, private readonly opts: Live2DControllerOptions) {}

  async start(): Promise<void> {
    if (this.opts.disabled) {
      this.setStatus({ kind: 'off', reason: 'disabled by ?live2d=0' });
      this.hide(this.opts.glCanvas);
      this.show(this.opts.fallbackCanvas);
      this.drawOffNotice();
      return;
    }

    const url = this.opts.modelUrl ?? DEFAULT_MODEL;
    try {
      await this.loadLive2D(url);
      this.setStatus({ kind: 'live2d', modelUrl: url });
    } catch (e) {
      const reason = e instanceof Error ? e.message : String(e);
      console.warn('[live2d] 加载失败，降级为 Canvas 角色:', reason);
      this.setStatus({ kind: 'canvas', reason, modelUrl: url });
      this.loadCanvasFallback(reason);
    }

    this.bindStore();
    this.startLoop();
  }

  stop(): void {
    if (this.raf !== null) cancelAnimationFrame(this.raf);
    this.raf = null;
    this.unsub?.();
    this.unsub = null;
    this.adapter?.destroy();
    this.adapter = null;
  }

  /** 运行时开关（面板上的复选框） */
  setEnabled(on: boolean): void {
    this.store.patch({ live2dEnabled: on });
    const showGl = on && this.status.kind === 'live2d';
    if (on) {
      this.show(this.opts.glCanvas);
      this.show(this.opts.fallbackCanvas);
      if (showGl) this.hide(this.opts.fallbackCanvas);
    } else {
      this.hide(this.opts.glCanvas);
      this.hide(this.opts.fallbackCanvas);
      this.lip.closeNow();
    }
  }

  get currentStatus(): Live2DStatus { return this.status; }
  /** 供验收脚本读取：当前嘴张开量 */
  get mouthValue(): number { return this.lip.value; }
  get lipSyncMode(): string { return this.lip.mode; }
  get lipSourceType(): string | null { return this.lip.sourceType; }
  get lipLastRms(): number { return this.lip.lastRms; }
  get audioContextState(): string { return this.lip.audioContextState; }

  /** 挂载 <audio>/<video> 元素音频源（element） */
  attachAudioElement(el: HTMLMediaElement): void { this.lip.attachAudioElement(el); void this.lip.resume(); }
  /** 挂载 MediaStream 音频源（stream / displayMedia） */
  attachStream(stream: MediaStream, sourceType: 'stream' | 'displayMedia' = 'stream'): void {
    this.lip.attachStream(stream, sourceType); void this.lip.resume();
  }
  /** 拆掉音频源，闭嘴（no-audio-source） */
  detachStream(): void { this.lip.detachAudio(); }
  /**
   * 供验收脚本读取：嘴型遥测。applyCount = SDK 钩子每帧写入次数（0 说明钩子没生效），
   * readback = 写入后从模型回读的 ParamMouthOpenY（-1 = 该模型没这个参数）。
   */
  get lipTelemetry(): { mode: string; sourceType: string | null; mouth: number; applyCount: number; lastApplied: number; readback: number; rms: number; paramId: string } {
    const a = this.adapter as unknown as
      | { applyCount?: number; lastAppliedMouth?: number; paramReadback?: number; mouthParamId?: string }
      | null;
    return {
      mode: this.lip.mode,
      sourceType: this.lip.sourceType,
      mouth: this.lip.value,
      applyCount: a?.applyCount ?? -1,
      lastApplied: a?.lastAppliedMouth ?? -1,
      readback: a?.paramReadback ?? -1,
      rms: this.lip.lastRms,
      paramId: a?.mouthParamId ?? '-',
    };
  }

  // ------------------------------------------------------------------ 加载
  private async loadLive2D(url: string): Promise<void> {
    const core = (window as unknown as { Live2DCubismCore?: unknown }).Live2DCubismCore;
    if (!core) throw new Error('Live2DCubismCore 未加载（vendor/live2dcubismcore.min.js 缺失）');

    const PIXI = await import('pixi.js');
    // pixi-live2d-display 需要全局 PIXI
    (window as unknown as { PIXI: unknown }).PIXI = PIXI;
    const l2d = await import('pixi-live2d-display/cubism4');

    const app = new PIXI.Application({
      view: this.opts.glCanvas,
      backgroundAlpha: 0,
      antialias: true,
      autoStart: false,
      resizeTo: this.opts.glCanvas.parentElement as HTMLElement,
    });

    const model = (await withTimeout(
      l2d.Live2DModel.from(url, { autoInteract: false } as never),
      LOAD_TIMEOUT_MS,
      `模型加载超时(>${LOAD_TIMEOUT_MS}ms)`,
    )) as unknown as L2DModelLike;

    app.stage.addChild(model as never);
    // Cubism 模型的 internalModel.width/height 是**模型坐标单位**（标准画布通常高 ≈ 2）。
    // 头顶贴在顶栏下方 50px；放大到只显示到小腿（脚底允许出画）。缩放后仍水平居中。
    const HEADER_GAP_PX = 50;
    const CALF_CROP = 0.12; // 模型高度底部约 12%（鞋+脚踝）裁出画外
    const fit = () => {
      const host = this.opts.glCanvas.parentElement as HTMLElement;
      const w = host.clientWidth || 420;
      const h = host.clientHeight || 420;
      const im = model.internalModel as { width?: number; height?: number } | undefined;
      const mw = Math.max(0.001, im?.width ?? 2);
      const mh = Math.max(0.001, im?.height ?? 2);
      const visibleFrac = 1 - CALF_CROP;
      const availH = Math.max(1, h - HEADER_GAP_PX);
      const scaleH = availH / (mh * visibleFrac);
      const side = document.querySelector('.side') as HTMLElement | null;
      const sideW = side && getComputedStyle(side).display !== 'none'
        ? Math.min(w * 0.45, side.getBoundingClientRect().width + 18)
        : 0;
      const visW = Math.max(1, w - sideW);
      const scaleW = (visW * 0.92) / mw;
      const scale = Math.min(scaleW, scaleH);
      model.scale.set(scale);
      model.anchor?.set(0.5, 0.5);
      model.x = visW / 2;
      // 锚点在模型中心：头顶 = y - scale*mh/2，令其 = HEADER_GAP_PX
      model.y = HEADER_GAP_PX + (scale * mh) / 2;
    };
    fit();
    window.addEventListener('resize', fit);

    const motions = Object.keys(model.internalModel?.motionManager?.definitions ?? {});
    // 表情名必须从模型定义里读真实值（haru 是 f00..f07），不能臆造
    const defs = model.internalModel?.expressionManager?.definitions as
      | ({ Name?: string } | undefined)[]
      | undefined;
    const exprNames: string[] = Array.isArray(defs)
      ? defs.map((d, i) => d?.Name ?? `expr_${i}`).filter((n): n is string => typeof n === 'string')
      : [];
    console.info(
      `[live2d] 模型动作组=[${motions.join(',')}] 表情=[${exprNames.join(',')}]`,
    );

    this.adapter = new Live2DAdapter(
      app as unknown as { destroy(r?: boolean, o?: unknown): void },
      model,
      motions,
      exprNames,
    );
    this.show(this.opts.glCanvas);
    this.hide(this.opts.fallbackCanvas);
    // pixi 的 autostart 关掉，由我们自己的 rAF 驱动，保证与嘴型同帧
    this.appRef = app as unknown as { render(): void; ticker?: { stop(): void } };
    this.appRef.ticker?.stop();
  }

  private appRef: { render(): void; ticker?: { stop(): void } } | null = null;

  private loadCanvasFallback(reason: string): void {
    this.hide(this.opts.glCanvas);
    this.show(this.opts.fallbackCanvas);
    const ctx = this.opts.fallbackCanvas.getContext('2d');
    if (!ctx) {
      console.warn('[live2d] 连 2D context 都拿不到，仅显示提示');
      return;
    }
    this.adapter = new CanvasAvatarAdapter(ctx);
    const el = document.getElementById('live2d-note');
    if (el) el.textContent = `Live2D 降级中：${reason.slice(0, 90)}（聊天不受影响）`;
  }

  private drawOffNotice(): void {
    const el = document.getElementById('live2d-note');
    if (el) el.textContent = 'Live2D 已被手动禁用（?live2d=0）—— 聊天链路应完全正常';
  }

  // ------------------------------------------------------------------ 订阅
  private bindStore(): void {
    this.unsub = this.store.subscribe((s) => {
      if (!s.live2dEnabled) return;
      if (s.live2dState !== this.lastState) {
        this.lastState = s.live2dState;
        const spec = specFor(s.live2dState);
        this.adapter?.playMotion(spec);
        this.adapter?.setExpression(spec.expression);
        this.adapter?.setAmbient(spec.idleIntensity);
      }
      // 插话：**同步**闭嘴（不等下一帧）
      if (s.live2dState === 'interrupted') {
        this.lip.closeNow();
        this.noteInterrupt();
      }
      // 后端 TTS speaking 只用于日志边沿；嘴型由真实音轨 RMS 驱动，无音轨则闭嘴
      const on = s.speaking && s.live2dState === 'speaking';
      this.lip.setSpeaking(on);
      this.noteSpeaking(on);
    });
  }

  /**
   * [LIVE2D] tts_start / tts_stop 日志（用户要求的三条）。
   *
   * 停嘴原因不能用「微任务里看状态」判定：真实浏览器里打断事件会先触发
   * speaking=false，紧随其后的 live2dState='interrupted' 可能晚于微任务，
   * 于是插话被误报成 completed（实测复现）。
   * 改为**原因驱动**：
   *   · 打断事件到达时（live2dState → interrupted）立即定因为 interrupted；
   *   · 普通停嘴挂起一个短窗口（STOP_REASON_WINDOW_MS），窗口内没有打断即 completed。
   * 两者互斥（先到者定因并清挂起），因此绝不重复、绝不误判。
   */
  private noteSpeaking(on: boolean): void {
    if (on === this.speakingOn) return;
    this.speakingOn = on;
    if (on) {
      this.clearStopPending();
      console.info('[LIVE2D] tts_start');
      return;
    }
    this.stopPending = true;
    if (this.stopTimer !== null) window.clearTimeout(this.stopTimer);
    this.stopTimer = window.setTimeout(
      () => this.flushStop('timeout'),
      STOP_REASON_WINDOW_MS,
    );
  }

  /** 打断事件已到达（store 的 live2dState 变为 interrupted）。 */
  private noteInterrupt(): void {
    if (this.stopPending) this.flushStop('interrupt');
  }

  /** 输出一次 tts_stop，并清掉挂起状态（保证每轮只输出一条）。 */
  private flushStop(cause: 'interrupt' | 'timeout'): void {
    if (!this.stopPending) return;
    this.stopPending = false;
    if (this.stopTimer !== null) {
      window.clearTimeout(this.stopTimer);
      this.stopTimer = null;
    }
    const s = this.store.getState();
    const recentInterrupt =
      s.lastInterruptAt !== null && Date.now() - s.lastInterruptAt <= INTERRUPT_REASON_MS;
    const interrupted =
      cause === 'interrupt' || s.live2dState === 'interrupted' || recentInterrupt;
    console.info(`[LIVE2D] tts_stop reason=${interrupted ? 'interrupted' : 'completed'}`);
  }

  private clearStopPending(): void {
    this.stopPending = false;
    if (this.stopTimer !== null) {
      window.clearTimeout(this.stopTimer);
      this.stopTimer = null;
    }
  }

  // ------------------------------------------------------------------ 循环
  private startLoop(): void {
    const frame = (t: number) => {
      this.raf = requestAnimationFrame(frame);
      const dt = this.lastT ? Math.min(64, t - this.lastT) : 16.67;
      this.lastT = t;
      if (!this.store.getState().live2dEnabled) return;

      this.lip.update(dt);
      this.adapter?.setMouthOpen(this.lip.value);
      const anyAdapter = this.adapter as unknown as { tick?: (d: number) => void };
      anyAdapter?.tick?.(dt);
      // 真实 Live2D：手动渲染一帧
      this.appRef?.render();
    };
    this.raf = requestAnimationFrame(frame);
  }

  private setStatus(s: Live2DStatus): void {
    this.status = s;
    this.opts.onStatus?.(s);
  }

  private show(c: HTMLCanvasElement): void { c.style.display = 'block'; }
  private hide(c: HTMLCanvasElement): void { c.style.display = 'none'; }
}

function withTimeout<T>(p: Promise<T>, ms: number, msg: string): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = window.setTimeout(() => reject(new Error(msg)), ms);
    p.then(
      (v) => { window.clearTimeout(timer); resolve(v); },
      (e) => { window.clearTimeout(timer); reject(e instanceof Error ? e : new Error(String(e))); },
    );
  });
}
