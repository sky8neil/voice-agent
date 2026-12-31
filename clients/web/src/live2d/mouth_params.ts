/**
 * 把 0..1 张口量映射到具体 Live2D 模型参数。
 *
 * 音频层（LipSync）只产出幅度，不认人物。换 2D 模型时只要 moc 里有
 * 常见嘴部参数之一，嘴型就能继续动；没有则静默跳过，不影响聊天。
 *
 * Cubism 常见命名：
 *   Official / Haru / Natori …  ParamMouthOpenY
 *   部分日系 / VTuber 模型      PARAM_MOUTH_OPEN_Y / MouthOpen
 *   少数                      ParamMouthOpen / Mouth_Open
 */

export type MouthBinding = {
  openId: string;
  formId: string | null;
  ids: string[];
};

const OPEN_CANDIDATES = [
  'ParamMouthOpenY',
  'PARAM_MOUTH_OPEN_Y',
  'ParamMouthOpen',
  'PARAM_MOUTH_OPEN',
  'MouthOpenY',
  'MouthOpen',
  'ParamMouth',
  'ParamA',
];

const FORM_CANDIDATES = [
  'ParamMouthForm',
  'PARAM_MOUTH_FORM',
  'MouthForm',
];

export function listCoreParameterIds(core: unknown): string[] {
  const c = core as {
    getParameterCount?: () => number;
    getParameterId?: (i: number) => string;
    parameters?: { ids?: ArrayLike<string> };
    _parameterIds?: string[];
  };
  const out: string[] = [];
  try {
    const n = c.getParameterCount?.();
    if (typeof n === 'number' && n > 0 && typeof c.getParameterId === 'function') {
      for (let i = 0; i < n; i++) {
        const id = c.getParameterId(i);
        if (id) out.push(id);
      }
    }
  } catch { /* ignore */ }
  if (!out.length && c.parameters?.ids) {
    out.push(...Array.from(c.parameters.ids));
  }
  if (!out.length && Array.isArray(c._parameterIds)) {
    out.push(...c._parameterIds);
  }
  return out;
}

function pick(ids: Set<string>, cands: string[]): string | null {
  for (const c of cands) if (ids.has(c)) return c;
  for (const id of ids) {
    const n = id.toLowerCase().replace(/[_-]/g, '');
    if (n.includes('mouthopen') || n === 'parama') return id;
  }
  return null;
}

export function resolveMouthBinding(ids: string[]): MouthBinding | null {
  const set = new Set(ids);
  const openId = pick(set, OPEN_CANDIDATES);
  if (!openId) return null;
  const formId = FORM_CANDIDATES.find((c) => set.has(c)) ?? null;
  return { openId, formId, ids };
}

/** 探测失败时仍尝试官方默认名（Haru 等标准模型）。 */
export function fallbackMouthBinding(): MouthBinding {
  return { openId: 'ParamMouthOpenY', formId: 'ParamMouthForm', ids: [] };
}
