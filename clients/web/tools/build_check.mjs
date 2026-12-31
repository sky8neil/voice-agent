#!/usr/bin/env node
/**
 * 把两个 Node 侧测试脚本各打成单文件 ESM（Node 可直接运行）。
 *   node tools/build_check.mjs
 * 需要 bundling 的原因：被测模块是 TypeScript。
 *   ① tools/sdk_headless_check.ts  —— 真实 SDK × 真实 Gateway
 *   ② tools/adapter_event_test.ts  —— 合成事件 × 前端解读层
 */
import { build } from 'esbuild';

const ENTRIES = [
  ['tools/sdk_headless_check.ts', '.tmp/sdk_check.mjs'],
  ['tools/adapter_event_test.ts', '.tmp/adapter_test.mjs'],
];

for (const [entry, outfile] of ENTRIES) {
  await build({
    entryPoints: [entry],
    bundle: true,
    platform: 'node',
    format: 'esm',
    target: 'node18',
    outfile,
    logLevel: 'warning',
    sourcemap: false,
  });
  console.log(`[build_check] ${entry} → ${outfile}`);
}
