/**
 * 命令面 —— Stage 5 **只开放** command.get_status 与 command.ping。
 *
 * 高风险命令（command.wake / interrupt / end_session / send_text /
 * set_character / set_voice / set_mode）在这里被**本地硬拦截**：
 * 调用即抛错，绝不上网。这是 defense in depth —— 后端也会拒，但前端不该发。
 */
import type { GatewayClient } from './gateway';
import { RESERVED_COMMANDS, type StatusSnapshot } from './protocol';

export class ReservedCommandError extends Error {
  constructor(public readonly command: string) {
    super(
      `命令 ${command} 在本阶段被禁用（高风险控制命令）。` +
        `当前仅允许 command.get_status / command.ping。`,
    );
    this.name = 'ReservedCommandError';
  }
}

export class CommandApi {
  constructor(private readonly gw: GatewayClient) {}

  /** 读全量状态快照（只读）。重连后必调。 */
  getStatus(timeoutMs = 5000): Promise<StatusSnapshot> {
    return this.gw.request<StatusSnapshot>('command.get_status', {}, timeoutMs);
  }

  /** 心跳（做应用层探活；返回后端时间戳等） */
  ping(timeoutMs = 3000): Promise<Record<string, unknown>> {
    return this.gw.request<Record<string, unknown>>('command.ping', {}, timeoutMs);
  }

  /**
   * 任何非白名单命令都会走这里 → 抛异常。
   * 存在的意义：让「前端有没有绕过只读边界」变成可断言的代码事实。
   */
  call(type: string, payload: Record<string, unknown> = {}): Promise<unknown> {
    if (RESERVED_COMMANDS.includes(type)) throw new ReservedCommandError(type);
    return this.gw.request(type, payload);
  }
}
