/**
 * Avatar 数字人统一视图（FeatherTalk Stage2 §13）。
 *
 * AvatarView（选路，不渲染）
 * ├── Live2DView            —— 现有 Live2D 舞台原样保留（仅控制可见性）
 * └── FeatherTalkVideoView  —— MJPEG 帧接收 + idle 占位画面（不在浏览器跑推理）
 *
 * 只认识 backend / avatar_id / capabilities / fps；**严禁**任何人物 id 特判。
 */
import { Live2DView } from './Live2DView';
import { FeatherTalkVideoView } from './FeatherTalkVideoView';

export type AvatarViewData = {
  backend?: string;
  requested?: string;
  state?: string;
  available?: boolean;
  reason?: string;
  unavailable_reason?: string;
  avatar_id?: string;
  display_name?: string;
  fps?: number;
  capabilities?: { video?: string; video_port?: number };
  video_port?: number;
  profiles_enabled?: number;
};

export class AvatarView {
  private backend: 'live2d' | 'feathertalk' = 'live2d';
  private l2d: Live2DView;
  private ft: FeatherTalkVideoView;
  private onLog: (text: string) => void;
  private lastReason = '';
  private lastAvatarId = '';
  private lastDisplayName = '';

  constructor(opts: {
    glCanvas: HTMLCanvasElement;
    fbCanvas: HTMLCanvasElement;
    ftCanvas: HTMLCanvasElement;
    onLog?: (text: string) => void;
  }) {
    this.l2d = new Live2DView(opts.glCanvas, opts.fbCanvas);
    this.ft = new FeatherTalkVideoView(opts.ftCanvas);
    this.onLog = opts.onLog ?? (() => {});
  }

  /** 初始选择（URL ?avatar=feathertalk 可预选；默认 live2d 与后端一致） */
  initFromUrl(): void {
    const q = new URLSearchParams(location.search).get('avatar');
    if (q === 'feathertalk' || q === 'live2d') this.select(q, 'URL 参数');
    else this.select('live2d', '默认');
  }

  /** 订阅 gateway avatar.status 事件（选路 + 状态显示 + 帧源能力） */
  applyAvatarStatus(d: AvatarViewData): void {
    const backend = d.backend === 'feathertalk' ? 'feathertalk' : 'live2d';
    const avail = d.available !== false;
    const avatarId = d.avatar_id ?? '';

    const caps = d.capabilities ?? {};
    this.ft.setCapabilities({
      video: caps.video,
      video_port: caps.video_port ?? d.video_port,
    });
    // avatar_id 变化 → 同一 MJPEG 端点需重连才能反映新人物
    if (backend === 'feathertalk' && avatarId && avatarId !== this.lastAvatarId) {
      this.lastAvatarId = avatarId;
      this.ft.reload();
    }
    if (d.display_name && d.display_name !== this.lastDisplayName) {
      this.lastDisplayName = d.display_name;
      this.onLog(`avatar display_name=${d.display_name}${avatarId ? ` id=${avatarId}` : ''}`);
    }

    if (d.requested === 'feathertalk') {
      const reason = avail ? '' : (d.unavailable_reason || d.reason || 'unavailable');
      if (reason && reason !== this.lastReason) {
        this.lastReason = reason;
        this.onLog(`feathertalk unavailable: ${reason}`);
        this.ft.setUnavailable(reason);
      }
    }
    if (backend !== this.backend) this.select(backend, 'gateway avatar.status');
    this.ft.setStatus(d.state ?? 'idle', avail);
  }

  select(backend: 'live2d' | 'feathertalk', why: string): void {
    this.backend = backend;
    this.l2d.setVisible(backend === 'live2d');
    this.ft.setVisible(backend === 'feathertalk');
    this.onLog(`AvatarView backend=${backend}（${why}）`);
  }

  get current(): string {
    return this.backend;
  }

  get featherTalk(): FeatherTalkVideoView {
    return this.ft;
  }
}
