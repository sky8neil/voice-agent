# 任务：Live2D 修 cdi3.json 404 + 嘴型升级为真实 TTS 音频振幅驱动

> 执行者：opencode（-m opencode-go/glm-5.3-flash）。规范与验收由 Hermes 提供，实现后必须自测并给出数字。

## 0. 已核实事实（不要重复探测，直接依此施工）

- 前端源码：`clients/web/src/**`（Vite + TS）。静态产物 `clients/web/dist/` 由
  `clients/web/tools/serve_dist.mjs` 在 **8090** 端口提供（当前进程：`node tools/serve_dist.mjs 8090`）。
- 本页面是**纯 WS 观察者**：只连 `:8000/gateway/ws`（`src/voice/gateway.ts`），**无 RTCPeerConnection、无麦克风**。
- 嘴型现状：`src/live2d/lip_sync.ts` 已有 `AudioContext` + `AnalyserNode` 骨架，类型
  `LipSyncMode = 'audio' | 'procedural'`，但**页面里没有任何音频源** → 永远走 procedural。
- `index.html` 已预留隐藏元素 `<audio id="tts-audio">`；`src/main.ts:170-179` 挂了一个
  `play` 监听但**内部是空的**（`void g;` 什么都不做）。
- TTS 音频由后端经 WebRTC 在**客户端页**播放，Live2D 页当前**拿不到**该音频。
- **404 根因**：`clients/web/public/models/haru/haru_greeter_t03.cdi3.json` 与
  `clients/web/dist/models/haru/haru_greeter_t03.cdi3.json` 内容都是 109 字节的 jsDelivr 报错文本：
  `Couldn't find the requested file /test/assets/haru/haru_greeter_t03.cdi3.json in guansss/pixi-live2d-display.`
  —— 即**坏文件**（非 JSON）；`haru_greeter_t03.model3.json`（public 与 dist 两份）里
  `FileReferences` 引用了它。

## 1. 任务 A：修 404

1. **删除** 上述两个坏 `haru_greeter_t03.cdi3.json`。
2. 在 `public/` 与 `dist/` 两份 `haru_greeter_t03.model3.json` 中**移除对该 cdi3 的引用**
   （`FileReferences` 里指向 `haru_greeter_t03.cdi3.json` 的条目）。
3. **不得造假 JSON**（不要自己编一份 cdi3 内容）；**不要改模型主体**（moc3/纹理/动作/表情不动）。
4. 若 `model3.json` 里该引用在字段名上有歧义，保留其它字段原样，只删该条目。

## 2. 任务 B：真实音频振幅驱动嘴型

**音频源（按优先级，实现成一个可插拔的 source 层）**
1. 同页音频：`<audio id="tts-audio">`（`srcObject` 或 `src`+播放中）或任何可用的
   `MediaStream`（含 `MediaStreamAudioSourceNode` / 元素 `captureStream()`）；
2. 拿不到时：提供 UI 开关（“捕获播放中的 TTS 音频”），用
   `navigator.mediaDevices.getDisplayMedia({ audio: true })` 捕获“正在播放 TTS 的标签页/窗口”音频，
   拿到 MediaStream 后同样走 AnalyserNode（须用户手势触发，失败要给明确提示，不得静默失败）；
3. 都拿不到 → 继续用 procedural（**必须保留**）。

**信号处理**
- 时域 RMS（可选叠加语音带 300–3400Hz 能量），**noise gate**（静音期自适应底噪，如 RMS 低于
  底噪 + 6dB 视为静音）；**normalize**（自适应峰值/百分位增益，避免小声张不开）；**smoothing**
  （attack ~30ms / release ~150ms 的单极平滑，避免抖动）。
- 映射到**模型真实嘴部参数**（`adapter.setMouthOpen` → `ParamMouthOpenY` 等，沿用现有写入路径）；
  小声小张嘴、大声大张嘴、静音闭到 0。
- **barge-in**：收到 `assistant.interrupted` / `tts.speaking(stop)` → **立即归零**（≤100ms），
  不要被 release 平滑拖尾。
- 日志/可观测：UI `#l2d-lipsync`、console、`lipTelemetry.mode` 三处都要能看出 `mode=audio|procedural`，
  并在切源时打一条明确日志（含源类型：element/stream/displayMedia）。

**禁止改动**：KWS / ASR / TTS 模型、ACTIVE/WARM_IDLE/IDLE 三态逻辑、Pipecat 核心、情绪/表情系统、
phoneme/viseme、后端任何服务。

## 3. 交付与自测（必须给数字，不许只写“已实现”）

- 改完 `src/**` 后必须 `npm run build`（在 `clients/web/`），并**重启 8090**
  （`node tools/serve_dist.mjs 8090`），否则 8090 仍是旧产物。
- 逐项自测并给出实测：
  1. 长句：mouth 随真实音量变化（给出 RMS 与 mouth 的对应/相关系数，或 max/median 分离度）
  2. 停顿：停顿期 mouth 均值 < 说话期均值的 40%
  3. TTS 结束：mouth 归 0
  4. barge-in：≤150ms 内 mouth=0
  5. 静音 10s：mouth 全程 0
  6. 连续两轮不失效
  7. 加载模型：无 404、无 JSON 解析错误、模型正常渲染
- 可用现有 `clients/web/tools/*.mjs` 与 playwright 探针；**不要改后端**。
- 报告格式：① 404 根因与处置 ② 修改文件清单 ③ 音频来源与降级链 ④ RMS→mouth 映射参数
  ⑤ fallback 状态 ⑥ 上述 7 项实测结果（含未完成项与原因）。
