/**
 * UI 层合成输入测试 —— 只验**前端**对协议的解读是否正确。
 *
 * ⚠️ 重要说明：
 *   本测试把「事件」直接喂给 ui/adapter.ts，**不代表后端真的会发这些事件**。
 *   它的用途是证明前端的映射/派生逻辑正确（含后端当前不发的分支），
 *   与「线上真实事件流」是两回事 —— 后者见 tools/stage5_acceptance.sh。
 *
 *   node tools/build_check.mjs && node .tmp/adapter_test.mjs
 */
export {}; // 使其成为模块（顶层 await 需要）

// Node 里补最小浏览器全局：适配器/嘴型模块会用到 window.setTimeout 等
const G = globalThis as unknown as Record<string, unknown>;
if (!G.window) G.window = G;
if (!G.location) G.location = { protocol: 'http:', hostname: 'localhost', host: 'localhost' };
// 极简 document：只满足「取不到元素就跳过」的分支
if (!G.document) G.document = { getElementById: () => null, createElement: () => ({ style: {}, getContext: () => null }) };

const { UiStore } = await import('../src/ui/store');
const { VoiceUIAdapter } = await import('../src/ui/adapter');
const { SessionTracker } = await import('../src/voice/session');
const { LipSync } = await import('../src/live2d/lip_sync');
const { Live2DController } = await import('../src/live2d/controller');

let pass = 0;
let fail = 0;
const results: Array<{ n: string; ok: boolean; detail: string }> = [];

