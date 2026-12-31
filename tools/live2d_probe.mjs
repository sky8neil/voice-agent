/**
 * Live2D 嘴型探针 v2（Playwright，只读）—— 高分辨率版。
 *
 * 关键改进: **在页面内采样**（25ms 定时器），不在 Node 侧逐次 evaluate，
 * 因此不会因无头 swiftshader 渲染/截图拖慢主线程而丢掉真实时间线。
 * 另注入 WebSocket 间谍，记录页面**实际收到**的每条事件及其时刻，
 * 用于判定「事件到达 → 嘴型变化」的真实延迟。
 *
 * 用法: node live2d_probe.mjs --seconds=120 --out=/tmp/live2d_test/probe.json
 */
import { chromium } from 'playwright';
import fs from 'node:fs';

const argv = Object.fromEntries(
  process.argv.slice(2).map((a) => {
    const [k, v] = a.replace(/^--/, '').split('=');
    return [k, v ?? true];
  }),
);
const URL = argv.url ?? 'http://127.0.0.1:8090/?gateway=ws://127.0.0.1:8000/gateway/ws';
const SECONDS = Number(argv.seconds ?? 120);
const OUT = argv.out ?? '/tmp/live2d_test/probe.json';
const SAMPLE_MS = Number(argv.interval ?? 25);
const SHOT_MS = Number(argv.shotMs ?? 400);

const browser = await chromium.launch({
  headless: true,
  args: [
    '--enable-unsafe-swiftshader',
    '--use-gl=angle',
    '--use-angle=swiftshader',
    '--no-sandbox',
    '--autoplay-policy=no-user-gesture-required',
  ],
});
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });

// --- 注入：WebSocket 间谍（记录页面收到的原始事件帧） + 页面内采样器 ---
await page.addInitScript(() => {
  const OrigWS = window.WebSocket;
  const wslog = [];
  // @ts-ignore
  window.__wslog = wslog;
  // @ts-ignore
  window.WebSocket = function (...args) {
    const ws = new OrigWS(...args);
    ws.addEventListener('message', (ev) => {
      try {
        const msg = JSON.parse(typeof ev.data === 'string' ? ev.data : '');
        wslog.push({ t: performance.now(), epoch: Date.now(), type: msg.type ?? msg.kind ?? '?', phase: msg.data?.phase ?? null });
      } catch {
        wslog.push({ t: performance.now(), epoch: Date.now(), type: 'unparsed' });
      }
    });
    return ws;
  };
  // @ts-ignore
  window.WebSocket.prototype = OrigWS.prototype;
  Object.assign(window.WebSocket, { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 });

  const samples = [];
  // @ts-ignore
  window.__probes = samples;
  setInterval(() => {
    const v = window.__voice;
    if (!v) return;
    const s = v.store.getState();
    const tel = v.live2d.lipTelemetry ?? {};
    samples.push({
      t: performance.now(),
      epoch: Date.now(),
      mouth: v.live2d.mouthValue,
      mode: v.live2d.lipSyncMode,
      speaking: s.speaking,
      l2dState: s.live2dState,
      voiceState: s.voiceState,
      lastInterruptAt: s.lastInterruptAt ?? null,
      conn: s.connection.state,
      applyCount: tel.applyCount,
      lastApplied: tel.lastApplied,
      readback: tel.readback,
    });
  }, 25);
});

const consoleLines = [];
page.on('console', (m) => consoleLines.push({ t: Date.now(), type: m.type(), text: m.text() }));
page.on('pageerror', (e) => consoleLines.push({ t: Date.now(), type: 'pageerror', text: String(e) }));

const t0 = Date.now();
await page.goto(URL, { waitUntil: 'load', timeout: 30000 });
let ready = null;
try {
  await page.waitForFunction(() => window.__voice?.live2d?.currentStatus?.kind !== 'off', { timeout: 25000 });
  ready = await page.evaluate(() => ({
    status: window.__voice.live2d.currentStatus,
    lipMode: window.__voice.live2d.lipSyncMode,
    tel: window.__voice.live2d.lipTelemetry,
    conn: window.__voice.store.getState().connection.state,
    webgl: (() => {
      const c = document.createElement('canvas');
      const gl = c.getContext('webgl2') || c.getContext('webgl');
      return gl ? gl.getParameter(gl.VERSION) : 'NO WEBGL';
    })(),
  }));
} catch (e) {
  ready = { error: String(e) };
}
const t_ready = Date.now();

// --- 截图（视觉佐证）：间隔较长，避免拖慢主线程 ---
const shots = [];
const shoot = async () => {
  for (const sel of ['#live2d-canvas', '#fallback-canvas']) {
    try {
      const el = page.locator(sel);
      if (await el.isVisible()) {
        const buf = await el.screenshot();
        let h = 5381;
        for (let i = 0; i < buf.length; i += 5) h = ((h << 5) + h + buf[i]) >>> 0;
        shots.push({ epoch: Date.now(), sel, len: buf.length, hash: h.toString(16) });
        return;
      }
    } catch {
      /* ignore */
    }
  }
};
const shootTimer = setInterval(() => {
  shoot().catch(() => {});
}, SHOT_MS);

const flush = (partial) => {
  fs.mkdirSync(OUT.replace(/\/[^/]+$/, ''), { recursive: true });
  const data = {
    url: URL,
    t0,
    t_ready,
    t_end: Date.now(),
    ready,
    partial,
    samples: window_samples ?? [],
    ws: window_ws ?? [],
    console: consoleLines,
    shots,
  };
  fs.writeFileSync(OUT, JSON.stringify(data));
};
let window_samples = null;
let window_ws = null;

while (Date.now() - t0 < SECONDS * 1000) {
  await page.waitForTimeout(2000);
  window_samples = await page.evaluate(() => window.__probes);
  window_ws = await page.evaluate(() => window.__wslog);
  flush(true);
}

clearInterval(shootTimer);
window_samples = await page.evaluate(() => window.__probes);
window_ws = await page.evaluate(() => window.__wslog);
flush(false);
console.log(`[probe] ${window_samples.length} 页面内样本 / ${window_ws.length} WS 帧 / ${shots.length} 截图 → ${OUT}`);
console.log(`[probe] 就绪: ${JSON.stringify(ready)}`);
await browser.close();
