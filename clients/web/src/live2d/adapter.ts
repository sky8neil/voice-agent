/**
 * SDK 边界层 —— 唯一接触 Live2D/Pixi SDK 的文件。
 *
 * 对外只暴露 AvatarAdapter 接口（setMouthOpen / playMotion / setExpression /
 * setAmbient）。将来换 SDK（Cubism 新版、Spine、3D 角色…）只重写这个文件，
 * controller / motions / lip_sync / 业务代码一行都不用动。
 *
 * 两个实现:
 *   Live2DAdapter    —— pixi-live2d-display（真实 Live2D 模型）
 *   CanvasAvatarAdapter —— 无模型/SDK 加载失败时的降级角色（同样遵守接口）
 */
import type { MotionSpec, SemanticExpression, SemanticMotion } from './motions';
import { EXPRESSION_ALIASES, MOTION_ALIASES } from './motions';
import type { Live2dState } from '../ui/store';
import { fallbackMouthBinding, listCoreParameterIds, resolveMouthBinding, type MouthBinding } from './mouth_params';

export interface AvatarCapabilities {
  /** 是否真实 Live2D 模型 */
  model: boolean;
  motions: boolean;
  expressions: boolean;
}

export interface AvatarAdapter {
  readonly kind: 'live2d' | 'canvas';
  readonly capabilities: AvatarCapabilities;
  /** 0..1 嘴张开量 */
  setMouthOpen(v: number): void;
  playMotion(spec: MotionSpec): void;
  setExpression(name?: SemanticExpression): void;
  /** 待机强度（0..1）——用于呼吸/轻微摆动的幅度 */
  setAmbient(intensity: number): void;
  destroy(): void;
}

// ---------------------------------------------------------------------------
// 真实 Live2D
// ---------------------------------------------------------------------------
/** 只 import 类型，避免在降级路径上强依赖 SDK。 */
type PixiApp = { destroy(removeView?: boolean, options?: unknown): void };
type L2DModel = {
  x: number; y: number; scale: { set(x: number, y?: number): void };
  anchor?: { set(x: number, y?: number): void };
  motion(group: string, index?: number, priority?: number): Promise<boolean>;
  expression(name?: string): Promise<boolean>;
  internalModel?: {
    coreModel?: {
      setParameterValueById?(id: string, v: number): void;
      addParameterValueById?(id: string, v: number): void;
      getParameterValueById?(id: string): number;
      getParameterCount?: () => number;
      getParameterId?: (i: number) => string;
      parameters?: { ids?: ArrayLike<string> };
      _parameterIds?: string[];
    };
    motionManager?: { definitions?: Record<string, unknown>; expressionManager?: { definitions?: unknown[] } };
  };
  destroy(options?: unknown): void;
};

export class Live2DAdapter implements AvatarAdapter {
  readonly kind = 'live2d' as const;
  readonly capabilities: AvatarCapabilities = { model: true, motions: true, expressions: true };

  private ambient = 0.4;
  private mouth = 0;
  private ambientT = 0;
  private currentGroup: string | null = null;
  private lastExpression: string | null = null;
  /** SDK 是否支持 beforeModelUpdate 钩子（不支持则退回「即时写入」老路径） */
  private mouthHookBound = false;
  private mouthBind: MouthBinding;

  constructor(
    private readonly app: PixiApp,
    private readonly model: L2DModel,
    private readonly availableMotions: string[],
    private readonly availableExpressions: string[],
  ) {
    this.mouthBind = this.detectMouthBinding();
    this.bindMouthHook();
  }

  private detectMouthBinding(): MouthBinding {
    const core = this.model.internalModel?.coreModel;
    const ids = listCoreParameterIds(core);
    const found = resolveMouthBinding(ids);
    if (found) {
      console.info(`[live2d] mouth bind open=${found.openId} form=${found.formId ?? '-'} params=${ids.length}`);
      return found;
    }
    console.warn('[live2d] 未探测到嘴部参数，回退 ParamMouthOpenY（换模型若无此名则嘴不动）');
    return fallbackMouthBinding();
  }

  /**
   * 嘴型写入时机 —— 本阶段根因修复。
   *
   * pixi-live2d-display 每帧内部顺序（dist/cubism4.js InternalModel.update）:
   *   motionManager.update()  ← 动作**覆写**参数（含 ParamMouthOpenY）
   *   expression / eyeBlink / focus / breath / physics / pose
   *   emit('beforeModelUpdate')  ← 最后、绘制前
   *   coreModel.update()
   *
   * 旧实现是在「渲染前」写参数 → 随后被 motion 覆盖 → 嘴不动。
   * 现在挂到 beforeModelUpdate：写入的值一定进入本帧绘制，且不污染动作状态。
   */
  private bindMouthHook(): void {
    const im = this.model.internalModel as unknown as
      | { on?: (ev: string, fn: () => void) => void }
      | undefined;
    if (!im?.on) return;
    try {
      im.on('beforeModelUpdate', () => this.applyMouthAndSway());
      this.mouthHookBound = true;
    } catch {
      /* 老 SDK 无该事件 → 保持即时写入路径 */
    }
  }

