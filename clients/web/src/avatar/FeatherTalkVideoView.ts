/**
 * FeatherTalkVideoView —— FeatherTalk 显示层（SPEC §13）。
 *
 * 浏览器不跑推理：只负责
 *   · idle 占位画面（无帧/不可用时也不黑屏、不消失）
 *   · 视频帧接收（MJPEG <img>；优先显式 ?fturl=，否则由 capabilities 自动决定）
 *   · 断流自愈（onerror → 1s 重试，指数退避到 5s；onload 后复位）
 *   · speaking 状态角标
 *
 * 注意：本文件不认识任何人物 id，只认识帧源 URL 与 capabilities。
 */
export class FeatherTalkVideoView {
  private visible = false;
  private speaking = false;
  private unavailable: string | null = null;
  private state: string = 'idle';
  private img: HTMLImageElement | null = null;
  private raf = 0;

  /** 显式帧源（?fturl=…）；优先级最高 */
  private explicitUrl: string | null = null;
  /** avatar.status 下发的能力；video==='mjpeg' 时自动拼 MJPEG 帧源 */
  private caps: { video?: string; video_port?: number } = {};
  /** 当前正在拉流的 URL（null = 未拉流，走 idle 占位） */
  private activeUrl: string | null = null;
  private retryTimer: ReturnType<typeof setTimeout> | null = null;
  private retryDelay = 1000;
  private disposed = false;

  constructor(private readonly canvas: HTMLCanvasElement) {}

  setVisible(on: boolean): void {
    this.visible = on;
    // 显式 block/none：用 '' 会回退到 index.html 的 #feather-canvas{display:none} → 永远看不见
    this.canvas.style.display = on ? 'block' : 'none';
    if (on) {
      this.startLoop();
      this.applySource();
    } else {
      this.stopLoop();
      this.stopStream();
    }
  }

  /**
   * 设置显式帧源：?fturl=http://…/mjpeg。
   * 传 null → 停止当前显式流并清理（capabilities 若声明 mjpeg 则走同源 /ft/mjpeg）。
   */
  setFrameUrl(url: string | null): void {
    this.explicitUrl = url || null;
    if (this.explicitUrl) {
      this.applySource();
    } else {
      this.stopStream();
    }
  }

  /** 由 avatar.status 下发：video==='mjpeg' 时拉同源 /ft/mjpeg（8090 反代 worker，不直连 8099）。 */
  setCapabilities(caps: { video?: string; video_port?: number }): void {
    this.caps = { video: caps?.video, video_port: caps?.video_port };
    this.applySource();
  }

  /** 强制重连当前帧源（同一 MJPEG URL 在切换人物后需重连才能反映新人物）。 */
  reload(): void {
    if (this.activeUrl) this.startStream(this.activeUrl);
    else this.applySource();
  }

  /** 停流并清理全部计时器/节点（幂等）。 */
  dispose(): void {
    this.disposed = true;
    this.stopStream();
    this.stopLoop();
  }

  setStatus(state: string, _available: boolean): void {
    this.state = state;
  }

  setUnavailable(reason: string | null): void {
    this.unavailable = reason;
  }

  setSpeaking(on: boolean): void {
    this.speaking = on;
  }

  // ------------------------------------------------------------ 帧源解析/生命周期
  private resolveSource(): string | null {
    if (!this.visible && !this.explicitUrl) return null;
    if (this.explicitUrl) return this.explicitUrl;
    if (this.caps.video === 'mjpeg') {
      return `${location.origin}/ft/mjpeg`;
    }
    return null;
  }

  private applySource(): void {
    const next = this.resolveSource();
    if (!next) {
      this.stopStream();
      return;
    }
    if (next === this.activeUrl && this.img) return; // 已在拉同一路流
    this.startStream(next);
  }

  private startStream(url: string): void {
    this.stopStream();
    if (this.disposed) return;
    this.activeUrl = url;
    this.retryDelay = 1000;
    this.attach(url);
  }

  private attach(url: string): void {
    const img = new Image();
    img.alt = '';
    // Chrome 对 display:none 的 multipart/x-mixed-replace 经常不解码，
    // naturalWidth 一直是 0 → 永远画 idle 占位。放到 1×1 可见层即可驱动解码。
    img.style.cssText = 'position:fixed;left:0;top:0;width:1px;height:1px;opacity:0.01;pointer-events:none;z-index:0';
    img.onload = () => {
      if (this.disposed || this.img !== img) return;
      this.retryDelay = 1000; // 拉流稳定后复位退避
    };
    img.onerror = () => {
      if (this.disposed || this.img !== img) return;
      this.scheduleRetry();
    };
    this.img = img;
    document.body.appendChild(img);
    img.src = url;
  }

