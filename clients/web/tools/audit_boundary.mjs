#!/usr/bin/env node
/**
 * 前端边界审计 —— 机器可验地证明「UI 没有绕过 Gateway」。
 *
 *   node tools/audit_boundary.mjs
 *
 * 扫描对象: index.html + src/**  + 构建产物 dist/assets/*.js（我们自己的代码）
 * 扫描前**先去注释**（注释里出现端口号是文档，不是调用）。
 *
 * 判定:
 *   FORBID  命中即失败（UI 直连内部服务 / 控制面板 / 进程操作）
 *   ALLOWED 仅允许出现在指定文件（例如 WS 端点只允许定义在 voice/gateway.ts）
 *
 * 退出码: 0 = 干净, 1 = 有违规
 */
import { readFileSync, readdirSync, statSync, existsSync } from 'node:fs';
import { join, relative, extname } from 'node:path';

const ROOT = new URL('..', import.meta.url).pathname;
const SRC_DIRS = ['src', 'tools'];
const EXTRA_FILES = ['index.html', 'vite.config.ts'];

/** 去掉注释：/* *\/ 、 // 、 HTML <!-- --> */
function stripComments(text) {
  return text
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .replace(/<!--[\s\S]*?-->/g, ' ')
    .replace(/^\s*\/\/.*$/gm, ' ')
    .replace(/([^:'"`])\/\/[^\n]*$/gm, '$1 ');
}

/** 命中即失败 */
const FORBID = [
  { id: 'ASR 端口', re: /\b8010\b/, why: 'UI 不得直连 ASR' },
  { id: 'TTS 端口', re: /\b8021\b/, why: 'UI 不得直连 TTS' },
  { id: 'KWS 端口', re: /\b8070\b/, why: 'UI 不得直连 KWS' },
  { id: 'GPU 查询', re: /nvidia-smi|GPUtil|pynvml/, why: 'UI 不得读显存' },
  { id: 'supervisor', re: /supervisor/i, why: 'UI 不得访问 supervisor' },
  { id: '进程内文件', re: /voice-agent-kws-status|\/tmp\/voice-agent/i, why: 'UI 不得读后端私有状态文件' },
  { id: '进程名', re: /asr-server|tts-server|tts_server|asr_server/i, why: 'UI 不得感知后端进程' },
  { id: '进程操作', re: /child_process|execSync|\bspawn\(|\bpgrep\b|\bpkill\b|process\.kill/, why: 'UI 不得操作进程' },
];

/** 仅允许出现在这些文件里的模式 */
const FILE_SCOPED = [
  {
    id: 'Gateway 端点',
    re: /\b8000\b|ws:\/\/|wss:\/\//,
    only: ['src/voice/gateway.ts', 'src/voice/webrtc.ts', 'src/main.ts', 'src/avatar/switch.ts', 'vite.config.ts', 'tools/sdk_headless_check.ts', 'tools/serve_dist.mjs'],
    why: 'WS 端点只能定义在 voice/gateway.ts；/api/offer 只能在 voice/webrtc.ts',
  },
  { id: '端口 8090', re: /\b8090\b/, only: ['src/voice/webrtc.ts', 'tools/serve_dist.mjs', 'tools/sdk_headless_check.ts', 'README.md', 'docs/STAGE5.md'],
    why: 'UI 静态托管端口只应出现在托管/自检脚本与麦克风安全提示' },
  { id: '端口 8099', re: /\b8099\b/, only: ['tools/serve_dist.mjs'],
    why: '8099 仅允许 serve_dist 反代到 loopback worker' },
  {
    id: '直接 HTTP',
    re: /\bfetch\s*\(|XMLHttpRequest|axios/,
    only: ['src/voice/webrtc.ts', 'src/avatar/switch.ts'],
    why: 'HTTP 仅允许 TalkSession /api/offer 与同源 /avatar/switch，禁止探测内部服务',
  },
];

const SELF = 'tools/audit_boundary.mjs';

/** 产物层只查这些**字面量**（第三方打包器里的 fetch() 是正常用法，不算违规） */
const DIST_LITERAL = FORBID.filter((r) =>
  ['ASR 端口', 'TTS 端口', 'KWS 端口', 'GPU 查询', 'supervisor', '进程内文件', '进程名', '进程操作'].includes(r.id),
);

function walk(dir, acc = []) {
  for (const name of readdirSync(dir)) {
    if (name === 'node_modules' || name === '.tmp' || name === 'dist' || name === 'public') continue;
    const p = join(dir, name);
    const st = statSync(p);
    if (st.isDirectory()) walk(p, acc);
    else if (['.ts', '.mjs', '.js', '.html'].includes(extname(name))) acc.push(p);
  }
  return acc;
}

const files = [];
for (const d of SRC_DIRS) {
  const abs = join(ROOT, d);
  if (existsSync(abs)) walk(abs, files);
}
for (const f of EXTRA_FILES) {
  const abs = join(ROOT, f);
  if (existsSync(abs)) files.push(abs);
}
// 构建产物：**全部** dist/*.js 只做字面量层检查（含第三方分块）
const distAssets = join(ROOT, 'dist/assets');
const distFiles = [];
if (existsSync(distAssets)) {
  for (const name of readdirSync(distAssets)) {
    if (name.endsWith('.js')) distFiles.push(join(distAssets, name));
  }
}

const findings = [];
let scannedLines = 0;
let distLines = 0;

// ---- 第 1 层：自家源码，严格
for (const f of files) {
  const rel = relative(ROOT, f);
  if (rel === SELF) continue; // 审计器自身的正则字面量不算违规
  const raw = readFileSync(f, 'utf8');
  const text = stripComments(raw);
  const lines = text.split('\n');
  scannedLines += lines.length;
  lines.forEach((line, i) => {
    for (const rule of FORBID) {
      if (rule.re.test(line)) {
        findings.push({ layer: 'src', file: rel, line: i + 1, rule: rule.id, why: rule.why, code: line.trim().slice(0, 100) });
      }
    }
    for (const rule of FILE_SCOPED) {
      if (rule.re.test(line) && !rule.only.includes(rel)) {
        findings.push({ layer: 'src', file: rel, line: i + 1, rule: rule.id, why: rule.why, code: line.trim().slice(0, 100) });
      }
    }
  });
}

// ---- 第 2 层：构建产物（含第三方分块），只查危险字面量
for (const f of distFiles) {
  const rel = relative(ROOT, f);
  const text = readFileSync(f, 'utf8');
  distLines += text.length;
  for (const rule of DIST_LITERAL) {
    const m = rule.re.exec(text);
    if (m) {
      findings.push({
        layer: 'dist', file: rel, line: 0, rule: rule.id, why: rule.why,
        code: `命中 "${m[0]}" @ offset ${m.index}`,
      });
    }
  }
}

console.log('=== 前端边界审计 ===');
console.log(`第1层 源码: ${files.length - 1} 个文件 / ${scannedLines} 行（已去注释）`);
console.log(`第2层 产物: ${distFiles.length} 个 js / ${(distLines / 1024).toFixed(0)} KB（含 pixi/cubism 第三方分块）`);
console.log('');
if (findings.length === 0) {
  console.log('✅ 无违规：UI 未出现任何直连内部服务的调用');
  console.log('   源码层: ASR 8010 / TTS 8021 / KWS 8070 / nvidia-smi / supervisor / 进程文件 / 进程操作 → 0 命中');
  console.log('   产物层: 同样的危险字面量在打包结果（含第三方）中 → 0 命中');
  process.exit(0);
} else {
  console.log(`❌ 发现 ${findings.length} 处违规:`);
  for (const f of findings) console.log(`   [${f.layer}] ${f.file}:${f.line} [${f.rule}] ${f.why}\n     → ${f.code}`);
  process.exit(1);
}