  /** 在「绘制前」写入嘴型（+ 说话时轻微摆头）。由 SDK 钩子每帧调用。 */
  private applyMouthAndSway(): void {
    const core = this.model.internalModel?.coreModel;
    if (!core) return;
    try {
      if (core.setParameterValueById) {
        core.setParameterValueById(this.mouthBind.openId, this.mouth);
        if (this.mouthBind.formId) {
          core.setParameterValueById(this.mouthBind.formId, 0.5 + 0.5 * (1 - this.mouth));
        }
        this.applyCount += 1;
        this.lastAppliedMouth = this.mouth;
        const rb = core.getParameterValueById?.(this.mouthBind.openId);
        if (typeof rb === 'number') this.paramReadback = rb;
      }
      // 说话时头部轻微摆动，增强「在说话」的观感（每帧叠加，不跨帧累积）
      if (this.mouth > 0.02) {
        core.addParameterValueById?.('ParamAngleZ', Math.sin(this.ambientT / 220) * 2.5 * this.mouth);
        core.addParameterValueById?.('ParamAngleY', Math.sin(this.ambientT / 310) * 1.8 * this.mouth);
      }
    } catch { /* 模型没这个参数就静默跳过 */ }
  }

  // ---------------------------------------------------------------- 验收遥测
  // 只读计数，不参与任何渲染决策（供 /tmp 探针脚本断言用）。
  /** 钩子在多少帧里真正写入过嘴型（钩子未生效时应为 0） */
  applyCount = 0;
  /** 最近一次写入的嘴型值 */
  lastAppliedMouth = 0;
  /** 写入后从 SDK 回读到的嘴部参数（-1 = 不可回读） */
  paramReadback = -1;
  get mouthParamId(): string { return this.mouthBind.openId; }

  setMouthOpen(v: number): void {
    this.mouth = v;
    // 有钩子时由 beforeModelUpdate 每帧写入（时序正确）；无钩子才在这里即时写。
    if (!this.mouthHookBound) this.applyMouthAndSway();
  }

  playMotion(spec: MotionSpec): void {
    const group = this.resolveGroup(spec.group);
    if (!group) return;
    if (this.currentGroup === group && spec.loop) return; // 已在循环，不打断
    this.currentGroup = group;
    try {
      void this.model.motion(group, undefined, spec.transient ? 3 : 2);
    } catch { /* ignore */ }
  }

  setExpression(name?: SemanticExpression): void {
    if (!name) return;
    const resolved = this.resolveExpression(name);
    if (!resolved) return;
    if (this.lastExpression === resolved) return; // 不重复触发同一表情
    this.lastExpression = resolved;
    try { void this.model.expression(resolved); } catch { /* ignore */ }
  }

  setAmbient(intensity: number): void {
    this.ambient = intensity;
  }

  /** 每帧：推进环境微动计时（真正写入参数在 applyMouthAndSway，绘制前生效） */
  tick(dtMs: number): void {
    this.ambientT += dtMs;
    if (this.mouthHookBound) return; // 钩子已负责每帧写入
    const core = this.model.internalModel?.coreModel;
    if (!core?.addParameterValueById) return;
    try {
      core.addParameterValueById('ParamBreath', 0.5 + 0.5 * Math.sin(this.ambientT / 1600) * this.ambient);
    } catch { /* ignore */ }
  }

  private resolveGroup(semantic: SemanticMotion): string | null {
    for (const cand of MOTION_ALIASES[semantic] ?? []) {
      if (this.availableMotions.includes(cand)) return cand;
    }
    return this.availableMotions[0] ?? null;
  }

  /** 语义表情 → 本模型真实表情名（找不到返回 null = 不切表情） */
  private resolveExpression(semantic: SemanticExpression): string | null {
    if (!this.availableExpressions.length) return null;
    for (const cand of EXPRESSION_ALIASES[semantic] ?? []) {
      if (this.availableExpressions.includes(cand)) return cand;
    }
    return null;
  }

  destroy(): void {
    try { this.model.destroy({ children: true, texture: true, baseTexture: true }); } catch { /* ignore */ }
    try { this.app.destroy(true); } catch { /* ignore */ }
  }
}

// ---------------------------------------------------------------------------
// 降级角色（纯 Canvas 2D）—— 保证「Live2D 加载失败不影响聊天」
// ---------------------------------------------------------------------------
export class CanvasAvatarAdapter implements AvatarAdapter {
  readonly kind = 'canvas' as const;
  readonly capabilities: AvatarCapabilities = { model: false, motions: true, expressions: false };

  private mouth = 0;
  private ambient = 0.4;
  private t = 0;
  private label: string = '待机';
  private blink = 0;
  private nextBlink = 2000;
  private accent = '#6ea8fe';

