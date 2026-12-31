# 返工任务：Live2D 嘴型 audio 模式在「第二次播放」后失效

## 实测证据（Hermes 独立探针，注入真实语音 WAV）

- 第 1 轮：`mode=audio`、mouth≈0.394(均) / 0.92(峰)、**rms↔mouth Pearson r=0.849** ✓、静音 10s 全 0 ✓、TTS 结束归 0 ✓、barge-in 56ms 归 0 ✓、页面 4xx=0 / console error=0 ✓
- 第 2 轮：`<audio>` pause + dispatch ended 后再 `play()` → **mode 掉回 procedural**（`final.mode=procedural, source=null`），嘴型不再随音频驱动 → 违反验收「连续两轮不失效」

## 判定根因（按 WebAudio 规范）

`createMediaElementSource(el)` 对同一元素**只能成功一次**。现状是 pause/ended 后解绑、下次 play 再新建
→ 第 2 次抛 `InvalidStateError` 被 catch 后静默降级 procedural。

## 要求

1. `MediaElementSourceNode` **缓存复用**：每元素只建一次，长期保留（pause/ended 不解绑、不重连；只把
   输入视为静音 → 噪声门自然把 mouth 归 0）
2. 只有「切换音频源」时才重建（并把旧节点 disconnect，避免图里堆节点）
3. 保持现有 DSP（噪声门/自适应归一化/30-150ms 平滑）、RMS→ParamMouthOpenY 映射、mode 日志、procedural fallback 全部不变
4. 禁止改后端 / KWS / ASR / TTS / 三态 / Pipecat 核心
5. 改完 `npm run build` + 重启 8090

## 自测（必须给数字）

- 连续 3 轮 `play → 4s → pause → 2s → play`：每轮 `lip.mode === 'audio'`、每轮 mouthMax>0.3
- barge-in 在**正在大声播放时**触发 `store.patch({live2dState:'interrupted'})` → 归零延迟 ms（要求 ≤150ms）
- 重跑后贴出 console 是否还有 `attachAudioElement 失败` 告警
