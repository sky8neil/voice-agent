#!/usr/bin/env node
/**
 * 嘴型参数探测：换 2D 模型时只要 moc 里有常见嘴部 id，就能绑上。
 * 不启动浏览器、不碰 NAS。逻辑与 src/live2d/mouth_params.ts 保持一致。
 */
const OPEN_CANDIDATES = [
  'ParamMouthOpenY', 'PARAM_MOUTH_OPEN_Y', 'ParamMouthOpen', 'PARAM_MOUTH_OPEN',
  'MouthOpenY', 'MouthOpen', 'ParamMouth', 'ParamA',
];
const FORM_CANDIDATES = ['ParamMouthForm', 'PARAM_MOUTH_FORM', 'MouthForm'];

function resolveMouthBinding(ids) {
  const set = new Set(ids);
  let openId = OPEN_CANDIDATES.find((c) => set.has(c)) ?? null;
  if (!openId) {
    for (const id of ids) {
      const n = id.toLowerCase().replace(/[_-]/g, '');
      if (n.includes('mouthopen') || n === 'parama') { openId = id; break; }
    }
  }
  if (!openId) return null;
  const formId = FORM_CANDIDATES.find((c) => set.has(c)) ?? null;
  return { openId, formId };
}

const cases = [
  { name: 'haru / Cubism 官方', ids: ['ParamAngleX', 'ParamMouthOpenY', 'ParamMouthForm'], open: 'ParamMouthOpenY', form: 'ParamMouthForm' },
  { name: '日系大写', ids: ['PARAM_ANGLE_X', 'PARAM_MOUTH_OPEN_Y', 'PARAM_MOUTH_FORM'], open: 'PARAM_MOUTH_OPEN_Y', form: 'PARAM_MOUTH_FORM' },
  { name: '简写 MouthOpen', ids: ['EyeLOpen', 'MouthOpen', 'Brow'], open: 'MouthOpen', form: null },
  { name: '无嘴部参数', ids: ['ParamAngleX', 'ParamBreath'], open: null, form: null },
];

let fail = 0;
for (const c of cases) {
  const got = resolveMouthBinding(c.ids);
  const ok = (got?.openId ?? null) === c.open && (got?.formId ?? null) === c.form;
  if (ok) console.log(`✅ ${c.name} → ${c.open ?? 'null'}`);
  else { fail += 1; console.log(`❌ ${c.name} 期望 ${c.open}/${c.form} 实际 ${got?.openId}/${got?.formId}`); }
}
if (fail) process.exit(1);
console.log('\n✅ 嘴型参数探测：换模型命名仍能绑定');