function check(n: string, ok: boolean, detail = ''): void {
  if (ok) pass += 1;
  else fail += 1;
  results.push({ n, ok, detail });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${n}${detail ? `  — ${detail}` : ''}`);
}

const store = new UiStore();
const sessions = new SessionTracker();
const adapter = new VoiceUIAdapter(store, sessions);

function feed(type: string, data: Record<string, unknown> = {}, sid: string | null = 'sess-test'): void {
  adapter.ingest({
    type,
    data,
    session_id: sid,
    timestamp: Date.now() / 1000,
    protocol_version: 1,
  } as never);
}
const S = () => store.getState();

// ---------------------------------------------------------------- 场景 1 握手
adapter.applyHello({
  clientId: 'obs-test',
  sessionId: 'sess-test',
  status: null,
  kind: 'web',
  role: 'observer',
  capabilities: { events: true, commands: ['command.get_status', 'command.ping'], reserved_commands: [] },
} as never);
adapter.applySnapshot({ core: { state: 'IDLE' }, protocol_version: 1 } as never, 'hello');
check(
  'S1 握手快照兜底三态（粗粒度+来源标记）',
  S().voiceState === 'IDLE' && S().voiceStateSource === 'snapshot',
  `state=${S().voiceState}/${S().voiceStateSource}`,
);
check('S2 握手后 client_id 落库', S().connection.hello?.clientId === 'obs-test');

// ---------------------------------------------------------- 场景 2 唤醒→ACTIVE
feed('wake.detected', { keyword: '哈喽哈喽', source: 'kws' });
check('S3 wake.detected → 唤醒动作', S().live2dState === 'wake', S().live2dState);
feed('state.active', { from: 'IDLE', to: 'ACTIVE', reason: 'wake_kws' });
check(
  'S4 state.active → ACTIVE 且来源=事件（覆盖快照）',
  S().voiceState === 'ACTIVE' && S().voiceStateSource === 'event',
  `${S().voiceState}/${S().voiceStateSource}`,
);

// ------------------------------------------------- 场景 3 倾听→思考→流式→说话
feed('user.speech_start', {});
check('S5 user.speech_start → 倾听动作', S().live2dState === 'listening', S().live2dState);
feed('user.transcript.partial', { text: '你好' });
check('S6 部分转写写入', S().transcript.partial === '你好', S().transcript.partial);
feed('user.transcript.final', { text: '你好，介绍一下你自己' });
check(
  'S7 最终转写归档',
  S().transcript.finals.at(-1) === '你好，介绍一下你自己' && S().transcript.partial === '',
  JSON.stringify(S().transcript.finals),
);
feed('assistant.thinking', {});
check('S8 assistant.thinking → 思考动作', S().live2dState === 'thinking', S().live2dState);
feed('assistant.text.delta', { text: '你好！' });
feed('assistant.text.delta', { text: '我是语音助手。' });
check('S9 delta 流式拼接', S().assistantText.streaming === '你好！我是语音助手。', S().assistantText.streaming);
feed('assistant.text.done', { chars: 9 });
check(
  'S10 text.done 定稿并清空流式缓冲',
  S().assistantText.finals.at(-1) === '你好！我是语音助手。' && S().assistantText.streaming === '',
  JSON.stringify(S().assistantText.finals),
);
feed('tts.speaking', { phase: 'start' });
check('S11 tts.speaking(start) → 说话状态+说话动作', S().speaking === true && S().live2dState === 'speaking');
feed('tts.speaking', { phase: 'stop' });
check('S12 tts.speaking(stop) → 停嘴', S().speaking === false && S().live2dState !== 'speaking', S().live2dState);

// --------------------------------------- 场景 4 插话（后端当前不发；合成输入验证）
feed('tts.speaking', { phase: 'start' });
check('S13 插话前正在说话', S().speaking === true);
feed('assistant.interrupted', { source: 'pipecat', mechanism: 'builtin-vad' });
check(
  'S14 assistant.interrupted → 立即停嘴 + 中断动作',
  S().speaking === false && S().live2dState === 'interrupted',
  `${S().speaking}/${S().live2dState}`,
);

// ------------------------------------------------------------ 场景 5 轻/深待机
feed('state.warm_idle', { from: 'ACTIVE', to: 'WARM_IDLE', reason: 'user_idle_60s' });
check('S15 state.warm_idle → 轻待机', S().voiceState === 'WARM_IDLE' && S().live2dState === 'warm_idle', S().live2dState);
feed('state.idle', { from: 'WARM_IDLE', to: 'IDLE', reason: 'idle_600s' });
check('S16 state.idle → 深待机', S().voiceState === 'IDLE' && S().live2dState === 'deep_idle', S().live2dState);

// ---------------------------------------------------------------- 场景 6 会话
feed('session.started', { source: 'pipecat_transport', client: 'SmallWebRTCConnection#1' });
check('S17 session.started 只读跟踪', S().session.sessionId === 'sess-test', String(S().session.sessionId));
check('S18 会话开始不产生额外 observer session', S().session.observedSessions === 1, `count=${S().session.observedSessions}`);
feed('session.ended', { source: 'pipecat_transport', client: 'X', reason: 'audio_lost' });
check('S19 session.ended 归档（session_id 保留，只记结束时刻）',
      S().session.sessionEndedAt !== null, `endedAt=${S().session.sessionEndedAt}`);

// ------------------------------------------------------------ 场景 7 多客户端
feed('client.connected', { client_id: 'obs-b', kind: 'live2d', observers_total: 3 });
check('S20 observers_total → UI 计数', S().counters.observers === 3, `observers=${S().counters.observers}`);

// ------------------------------------------- 场景 8 未知事件（协议向前兼容）
const before = S().counters.events;
feed('v2.future.thing', { anything: 1 });
check('S21 未知事件不崩且被计数（协议 v2 兼容）', S().counters.events === before + 1, `events=${S().counters.events}`);

// ------------------------------------------------------------ 场景 9 脏帧
adapter.ingest({ type: 123, data: null } as never);
check('S22 脏帧不抛出', true);
// 未映射/未知事件不得污染 UI，但**不在协议内**的类型必须计入 errors（否则「错误」计数恒 0）
const errBefore = S().counters.errors;
adapter.ingest({ type: 'not.in.protocol', data: {} } as never);
check(
  'S22b 协议外事件计入错误计数',
  S().counters.errors === errBefore + 1,
  `errors ${errBefore} → ${S().counters.errors}`,
);
const errMid = S().counters.errors;
adapter.ingest({ type: 'user.speech_end', data: {} } as never);
check(
  'S22c 协议内但未映射的事件不计错',
  S().counters.errors === errMid,
  `errors=${S().counters.errors}`,
);
adapter.noteFrameError();
check('S22d 解析失败计入错误计数', S().counters.errors === errMid + 1, `errors=${S().counters.errors}`);

// -------------------------------------------------- 场景 10 嘴型包络（纯前端）
const lip = new LipSync();
check('S23 未说话时嘴闭合', lip.value === 0, `open=${lip.value}`);
lip.setSpeaking(true);
// 注意单位是**毫秒**（真实渲染循环传 ~16.7ms）
for (let i = 0; i < 90; i += 1) lip.update(16.7);
const openWhileSpeaking = lip.value;
check('S24 说话时嘴型有开合起伏（程序化兜底包络）', openWhileSpeaking > 0.02, `open=${openWhileSpeaking.toFixed(3)}`);
lip.closeNow();
check('S25 插话 closeNow 立即闭合（同帧生效）', lip.value === 0, `open=${lip.value}`);
const afterClose = lip.value;
for (let i = 0; i < 30; i += 1) lip.update(1 / 60);
check('S26 闭合后不再自行张开（无音频源时不乱动）', afterClose === 0 && lip.value === 0, `open=${lip.value}`);

// ------------------------------------------------- 场景 11 Live2D 禁用降级路径
let l2dStatus = '';
const stubCanvas = () => ({ width: 0, height: 0, style: {} }) as never;
const ctrl = new Live2DController(store, {
  glCanvas: stubCanvas(),
  fallbackCanvas: stubCanvas(),
  disabled: true,
  onStatus: (s: { kind: string }) => {
    l2dStatus = s.kind;
  },
} as never);
await ctrl.start();
check('S27 ?live2d=0 → 控制器直接报 off，不触碰 store（聊天不受影响）', l2dStatus === 'off', `status=${l2dStatus}`);

// ---------------------------------------------------------------- 汇总
console.log(`\n================ UI 合成输入测试：${pass}/${pass + fail} PASS ================`);
if (fail > 0) process.exitCode = 1;
