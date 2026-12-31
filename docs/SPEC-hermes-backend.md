# SPEC — Voice Agent 接入本机 Hermes Chat Agent（实现规格）

> 目标：把 `/opt/voice-agent` 的 LLM/聊天后端从「项目内部 OpenAI 兼容 LLM」改为 **Hermes Chat Agent 本身**。
> 用户要求：**优先官方接口、禁止大规模重构、禁止直接操作 Hermes state.db、禁止在项目侧重建记忆/人格**。
> 本规格中的 API 契约**均已实测**（见「已实测事实」），实现时不要臆造字段。

---

## 0. 已实测事实（不要改、不要质疑）

Hermes 侧（本机 chat profile 网关承载的官方 api_server 平台）：

- 基址：`http://127.0.0.1:8642`（仅回环监听，禁止公网）
- 认证：`Authorization: Bearer <HERMES_API_KEY>`
- 健康检查：`GET /v1/capabilities` → 200
- 模型名：**必须传 `"model": "chat"`**
- 会话续接：请求头 `X-Hermes-Session-Id: <id>`；**实测历史从 Hermes state.db 载入，多轮记忆成立**
- 记忆域头（可选）：`X-Hermes-Session-Key`
- 流式（**本项目采用**）：`POST /v1/chat/completions`
  - body: `{"model":"chat","messages":[{"role":"user","content":<TEXT>}],"stream":true}`
  - 响应 `Content-Type: text/event-stream`，OpenAI 兼容 `chat.completion.chunk`
  - 流中**混有自定义事件** `event: hermes.tool.progress` → **必须忽略**
  - 以 `data: [DONE]` 结束
  - 实测时延：role chunk 立即返回；**首个内容 token 约 11–12s**（Hermes agent 固定开销）；随后 ~3s 内吐完
- 非流式：同端点 `stream:false` → 标准 ChatCompletion JSON（`choices[0].message.content`）
- **取消**：客户端断开 HTTP 连接 → Hermes 侧自动 `agent.interrupt()`（官方支持，无需额外接口，**不要**自建取消 API）
- 响应头会回传 `X-Hermes-Session-Id`

关键约束（用户原文）：

- **禁止**直接调用 Hermes 底层使用的模型/OAI Provider API
- **禁止**直接读写 Hermes `state.db` 来模拟消息
- **禁止**在项目侧重新实现 memory retrieval / persona injection / long-term memory / summarization
- **禁止**修改 Hermes 本体

---

## 1. 交付物清单

### 1.1 NEW `gateway/adapters/hermes_chat_agent.py`

窗口：对外是「Hermes Chat Agent 客户端」，用 `httpx`（venv 已有 0.28.1）。

```python
class HermesChatAgentError(RuntimeError): ...

class HermesChatAgentClient:
    def __init__(self, base_url: str, api_key: str, agent: str = "chat",
                 user: str = "sky", timeout: float = 120.0) -> None: ...

    async def health(self) -> tuple[bool, dict]:
        """GET /v1/capabilities；返回 (ok, 摘要dict)。任何异常 → (False, {...})，不抛。"""

    def stream_chat(self, text: str, session_id: str) -> AsyncIterator[str]:
        """异步生成器：逐块 yield 内容增量（仅 delta.content）。

        - POST /v1/chat/completions, stream=True, model=self._agent
        - 头：Authorization / X-Hermes-Session-Id / Content-Type: application/json
        - 只解析 data: 行；忽略 event: 行（hermes.tool.progress 等）
        - data: [DONE] → 结束
        - 非 200 → raise HermesChatAgentError（含状态码与响应片段，禁止打印 key）
        """

    async def chat(self, text: str, session_id: str) -> str:
        """非流式：stream=False，返回 choices[0].message.content。"""
```

要求：

- **绝不发送 system prompt / 人格文本**（人格由 Hermes 提供；发了会「layered on top of core」污染人格）
- 每次请求只发**当前一轮 user 消息**；历史由 Hermes 按 session_id 自己管（不要拼历史，避免双份历史）
- 不得在日志里输出 api_key 或完整响应体中的敏感字段
- 超时：`httpx.Timeout(timeout)`；连接错误、401/403、超时分别给不同 warning 文案

### 1.2 NEW `core/controller/processors/hermes_agent.py`

```python
class HermesChatAgentProcessor(FrameProcessor):
    def __init__(self, client, session_map, *, stream: bool = True,
                 user_text_getter=None, name=None): ...
```

