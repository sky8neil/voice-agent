#!/usr/bin/env node
/**
 * 静态一致性检查：main.ts 里每个 `set('id', …)` 的目标 id 必须在 index.html 中存在。
 *
 * 为什么需要：set() 找不到元素是**静默失败**（渲染函数直接 return），
 * 字段有值但 UI 什么都不显示 —— 施工中就踩过一次（observers 计数字段有值、顶栏没元素）。
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const main = readFileSync(join(root, 'src/main.ts'), 'utf8');
const html = readFileSync(join(root, 'index.html'), 'utf8');

const setIds = [...main.matchAll(/\bset\(\s*'([^']+)'/g)].map((m) => m[1]);
const elIds = [...main.matchAll(/\bel\(\s*'([^']+)'\s*\)/g)].map((m) => m[1]);
const htmlIds = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1]));

const missing = [...new Set([...setIds, ...elIds])].filter((id) => !htmlIds.has(id));

console.log(`index.html 元素: ${htmlIds.size} 个`);
console.log(`main.ts 引用: set() ${setIds.length} 处 / el() ${elIds.length} 处`);
if (missing.length) {
  console.log(`\n❌ 引用了 index.html 中不存在的 id（会静默不显示）:`);
  for (const id of missing) console.log(`   - ${id}`);
  process.exit(1);
}
console.log('\n✅ 全部命中：渲染字段与 DOM 元素一一对应');