  constructor(private readonly ctx: CanvasRenderingContext2D) {
    this.resize();
  }

  private resize(): void {
    const c = this.ctx.canvas;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = c.clientWidth || 420;
    const h = c.clientHeight || 420;
    c.width = Math.round(w * dpr);
    c.height = Math.round(h * dpr);
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  setMouthOpen(v: number): void { this.mouth = v; }
  setAmbient(intensity: number): void { this.ambient = intensity; }
  setExpression(_name?: SemanticExpression): void { /* 降级角色用 accent 表达状态，无表情资源 */ }

  playMotion(spec: MotionSpec): void {
    this.label = LABEL_BY_GROUP[spec.group] ?? this.label;
    this.accent = ACCENT_BY_GROUP[spec.group] ?? '#6ea8fe';
  }

  /** 每帧重绘 */
  tick(dtMs: number): void {
    this.t += dtMs;
    this.nextBlink -= dtMs;
    if (this.nextBlink <= 0) { this.blink = 140; this.nextBlink = 2200 + Math.random() * 2600; }
    if (this.blink > 0) this.blink -= dtMs;

    const ctx = this.ctx;
    const w = ctx.canvas.clientWidth || 420;
    const h = ctx.canvas.clientHeight || 420;
    ctx.clearRect(0, 0, w, h);

    // 背景光晕
    const g = ctx.createRadialGradient(w / 2, h * 0.46, 10, w / 2, h * 0.46, Math.max(w, h) * 0.55);
    g.addColorStop(0, hexA(this.accent, 0.20));
    g.addColorStop(1, hexA(this.accent, 0));
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, w, h);

    const bob = Math.sin(this.t / 1400) * (2 + 6 * this.ambient);
    const cx = w / 2;
    const cy = h * 0.5 + bob;

    // 头
    ctx.fillStyle = '#f7f3ef';
    ctx.strokeStyle = hexA(this.accent, 0.85);
    ctx.lineWidth = 2;
    roundRect(ctx, cx - 62, cy - 74, 124, 148, 34);
    ctx.fill(); ctx.stroke();

    // 眼睛（带眨眼）
    const eyeOpen = this.blink > 0 ? 0.12 : 1;
    ctx.fillStyle = '#2b2b33';
    for (const dx of [-24, 24]) {
      ctx.save();
      ctx.translate(cx + dx, cy - 16);
      ctx.scale(1, eyeOpen);
      ctx.beginPath(); ctx.arc(0, 0, 7.5, 0, Math.PI * 2); ctx.fill();
      ctx.restore();
    }

    // 嘴（由 lip_sync 的 0..1 驱动）
    const mw = 16 + 30 * this.mouth;
    const mh = 3 + 26 * this.mouth;
    ctx.beginPath();
    ctx.ellipse(cx, cy + 30, mw / 2, mh / 2, 0, 0, Math.PI * 2);
    ctx.fillStyle = this.mouth > 0.06 ? '#c2415c' : '#8a8a97';
    ctx.fill();

    // 状态标签
    ctx.font = '600 14px ui-sans-serif, system-ui, sans-serif';
    ctx.fillStyle = hexA(this.accent, 0.95);
    ctx.textAlign = 'center';
    ctx.fillText(this.label, cx, cy + 96);

    // 音量条（把 mouth 值可视化，便于验收截图取证）
    const barW = 120;
    ctx.fillStyle = 'rgba(255,255,255,0.12)';
    roundRect(ctx, cx - barW / 2, cy + 106, barW, 8, 4); ctx.fill();
    ctx.fillStyle = hexA(this.accent, 0.9);
    roundRect(ctx, cx - barW / 2, cy + 106, Math.max(2, barW * this.mouth), 8, 4); ctx.fill();
  }

  destroy(): void { /* 无资源 */ }
}

const LABEL_BY_GROUP: Record<SemanticMotion, string> = {
  Idle: '待机', DeepIdle: '深待机', LightIdle: '轻待机', Wake: '唤醒',
  Listen: '倾听', Think: '思考', Talk: '说话', Surprise: '被插话',
};
const ACCENT_BY_GROUP: Record<SemanticMotion, string> = {
  Idle: '#6ea8fe', DeepIdle: '#4b5b7a', LightIdle: '#8fb8ff', Wake: '#ffd166',
  Listen: '#7ee0c0', Think: '#c9a7ff', Talk: '#ff9f68', Surprise: '#ff6b8b',
};

function roundRect(ctx: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, r: number): void {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

function hexA(hex: string, a: number): string {
  const h = hex.replace('#', '');
  const r = parseInt(h.slice(0, 2), 16), g = parseInt(h.slice(2, 4), 16), b = parseInt(h.slice(4, 6), 16);
  return `rgba(${r},${g},${b},${a})`;
}

export type { Live2dState };