  private scheduleRetry(): void {
    if (this.retryTimer || this.disposed || !this.activeUrl) return;
    const url = this.activeUrl;
    const delay = this.retryDelay;
    this.retryDelay = Math.min(this.retryDelay * 2, 5000);
    this.detachImg();
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      if (this.disposed || this.activeUrl !== url) return;
      this.attach(url);
    }, delay);
  }

  private detachImg(): void {
    if (!this.img) return;
    this.img.onload = null;
    this.img.onerror = null;
    try {
      this.img.src = '';
    } catch {
      /* ignore */
    }
    if (this.img.parentNode) this.img.parentNode.removeChild(this.img);
    this.img = null;
  }

  private stopStream(): void {
    if (this.retryTimer) {
      clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
    this.detachImg();
    this.activeUrl = null;
  }

  // ------------------------------------------------------------ 渲染循环
  private startLoop(): void {
    if (this.raf) return;
    const draw = (): void => {
      this.draw();
      if (this.visible) this.raf = requestAnimationFrame(draw);
    };
    this.raf = requestAnimationFrame(draw);
  }

  private stopLoop(): void {
    if (this.raf) cancelAnimationFrame(this.raf);
    this.raf = 0;
  }

  private draw(): void {
    const c = this.canvas;
    const ctx = c.getContext('2d');
    if (!ctx) return;
    // 与画布 CSS 尺寸同步（stage 内自适应）
    const r = c.getBoundingClientRect();
    if (c.width !== Math.round(r.width) || c.height !== Math.round(r.height)) {
      c.width = Math.max(1, Math.round(r.width));
      c.height = Math.max(1, Math.round(r.height));
    }
    const { width: w, height: h } = c;
    ctx.clearRect(0, 0, w, h);

    // 右侧对话栏约 320+18，人物按「可见舞台」水平居中；窗口缩放仍 contain。
    const side = document.querySelector('.side') as HTMLElement | null;
    const sideW = side && getComputedStyle(side).display !== 'none'
      ? Math.min(w * 0.45, side.getBoundingClientRect().width + 18)
      : 0;
    const visW = Math.max(1, w - sideW);
    const cx = visW / 2;

    // 有真实帧源 → 等比居中贴帧（contain）
    if (this.img && this.img.naturalWidth) {
      const iw = this.img.naturalWidth;
      const ih = this.img.naturalHeight;
      const scale = Math.min(visW / iw, h / ih);
      const dw = iw * scale;
      const dh = ih * scale;
      const dx = cx - dw / 2;
      const dy = (h - dh) / 2;
      ctx.fillStyle = '#0b0f16';
      ctx.fillRect(0, 0, w, h);
      ctx.drawImage(this.img, dx, dy, dw, dh);
    } else {
      // idle 占位画面：稳定、非黑屏、嘴闭合语义（无嘴）
      const bg = ctx.createRadialGradient(cx, h * 0.42, 10, cx, h / 2, visW * 0.8);
      bg.addColorStop(0, '#1b2431');
      bg.addColorStop(1, '#0b0f16');
      ctx.fillStyle = bg;
      ctx.fillRect(0, 0, w, h);
      ctx.fillStyle = '#2d3b4f';
      ctx.beginPath();
      ctx.arc(cx, h * 0.42, Math.min(visW, h) * 0.18, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = '#8b949e';
      ctx.font = '13px ui-sans-serif, system-ui';
      ctx.textAlign = 'center';
      ctx.fillText('FeatherTalk 视频（idle 占位）', cx, h * 0.72);
    }

    // 状态角标（不逐帧变文案，只在状态变化时由 set* 更新）
    ctx.fillStyle = '#8b949e';
    ctx.font = '11px ui-monospace, monospace';
    ctx.textAlign = 'left';
    const badge = this.unavailable
      ? `state=unavailable reason=${this.unavailable}`
      : `state=${this.speaking ? 'speaking' : this.state}`;
    ctx.fillText(badge, 10, h - 10);
  }
}