行为（**必须与现有 `FallbackLLMProcessor` 的帧契约完全一致**，见 `voice_agent_stage2.py:339-440`）：

- 收到 `LLMContextFrame`：
  1. `await self.push_frame(LLMFullResponseStartFrame())`
  2. 取本轮用户文本 = `frame.context.messages[-1]`（role == "user"）；取不到则跳过请求
  3. 用 `session_map.get_or_create(voice_session_id)` 拿 Hermes session id
  4. 逐 delta `await self.push_frame(LLMTextFrame(text=delta))`
  5. `await self.push_frame(LLMFullResponseEndFrame())`
- 非 `LLMContextFrame` → 透传（`await self.push_frame(frame, direction)`）
- **打断 / barge-in 语义（关键）**：
  - 收到 `InterruptionFrame`：`generation_id += 1`、`cancel()` 当前请求 task（关闭连接 → 触发 Hermes cancel）、**丢弃旧 generation 的所有后续 delta**，绝不把上一轮文本推给 TTS
  - 每轮请求绑定当时的 `generation_id`；push 前校验 `gen == self._generation_id`，不等则静默丢弃
  - 打断后仍要保证 `LLMFullResponseEndFrame` 不缺失（下游不挂）
- 失败（Hermes 不可达/超时/401）：记 error 日志 + 仍然 push `LLMFullResponseEndFrame()`；**不吞掉整条管线**
- `stream=False` 时走 `client.chat(...)`，一次性 push 一个 `LLMTextFrame`
- 不得触碰 VAD/TTS/状态机

### 1.3 NEW `core/session/hermes_session_map.py`

```python
class HermesSessionMap:
    def __init__(self, path: str, *, strategy: str = "per_user",
                 identity: str = "sky"): ...
    def get_or_create(self, voice_session_id: str) -> str: ...
    def set(self, voice_session_id: str, hermes_session_id: str) -> None: ...
    def load(self) -> None: ...
    def as_dict(self) -> dict: ...
```

要求：

- JSON 持久化，路径由配置给（默认 `/mnt/1T/voice-agent-hermes-sessions.json`，**neilxu 可写**）
- `strategy="per_user"`（默认）：用 `identity`（= Hermes user/sky）作为稳定 key → **跨连接、跨进程重启复用同一 Hermes 会话**（满足「不要每句话创建新 session」）
- `strategy="per_connection"`：按 `voice_session_id` 一一映射
- 原子写（写 `.tmp` 后 `os.replace`）；文件损坏/不存在 → 重建并继续，**绝不抛异常**
- 线程/协程安全（简单 `threading.Lock` 即可）
- **禁止**读写 Hermes state.db；只存 id 映射
- 生成新 id 时用可读前缀（如 `voice_<utc ts>_<6 hex>`）——Hermes 接受调用方自定 session id（已实测）

### 1.4 MODIFY `core/config/loader.py`（小改）

- `DEFAULTS` 增：
  - `"llm.backend": "original"`
  - `"llm.hermes.base_url": "http://127.0.0.1:8642"`
  - `"llm.hermes.agent": "chat"`
  - `"llm.hermes.user": "sky"`
  - `"llm.hermes.timeout": 120`
  - `"llm.hermes.stream": True`
  - `"llm.hermes.session_strategy": "per_user"`
  - `"llm.hermes.session_map_path": "/mnt/1T/voice-agent-hermes-sessions.json"`
- `ENV_MAP` 增：
  - `"llm.backend": ("LLM_BACKEND",)`
  - `"llm.hermes.base_url": ("HERMES_API_BASE",)`
  - `"llm.hermes.agent": ("HERMES_API_AGENT",)`
  - `"llm.hermes.user": ("HERMES_API_USER",)`
  - `"llm.hermes.timeout": ("HERMES_API_TIMEOUT",)`
  - `"llm.hermes.stream": ("HERMES_API_STREAM",)`
  - `"llm.hermes.session_strategy": ("HERMES_SESSION_STRATEGY",)`
  - `"llm.hermes.session_map_path": ("HERMES_SESSION_MAP",)`
- `_INT_KEYS` 增 `"llm.hermes.timeout"`
- **`HERMES_API_KEY` 绝不进 `ENV_MAP`/`DEFAULTS`**（`snapshot()` 会遍历 ENV_MAP → 会把密钥暴露给 doctor）。密钥只在适配器里用 `os.environ.get("HERMES_API_KEY")` 读
- `llm.hermes.stream` 的 "0/false/no" → False 的布尔强制转换（在 `get()` 调用侧或加 `_BOOL_KEYS` 处理）

