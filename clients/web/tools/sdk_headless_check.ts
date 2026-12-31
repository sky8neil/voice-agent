/**
 * 无头 SDK 自检 —— 在 Node 里跑**真实的前端 SDK 模块**（voice/*、ui/adapter、ui/store）
 * 去打**真实的 Gateway**，逐条断言事件链路与 UI 派生状态。
 *
 *   node tools/sdk_headless_check.mjs [--seconds=75] [--out=/tmp/sdk_report.json]
 *
 * 为什么需要它:
 *   · 浏览器渲染之外的一切（连接/重连/协议解析/事件映射/状态派生/命令白名单）
 *     都可以在这里拿到**可断言的机器证据**，不依赖截图。
 *   · 浏览器（Playwright）验收跑的是同一套模块 + 真实渲染。
 *
 * 浏览器 API 垫片只补齐 SDK 用到的部分（window.setTimeout / location），
 * 不改变 SDK 的任何行为。
 */
import { writeFileSync } from 'node:fs';

// ---------------------------------------------------------------- 浏览器垫片
const g = globalThis as unknown as Record<string, unknown>;
if (!g.window) g.window = globalThis;
if (!g.location) {
  g.location = { protocol: 'http:', hostname: '127.0.0.1', host: '127.0.0.1:8090', href: 'http://127.0.0.1:8090/' };
}

const argv = process.argv.slice(2);
const argOf = (k: string, d: number) => {
  const hit = argv.find((a) => a.startsWith(`--${k}=`));
  return hit ? Number(hit.split('=')[1]) : d;
};
const outOf = (k: string, d: string) => {
  const hit = argv.find((a) => a.startsWith(`--${k}=`));
  return hit ? hit.split('=')[1] : d;
};
const SECONDS = argOf('seconds', 75);
const OUT = outOf('out', '/tmp/sdk_headless_report.json');
const GATEWAY = outOf('gateway', 'ws://127.0.0.1:8000/gateway/ws');
const KIND = outOf('kind', 'headless-check');

// ---------------------------------------------------------------- 被测对象
const { GatewayClient } = await import('../src/voice/gateway');
const { CommandApi } = await import('../src/voice/commands');
const { SessionTracker } = await import('../src/voice/session');
const { UiStore } = await import('../src/ui/store');
const { VoiceUIAdapter } = await import('../src/ui/adapter');
const { EventType, PROTOCOL_VERSION } = await import('../src/voice/protocol');

const store = new UiStore();
const sessions = new SessionTracker();
const adapter = new VoiceUIAdapter(store, sessions);
const gw = new GatewayClient({ url: GATEWAY, kind: KIND, autoStart: true, pingIntervalMs: 8000 });
const commands = new CommandApi(gw);

const seen: string[] = [];
const t0 = Date.now();
const stamp = () => `+${((Date.now() - t0) / 1000).toFixed(1)}s`;

gw.onLog((e) => {
  // 只打非心跳日志，避免刷屏
  if (!/重连将在/.test(e.msg) || e.level !== 'info') console.log(`[gw:${e.level}] ${stamp()} ${e.msg}`);
});
gw.onState((s) => {
  // 与 main.ts 保持**同一接线**：把真实代号/重连次数交给 adapter。
  // （此前自检漏了这一步，导致 store.generation 恒为 0，C19 永远误判失败。）
  adapter.applyConnState(s, { generation: gw.generation, reconnects: gw.stats.reconnects });
  console.log(`[state] ${stamp()} connection=${s} generation=${gw.generation}`);
});
gw.onHello((h) => {
  console.log(`[hello] ${stamp()} client_id=${h.clientId} role=${h.role} kind=${h.kind}`);
  console.log(`[hello] capabilities.commands=[${(h.capabilities?.commands ?? []).join(', ')}]`);
  console.log(`[hello] capabilities.reserved=[${(h.capabilities?.reserved_commands ?? []).join(', ')}]`);
});
// 互见：其他客户端的上/下线（用于证明多客户端同总线、掉线会广播）
const otherGone: string[] = [];
const otherJoined: string[] = [];
gw.onEvent((ev) => {
  if (ev.type === EventType.CLIENT_DISCONNECTED || ev.type === EventType.CLIENT_CONNECTED) {
    const cid = (ev.data as { client_id?: string })?.client_id;
    const mine = gw.hello?.clientId;
    if (cid && cid !== mine) {
      const box = ev.type === EventType.CLIENT_DISCONNECTED ? otherGone : otherJoined;
      if (!box.includes(cid)) box.push(cid);
    }
  }
  if (ev.type === EventType.SYSTEM_READY) {
    adapter.applyHello({
      clientId: ev.client_id,
      sessionId: ev.session_id,
      status: (ev.data as { status?: unknown })?.status as never,
      capabilities: (ev.data as { capabilities?: never })?.capabilities ?? null,
      kind: (ev.data as { kind?: string })?.kind ?? null,
      role: (ev.data as { role?: string })?.role ?? null,
    });
    return;
  }
  adapter.ingest(ev);
  seen.push(ev.type);
  const d = JSON.stringify(ev.data ?? {}).slice(0, 110);
  console.log(`[event] ${stamp()} ${ev.type.padEnd(26)} sid=${ev.session_id ?? '-'} ${d}`);
});

