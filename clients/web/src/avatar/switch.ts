/**
 * 同源 Avatar 切换（阶段 2）。
 * 只打 8090 反代的 /avatar/*，由 serve_dist 转到 Core loopback。
 * 禁止直连 8099 / 8000 的修改接口。
 */
export type AvatarSwitchResult = {
  ok: boolean;
  error?: string;
  rolled_back?: boolean;
  current?: Record<string, unknown>;
};

export async function switchAvatar(body: {
  backend?: 'live2d' | 'feathertalk';
  avatar_id?: string;
}): Promise<AvatarSwitchResult> {
  const res = await fetch('/avatar/switch', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = (await res.json().catch(() => ({}))) as AvatarSwitchResult;
  if (!res.ok && !data.error) data.error = `http_${res.status}`;
  data.ok = Boolean(data.ok);
  return data;
}