### 1.5 MODIFY `config/voice.yaml`

新增（注释说明切换方式，默认保持原后端）：

```yaml
# LLM 后端：original = 项目原 provider；hermes = 本机 Hermes Chat Agent（官方 api_server）
llm:
  backend: original
  hermes:
    base_url: http://127.0.0.1:8642
    agent: chat
    user: sky
    timeout: 120
    stream: true
    session_strategy: per_user
    session_map_path: /mnt/1T/voice-agent-hermes-sessions.json
```

### 1.6 MODIFY `.env.example`（**只写占位符，绝不写真密钥**）

```
# ---- LLM 后端切换（original | hermes）----
LLM_BACKEND=original
# Hermes Chat Agent（官方 api_server，仅回环）
HERMES_API_BASE=http://127.0.0.1:8642
HERMES_API_AGENT=chat
HERMES_API_USER=sky
HERMES_API_TIMEOUT=120
HERMES_API_STREAM=true
HERMES_SESSION_STRATEGY=per_user
HERMES_SESSION_MAP=/mnt/1T/voice-agent-hermes-sessions.json
HERMES_API_KEY=__PUT_HERMES_OS_API_SERVER_KEY_HERE__
```

### 1.7 MODIFY `voice_agent_stage2.py`（**最小改动**）

- 新增一个工厂函数（放在文件内合适位置）：

```python
def build_llm_processor():
    """按 llm.backend 选择 LLM 处理器；hermes 初始化失败 → 自动回退原型。"""
```

  - `backend == "hermes"`：构造 `HermesChatAgentClient` + `HermesSessionMap` + `HermesChatAgentProcessor`
  - 任何异常 → `logger.error(...)` 并**返回原 `FallbackLLMProcessor`**（服务必须能起来）
  - `backend == "original"`（或其它值）→ 返回原 `FallbackLLMProcessor`（行为零变化）
  - 启动日志打印当前后端（**不打印密钥**）
- 原 `llm_processor = ...` 的构造处改为调用该工厂（一行）
- **不得**改动管线顺序、其它处理器、VAD/ASR/TTS/KWS/状态机/观察器/生命周期钩子

---

## 2. 硬约束（违反即失败）

- 不修改：ASR、KWS、VAD 参数、TTS 模型、Live2D/VRM/Avatar 抽象、Continuity、OpenViking、Hermes Companion、Git Distribution
- 不修改 Hermes 本体（`/usr/local/lib/hermes-agent/`）
- 不读/写 Hermes `state.db`
- 不在项目侧实现记忆检索/人格注入/摘要
- 不调用 Hermes 底层模型 API
- **不要读取 `/opt/voice-agent/.env` 真值**（含密钥）；测试用 mock 或临时环境变量
- 所有新增代码失败必须降级，语音服务绝不能因接入而起不来
- 不装新依赖（httpx 已在 venv）

---

## 3. 自测要求（harness 必须执行并给出原始输出）

1. `cd /opt/voice-agent && .venv/bin/python -m compileall -q gateway/adapters/hermes_chat_agent.py core/controller/processors/hermes_agent.py core/session/hermes_session_map.py voice_agent_stage2.py core/config/loader.py`
2. 导入检查：`.venv/bin/python -c "import ..."` 各模块
3. `HermesSessionMap` 单元自测（临时目录）：读/写/损坏恢复/幂等 `get_or_create`
4. 配置层自测：`.venv/bin/python -c "from core.config import loader; print(loader.get('llm.backend'), loader.get('llm.hermes.base_url'))"`；并确认 `loader.snapshot()` 中**不含任何 hermes key/密钥**
5. 处理器级集成脚本 `tools/test_hermes_backend.py`（新建）：
   - 用假 key 时：客户端应抛错且处理器**不崩**、仍发出 `LLMFullResponseStartFrame`/`EndFrame`
   - 用真实 key（从进程环境 `HERMES_API_KEY` 读，若无则 skip 并打印 SKIP）时：跑三轮多轮记忆（「你好，你是谁？」→「我刚才说我今天准备去健身。」→「我刚才准备去干什么？」），断言第三轮回复包含「健身」
   - 测试用独立 session id（如 `voice_selftest_<ts>`），测完打印该 id 供人工核对 state.db

**报告要求**：给出每条命令的原始输出（可截断到关键行），并明确写清失败项。
