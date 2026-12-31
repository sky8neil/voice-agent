/** Live2DView —— 与后端无关：仅控制现有 Live2D 舞台的可见性，禁用时代由 fallback-canvas 兜底。 */
export class Live2DView {
  constructor(
    private readonly glCanvas: HTMLCanvasElement,
    private readonly fbCanvas: HTMLCanvasElement,
  ) {}

  setVisible(on: boolean): void {
    // 用 class + !important 隐藏，避免 controller 异步完成加载后重新 show 出来
    this.glCanvas.classList.toggle('avatar-hidden', !on);
    this.glCanvas.style.display = on ? 'block' : 'none';
    // fallback-canvas 只在 Live2D 模型加载失败时由 controller 自己显示
    if (on) return;
    this.fbCanvas.style.display = 'none';
  }
}