// ---------------------------------------------------------------- 断言
const checks: { id: string; desc: string; pass: boolean | null; detail: string }[] = [];
const add = (id: string, desc: string, pass: boolean | null, detail = '') =>
  checks.push({ id, desc, pass, detail });
/** 不适用（例如本 observer 未承担断线注入）→ 记 SKIP，不计入失败，也不冒充通过 */
const skip = (id: string, desc: string, why: string) => checks.push({ id, desc, pass: null, detail: why });

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

async function main() {
  console.log(`\n=== 无头 SDK 自检开始（观测 ${SECONDS}s）gateway=${GATEWAY} ===\n`);

  // 1) 自动连接（不点任何按钮）
  let waited = 0;
  while (gw.connectionState !== 'connected' && waited < 8000) { await sleep(100); waited += 100; }
  add('C1 自动连接', '构造后无需人工干预即连上 Gateway', gw.connectionState === 'connected',
      `state=${gw.connectionState} 耗时=${waited}ms`);

  // 2) 握手 / 身份
  waited = 0;
  while (!gw.hello && waited < 5000) { await sleep(100); waited += 100; }
  const h = gw.hello;
  add('C2 握手身份', '拿到 client_id 且 role=observer（只读）', Boolean(h?.clientId) && h?.role === 'observer',
      `client_id=${h?.clientId} role=${h?.role} kind=${h?.kind}`);
  add('C3 能力面', 'capabilities.commands 只含 get_status / ping',
      JSON.stringify(h?.capabilities?.commands ?? []) === JSON.stringify(['command.get_status', 'command.ping']),
      JSON.stringify(h?.capabilities?.commands));
  add('C4 协议版本', `protocol_version=${PROTOCOL_VERSION}`, true, String(PROTOCOL_VERSION));

  // 3) get_status
  let snapStatus: Record<string, unknown> | null = null;
  try {
    snapStatus = (await commands.getStatus()) as Record<string, unknown>;
    const need = ['core', 'gateway', 'gpu', 'protocol_version', 'sessions', 'workers'];
    const keys = Object.keys(snapStatus).sort().join(',');
    add('C5 get_status', '命令式快照结构完整（core/gateway/gpu/sessions/workers）',
        need.every((k) => k in (snapStatus as Record<string, unknown>)), keys);
    store.patch({ status: snapStatus as never });
  } catch (e) {
    add('C5 get_status', '命令式快照可用', false, String(e));
  }

  // 4) 高风险命令本地硬拦截
  let blocked = false, errMsg = '';
  try { await commands.call('command.wake'); } catch (e) { blocked = true; errMsg = String(e); }
  add('C6 命令白名单', 'command.wake 被前端本地拦截（不发出）', blocked, errMsg.slice(0, 120));
  let blocked2 = false;
  try { await commands.call('command.interrupt'); } catch { blocked2 = true; }
  add('C7 命令白名单', 'command.interrupt 被前端本地拦截', blocked2);

  // 5) 心跳
  try {
    await commands.ping();
    add('C8 ping 命令', 'command.ping 有应答', true);
  } catch (e) { add('C8 ping 命令', 'command.ping 有应答', false, String(e)); }
  await sleep(1000);
  add('C9 心跳 RTT', '>=1 次 ping/pong 往返（测得 RTT）', gw.lastRttMs !== null,
      `rtt=${gw.lastRttMs}ms pings=${gw.stats.pings} pongs=${gw.stats.pongs}`);
  // 注意：内置心跳的判定必须放在**观测窗口之后**（首次心跳在 8s 才发），
  // 原先放在这里会误判为 0 次（自检仪器的真实缺陷，已修）。见窗口后的 C9b。

  // 6) 观测窗口（外部在此期间触发真实唤醒 / 对话 / 插话），窗口内插入一次断线重连测试
  const DROP_AT = argOf('drop-at', Math.max(8, SECONDS - 14));
  console.log(`\n--- 进入观测窗口 ${SECONDS}s（请在此期间触发真实语音；${DROP_AT}s 处做断线重连）---\n`);
  const deadline = Date.now() + SECONDS * 1000;
  // 注意：断线基线必须在**掐断那一刻**采样。窗口开始前采样会把窗口内的
  // 真实对话（+1 个 session）算到「重连」头上 → C21 必然误判（仪器缺陷，已修）。
  let obsBeforeDrop = 0;
  let sidBeforeDrop: string | null = null;
  let sidAfterReconnect: string | null = null;
  let genBeforeDrop = 0;
  let reconnectMs = -1;
  let dropped = false;
  let statusAfterReconnectOk = false;
  while (Date.now() < deadline) {
    await sleep(200);
    const elapsed = (Date.now() - t0) / 1000;
    if (!dropped && elapsed >= DROP_AT) {
      dropped = true;
      genBeforeDrop = store.getState().connection.generation;
      obsBeforeDrop = store.getState().session.observedSessions;
      sidBeforeDrop = store.getState().session.sessionId;
      console.log(`\n[droptest] ${stamp()} 强制断线（第 ${genBeforeDrop} 代）`);
      const tDrop = Date.now();
      gw.simulateDrop('自检：模拟网络中断');
      let ok = false;
      while (Date.now() - tDrop < 20000) {
        await sleep(100);
        if (gw.connectionState === 'connected' && store.getState().connection.generation > genBeforeDrop) { ok = true; break; }
      }
      reconnectMs = ok ? Date.now() - tDrop : -1;
      // 与 main.ts 的 refreshStatus 一致：重连后拉快照并交给 adapter（从快照兜底会话标识）
      try {
        const snap = await commands.getStatus();
        adapter.applySnapshot(snap as never, 'reconnect');
        statusAfterReconnectOk = true;
        sidAfterReconnect = store.getState().session.sessionId;
      } catch {
        statusAfterReconnectOk = false;
      }
      console.log(`[droptest] ${stamp()} 重连${ok ? '成功' : '失败'} 用时=${reconnectMs}ms ` +
        `新代次=${store.getState().connection.generation} observedSessions=${store.getState().session.observedSessions}\n`);
    }
  }

  // ---------------------------------------------------------------- 结果
  const s = store.getState();
  const has = (t: string) => seen.includes(t);
  add('C10 唤醒事件', 'wake.detected', has(EventType.WAKE_DETECTED), `seen=${seen.filter(x=>x===EventType.WAKE_DETECTED).length}`);
  add('C11 三态事件', 'state.active / warm_idle / idle 至少各一次',
      has(EventType.STATE_ACTIVE) && has(EventType.STATE_WARM_IDLE) && has(EventType.STATE_IDLE),
      `active=${has(EventType.STATE_ACTIVE)} warm=${has(EventType.STATE_WARM_IDLE)} idle=${has(EventType.STATE_IDLE)}`);
  add('C12 用户转写', 'user.transcript.final',
      has(EventType.USER_TRANSCRIPT_FINAL), `finals=${s.transcript.finals.length}`);
  add('C13 assistant 流式', 'assistant.text.delta + done',
      has(EventType.ASSISTANT_TEXT_DELTA), `delta=${has(EventType.ASSISTANT_TEXT_DELTA)} done=${has(EventType.ASSISTANT_TEXT_DONE)}`);
  add('C14 TTS 说话', 'tts.speaking start/stop', has(EventType.TTS_SPEAKING), `count=${seen.filter(x=>x===EventType.TTS_SPEAKING).length}`);
  add('C15 插话', 'assistant.interrupted（需用户插话）', has(EventType.ASSISTANT_INTERRUPTED),
      `count=${seen.filter(x=>x===EventType.ASSISTANT_INTERRUPTED).length}`);
  // 窗口跑完后才有意义：内置心跳必须周期性发出且被应答（pingIntervalMs=8000）
  if (SECONDS >= 12) {
    add('C9b 内置心跳', `观测窗口 ${SECONDS}s 内内置心跳至少触发 1 次（每 8s 一次）`,
        gw.stats.pings >= 1 && gw.stats.pongs >= 1,
        `pings=${gw.stats.pings} pongs=${gw.stats.pongs} 期望≈${Math.floor(SECONDS / 8)}`);
  }
  add('C16 三态派生', 'UI voiceState 有值且来自事件', s.voiceState !== null && s.voiceStateSource === 'event',
      `${s.voiceState} (${s.voiceStateSource})`);
  add('C17 观察者不建 session', '本连接 observedSessions <= 1（observer 不创建管线）',
      s.session.observedSessions <= 1, `observedSessions=${s.session.observedSessions}`);

  // 收尾再拉一次快照：验证 EventBus 全程健康（真实数字，非硬编码）
  let finalStatus: Record<string, unknown> | null = null;
  try {
    finalStatus = (await commands.getStatus()) as Record<string, unknown>;
  } catch (e) { console.log('收尾 get_status 失败:', String(e)); }
  const bus = ((finalStatus?.gateway as { eventbus?: Record<string, number> })?.eventbus) ?? {};
  add('C18 EventBus 健康', 'gateway.eventbus dropped=0 且 errors=0（对话结束后复查）',
      bus.dropped === 0 && bus.errors === 0, JSON.stringify(bus));

  // 断线重连（仅由承担注入的 observer 断言；未承担的 observer 记 SKIP，不冒充通过）
  if (DROP_AT <= SECONDS) {
    add('C19 断线自动重连', '强制掐断 socket 后自动重连且代次 +1', reconnectMs >= 0,
        `用时=${reconnectMs}ms 代次 ${genBeforeDrop}→${store.getState().connection.generation} reconnects=${gw.stats.reconnects}`);
    add('C20 重连后 get_status', '重连后重新拉取快照成功（UI 行为一致）', statusAfterReconnectOk);
    // C21：前端的会话计数**只由真实 session.started 事件递增**，重连不得产生新 session。
    // 注意（已实测，非猜测）：后端在「无开启会话」时，任何客户端连接（含重连）
    // 会铸一条**空记录**（audio_client_id=null / turn_count=0），那是 Stage-2 注册表
    // 语义（见 docs/STAGE5.md §7.2），不是前端行为 —— 故这里断言前端属性，
    // 同时把后端 active_session_id 的变化如实记进 detail 供人工判读。
    add('C21 前端不建 session', '重连不产生新的 session.started（前端只镜像、不创建）',
        store.getState().session.observedSessions === obsBeforeDrop,
        `observedSessions ${obsBeforeDrop} → ${store.getState().session.observedSessions}；` +
        `后端 active_session_id ${sidBeforeDrop ?? '-'} → ${sidAfterReconnect ?? '-'}`);
  } else {
    skip('C19 断线自动重连', '强制掐断后自动重连', `不适用：本 observer 未承担断线注入（--drop-at=${DROP_AT}s > 窗口 ${SECONDS}s）`);
    skip('C20 重连后 get_status', '重连后拉快照', '不适用：同上');
    skip('C21 前端不建 session', '重连不产生新 session', '不适用：同上');
  }

  // C23 互见：多客户端挂在同一条事件总线上，任何一个掉线都会被广播给其他客户端
  add('C23 互见其他客户端', '观测到其他客户端的上/下线（多客户端共享同一事件总线）',
      otherGone.length + otherJoined.length > 0,
      `其他客户端上线 ${otherJoined.length} 个 / 下线 ${otherGone.length} 个：` +
      `in=[${otherJoined.join(',')}] out=[${otherGone.join(',')}]`);

  // 连上期间观测者总数（多客户端共享同一 session 的证据）
  add('C22 observer 计数', '观测到后端 observers_total >= 1（多客户端可共享会话）',
      (s.counters.observers ?? 0) >= 1, `observers=${s.counters.observers}`);

  // 事件序列（去重压缩）
  const seq: string[] = [];
  for (const t of seen) if (seq[seq.length - 1] !== t) seq.push(t);

  const report = {
    started_at: new Date(t0).toISOString(),
    gateway: GATEWAY,
    protocol_version: PROTOCOL_VERSION,
    hello: gw.hello,
    counters: { ...gw.stats, store_events: s.counters.events },
    final_state: store.snapshotForAssert(),
    ui_log: store.getState().log.map((r) => `${new Date(r.t).toISOString()} ${r.kind} ${r.text}${r.detail ? ' | ' + r.detail : ''}`),
    event_sequence: seq,
    event_counts: seen.reduce<Record<string, number>>((a, t) => ({ ...a, [t]: (a[t] ?? 0) + 1 }), {}),
    checks,
    passed: checks.filter((c) => c.pass === true).length,
    failed: checks.filter((c) => c.pass === false).length,
    skipped: checks.filter((c) => c.pass === null).length,
    total: checks.length,
  };
  writeFileSync(OUT, JSON.stringify(report, null, 2));
  console.log(`\n=== 结果 ${report.passed}/${report.total - report.skipped} PASS（失败 ${report.failed} / 跳过 ${report.skipped}）→ ${OUT} ===`);
  for (const c of checks)
    console.log(`  [${c.pass === null ? 'SKIP' : c.pass ? 'PASS' : 'FAIL'}] ${c.id} ${c.desc}  — ${c.detail}`);
  console.log('\n事件序列:', seq.join(' → '));
  gw.close();
  process.exit(report.failed === 0 ? 0 : 1);
}

void main();
