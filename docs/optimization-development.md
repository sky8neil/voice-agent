# 语音助手优化开发规格

依据：[语音助手优化清单](optimization-plan.md)。本文是未来实施规格，未实施、未运行或验证；“现有”只表示本次静态阅读仓库所见，不代表部署现场的进程、配置或性能。“首版”是建议的明确设计，不是已经存在的能力；所有阈值需在目标设备实测，达不到时按各任务的失败处理执行，不降低原清单目标来宣布通过。

## 1. 术语、范围和决策

- **音频会话**：一次实际 WebRTC 管线；`session_id` 是服务端分配的活动会话标识。**客户端**：Gateway 观察连接的 `client_id`；重连可能变化，不是用户身份。**轮次**：一次有效用户输入到回答完成或中断，以服务端 `turn_id` 标识；同一会话可有多轮。**逻辑会话**：用于重启后续聊的持久标识，和瞬时音频会话、Hermes 会话 ID 分开。**事件 ID**：客户端为一次意图生成的 UUID，用于去重；重试沿用，新的意图换 ID。
- 范围对应原清单 1～8：手机受信访问和观测、唤醒、资源与空闲、会话、偏好、本地唤醒、界面、APK 决策。Core、ASR、TTS、KWS 保持独立；不增加前端对内部端口或进程的访问。语音、聊天与认证凭据不进入普通审计日志。
- 冲突顺序：用户新明确要求 > 原清单及 Hermes 集成约束 > 本规格的首版建议 > 旧注释和历史部署记录。实施发现既有代码不满足安全前置条件时关闭新能力并报告，不能为凑通路绕过。本文未覆盖的部署选择沿用实际生效配置，不擅自改后端、park、auto_recover 或现有服务管理。
- 对现场部署和外部仓库的写入、重启、开关变更均属未来步骤；先记录当前值和回滚点，再按既有授权执行。本次只写规格。

## 2. 静态基线、入口及配置

### 2.1 现有调用链与边界

1. `voice_agent_stage2.py` 的 `bot()` 生命周期调用 `core/controller/bootstrap.py:boot_stage2()`，后者挂 `gateway/websocket/server.py:build_gateway_router()` 和观察器；`run_bot()` 组装实际音频管线：`transport.input()` → `services/kws/audio_tap.py:KwsAudioTap` → VAD → ASR → `core/controller/processors/user_turn.py:build_user_turn_processor()` → `core/session/state_gate.py:VoiceStateGate` → `UserTurnBridge` → `build_llm_processor()` → `LLMResponsePrinter` → `core/controller/processors/whole_response.py:WholeResponseTextAggregator` → `qwen_tts_service.py:Qwen3TTSService` → avatar tap → `transport.output()`。以运行时选项和实际管线为准，不把观察事件误认为控制动作。
2. `voice_state_machine.py:VoiceStateMachine` 管 `ACTIVE/WARM_IDLE/IDLE`，`handle_wake()` 是 KWS/PTT 的共同入口；`kws_events_client.py:KwsEventsClient` 订阅事件，音频 tap 单独发送 PCM。`note_user_activity()` 与 `_ticker()` 当前基于用户活动和 `time.time()`；`_ticker()` 用同一活动时刻比较两阈值，需保护长回复并统一总空闲口径。`core/gpu_manager/facade.py` 和 `supervisor.py:GpuWorkerSupervisor` 管 ASR/TTS，已有停止、沉降互锁和计划停放相关逻辑，应扩展而非绕过。
3. `core/events/protocol.py` 定义 v1 事件，`core/events/bus.py` 广播，`core/events/observer.py:VoiceEventObserver` 观察帧；`gateway/api/status.py:build_status()` 聚合状态。`gateway/protocol/envelope.py` 与 `gateway/websocket/server.py` 目前只接受 `command.ping/get_status`，`command.wake` 等被保留并拒绝。观察连接不应创建音频管线；`core/session/registry.py:SessionRegistry` 有活动会话及单音频客户端约束。现有 `timestamp` 是 Unix 秒，不能用跨机器墙钟相减计算延迟。
4. 前端 `clients/web/src/main.ts` 装配 `voice/gateway.ts:GatewayClient`、`voice/webrtc.ts:TalkSession`、`ui/adapter.ts:VoiceUIAdapter` 和 `ui/store.ts`；`TalkSession.connect()` 用 `getUserMedia`、WebRTC、`POST /api/offer`，已有静音、音量和 AEC 请求。当前 `main.ts`、`gateway.ts` 和 `webrtc.ts` 默认推导 `:8000`，上线同源代理前须修改。`clients/web/tools/audit_boundary.mjs` 限制网络和内部端口。`clients/web/tools/serve_dist.mjs` 是静态托管及部分代理，不能假定它已具备完整 TLS 鉴权反代。
5. `deploy/systemd/README.md` 和 `deploy/systemd/voice-kws.service` 是历史部署说明/参考，不证明现网当前状态。参考 unit 的 KWS 位于**外部仓库** `/opt/voice-kws`，配置为 `/opt/voice-kws/config/config.yaml`；其模型、阈值及服务协议需现场查证，不能把该路径当成本仓库可编辑文件。TTS 后端是独立服务，`qwen_tts_service.py` 是客户端；服务端是否支持任务取消/确认须核对外部实现，不能仅靠关闭 HTTP 断言停止。FeatherTalk 参考 unit 默认 CPU；`core/config/loader.py` 中设备默认值为 `auto`，实际选择须现场核对。

### 2.2 默认值与生效值

`core/config/loader.py:resolve()` 优先级是进程环境变量（含显式调用 `load_dotenv()` 装入的值）> 可由旧环境变量推导的 endpoint > YAML > `DEFAULTS`；`load_dotenv(override=False)` 不覆盖进程已有变量。`VOICE_CONFIG`/`VOICE_DOTENV` 可改变路径；部分模块还直接读环境变量或启动参数，必须逐入口核对，不能假定所有值都经此加载器。YAML 解析失败可回退上次缓存或默认，记录来源和错误；不要输出密钥。

| 项 | 仓库 YAML / 内置默认 | 现场核对与处理 |
| --- | --- | --- |
| `llm.backend` | `original` / `original` | 查 `LLM_BACKEND` 和 `build_llm_processor()` 实际分支；Hermes 初始化失败现有逻辑可能回退 original，要显式显示实际后端，验收不得把回退当 Hermes 成功 |
| `gpu_supervisor.park` | `all` / `none` | 查 `GPU_SUPERVISOR_PARK`、实际策略及 ASR/TTS 状态；`all` 时不得为了验收自行解除停放 |
| `gpu_supervisor.auto_recover` | `false` / `true` | 查 `GPU_SUPERVISOR_AUTO_RECOVER`；故障恢复遵守实际授权策略 |
| `idle.warm_idle_seconds` / `idle.tts_unload_seconds` | 60 / 600 秒 | 同名内置 60 / 600；还要核对 `KWS_ACTIVE_IDLE_SECONDS`、`ACTIVE_IDLE_SECONDS`、`KWS_WARM_IDLE_SECONDS`、`WARM_IDLE_SECONDS` 与状态机直接读法 |
| `avatar.backend` / FeatherTalk 设备 | 内置 `live2d` / `auto`；参考 unit `--device cpu` | 记录实际 unit、参数、进程和 GPU 占用；CPU 与 GPU 场景分别预算 |
| ASR/TTS/KWS、Gateway | 加载器内置 endpoint 分别 `127.0.0.1:8010/8021/8070`、Gateway 端口 8000 | 核对环境、启动参数、部署反代和实际监听；不直接暴露内部端口 |

实施前用现有 `scripts/voicectl` 提供的 `voicectl status`、`voicectl doctor`（先确认目标环境版本及安装路径支持）及配置加载器非敏感 `snapshot()/resolve()`，结合服务启动参数、unit 和环境来源记录生效值与来源；敏感变量只记录“有/无”，不要打印值。现场地址、证书、账号、设备余量和各延迟均**待实测**。新增功能默认关闭；关闭时维持原行为，配置缺失或无效时禁用写命令并提示，不静默放行。

## 3. 首版参数和安全开关

首版先以表中初值完成计划内功能；开发中进行基本代码、接口检查及第 11 节功能联调和异常恢复验收，不边开发边做真机体验调参。全套计划内功能开发完成并交接后，按 [体验调优手册](optimization-tuning.md) 集中真机实测，再按证据独立微调四项参数。暂缓 APK 是既定范围，不阻塞交接。功能跑通不等于通过体验验收或允许发布；不满足安全、停止确认和对应发布门槛时保持有关开关关闭或按计划降级。

新增非密钥配置统一规划在 `config/voice.yaml`，由 `core/config/loader.py` 提供默认值、类型、校验、来源和读取接口，逐步接入实际消费者；`.env` 用于保管密钥，密钥不写入 YAML 或日志。现有兼容环境变量仍可能覆盖 YAML，进程中已有变量又优先于默认不覆盖的 `.env`；旧模块直接读取环境和启动参数也必须核对，迁移前不得假定统一生效。每次确认分别记录计划值、加载器解析值与来源、实际消费者/外部服务确认的生效值，以及是否需要重载或重启；未接通、未确认时显示“未确认”，不能写成已生效。以下均为新增设计，不是现有键；所有新功能开关默认 `false`。无效范围拒绝启用有关新功能并告警，不改变旧配置。

| 逻辑键 | 首版 | 范围 / 依据与失败处理 |
| --- | --- | --- |
| `feature.gateway_wake`、`feature.turn_metrics`、`feature.idle_fix`、`feature.local_kws`、`feature.long_tts` | false | 单独启停；本地 KWS 依赖鉴权、同源与停发验证；不可用则保持原服务器唤醒 |
| `wake.rate_per_min` / `wake.dedup_seconds` | 6 次/用户/分钟；300 秒 | 1～60；60～3600 秒。令牌桶和去重服务端执行；超限提示稍后重试；同 ID 同结果不再次执行 |
| `reconnect.base_ms` / `cap_ms` / `attempts` | 500 / 30000 / 10 | 100～5000 / 1000～120000 / 1～50；指数退避加 0.8～1.2 随机抖动；到上限显示手动重试，成功后清零 |
| `feedback.slow_ms` | 3000 | 500～30000；持续思考超过此值显示文字，默认不播额外音以避免回声；测得不合适可调整 |
| `tts.max_chars` / `tts.timeout_s` | 200 Unicode 码点 / 120 秒 | 分别允许 100～1000 码点 / 10～600 秒；200 是首版初值，集中实测后按证据调整；锁与服务端停止确认未就绪时不得开启长文本分段 |
| `tts.cancel_confirm_s` / `tts.recovery_attempts` | 10 秒 / 1 次 | 1～60 / 0～3；确认失败保持熔断、纯文本，绝不直接开始下一段；恢复仍受 park 和 auto_recover 策略约束 |
| `gpu.reserve_mib` | 768 MiB | 首版允许 512～1024 MiB，作为余量保护初值而非安全保证；集中实测按峰值和降级情况调整，显存读取失败不启动新合成 |
| `original.recent_turns` / `original.context_chars` | 20 / 24000 码点 | 10～20 / 4000～100000；字符数只是上限代理，还需服从模型 token 上限；摘要失败保留原文并暂停压缩，不丢数据 |
| `local_kws.cache_ms` | 2000 毫秒 | 允许 1000～2000 毫秒；已在上限，不盲增；集中实测验证，覆盖不足则不启用本地方案。缓存仅内存，切换/静音/离开即清除 |
| `kws.server_sensitivity` | `inherit`（继承独立 voice-kws 当前值） | 新增逻辑键；`inherit` 无单位、不发送数值。数值的单位、合法范围及数值增大是否更灵敏由外部实际接口和配置确认，不在本项目臆造；未接通或未读回显示“未确认” |


### 3.1 四项参数的接入

1. **服务器唤醒灵敏度**：首版 `kws.server_sensitivity: inherit`；`core/config/loader.py` 只解析该逻辑键，新增适配层读取独立 voice-kws 的受支持配置/状态接口并返回外部实际值、单位、来源及确认时间。继承时绝不覆盖外部配置；自定义值仅在确认外部接口、范围、数值方向、授权和可回退方法后经该接口或受控部署配置接入，绝不臆造 API 或修改外部仓库。无法读回时显示“未接通/未确认”，保留外部原值并列出该接入阻断；只有申请自定义值时才需要受控写入能力，写入未接通不得声称调节可用。先基本检查继承不会写外部服务；调优比较方法见手册。
2. **`tts.max_chars`**：首版 200 Unicode 码点，范围 100～1000；消费者为整段聚合后的超长切分器。基本检查读取、边界、完整文本及停止确认接口；体验与性能验证见手册。锁或停止确认不足仍须关闭分段，不以参数调整绕过。
3. **`gpu.reserve_mib`**：首版 768 MiB，范围 512～1024；消费者为新合成前的显存保护，不改变既有互锁。基本检查单位、阈值和采样失败降级；场景预算与降级的体验验证见手册。范围不足以安全运行时保持降级并报告，不为发声强行降阈值。
4. **`local_kws.cache_ms`**：首版 2000 毫秒，范围 1000～2000；消费者为手机本地环形缓存。基本检查读取、容量和清理接口；真机验证见手册。首版已达上限，吞字时先排查检测尾点、授权和交接，不盲目增大；当前限制内不能可靠保留开头则不启用本地方案。

这四项各自独立，开发阶段发现接口或安全问题先修复、阻断或降级，不以现场调参代替。口语反馈、调参方向及复测记录统一见 [体验调优手册](optimization-tuning.md)。

## 4. 会话、协议、安全和观测契约

### 4.1 标识和并发

首版新增持久 `conversation_id`（UUID），绑定已认证用户；连接时授权后映射到活动 `session_id`，不把两者混用。每次有效输入生成 `turn_id`（UUID），在 ASR 最终文本进入 `UserTurnBridge` 时原子建立；手动唤醒只改变监听状态，不创建轮次。插话完成旧轮次标为 `interrupted` 后，新有效输入创建新轮次。每轮另有递增 `generation`，所有合成和播放片段携带它，客户端及输出链路只接受当前 generation。

首版同一用户/逻辑会话同时只允许一个音频所有者；其他 Gateway 连接为 observer，不能通过连接数量创建额外管线。音频所有者断线释放租约后才能重连；第二端直接返回 `AUDIO_BUSY`，不自动抢占。Gateway 观察连接与音频连接需由服务端认证主体及短期绑定令牌关联，不能信任客户端自报 `client_id`。会话关闭、用户切换或授权过期撤销租约；并发更新用同一会话锁，断线重试不能复制轮次。

### 4.2 Gateway 协议（新增，现有 v1 默认仍只读）

不改变现有 envelope 顶层 `type/timestamp/session_id/client_id/request_id/protocol_version/data` 类型；`timestamp` 为 Unix 秒。服务端 handshake 的 `data.capabilities.commands` 仅在开关、鉴权和后端就绪均满足时额外公布 `command.wake`，旧客户端继续使用 v1 安全命令；前端 `commands.ts` 的保留命令拦截只对有 capability 的 wake 精确放行，其余仍拒绝。新增字段均可选；旧版 `events.ts:parseFrame()` 会把未知事件类型归为 unknown 并计数，不能假定它静默忽略。新增 `turn.phase` 只发给明确声明支持该能力的新连接；旧连接继续接收原有事件。旧服务没有 capability 时按钮禁用，不发送。

首版例子（均为设计格式，不是现有接口）：

```json
{"type":"command.wake","request_id":"req-unique","data":{"event_id":"3b7b9a6e-a1f2-4fc9-bd34-67e1bf743100","session_id":"sess-current","source":"manual"}}
{"type":"command.reply","timestamp":1735689600.0,"session_id":"sess-current","client_id":"cli-current","request_id":"req-unique","protocol_version":1,"data":{"ok":true,"data":{"event_id":"3b7b9a6e-a1f2-4fc9-bd34-67e1bf743100","result":"accepted"}}}
{"type":"turn.phase","timestamp":1735689600.0,"session_id":"sess-current","client_id":null,"request_id":null,"protocol_version":1,"data":{"turn_id":"turn-uuid","seq":3,"phase":"thinking","elapsed_ms":320}}
```

`event_id`、`session_id` 为非空字符串（UUID 和当前服务端会话 ID，长度均 ≤128）；`source` 为 `manual|local_kws`，手动按钮只能发送 `manual`。`request_id` 仅配对应答，不用于幂等；同用户、会话、event_id 的规范化请求体相同返回首次结果，内容不同返回 `ID_CONFLICT`。去重缓存服务端有界（每用户最多 1024 条、300 秒），并以会话锁原子检查和执行；容量满时拒绝新命令而非逐出未到期项。重启后丢失缓存时旧 session 失效、不得重放；未建立当前音频会话返回 `NO_SESSION`。手动入口调用受控适配器后在 Core 调 `VoiceStateMachine.handle_wake(source, keyword)`，不得调用未鉴权的旧 `/trigger/wake` 代替安全入口。

`command.reply.data` 维持现有 `ok`、`error` 字符串并新增可选 `code`、`retry_after_ms`；建议码：`UNAUTHENTICATED`、`FORBIDDEN`、`ORIGIN_DENIED`、`FEATURE_DISABLED`、`NO_SESSION`、`AUDIO_BUSY`、`MUTED`、`RATE_LIMITED`、`ID_CONFLICT`、`INVALID_ARGUMENT`、`UNAVAILABLE`。不泄露内部地址或凭据；未授权握手拒绝，授权失败记录匿名主体散列、时间、动作、结果、事件 ID、会话 ID、来源地址（遵守日志保留策略），不记录音频、正文、Cookie 或 token。

鉴权为**新增前置能力**：首版由受信同源反代提供登录会话，采用 `Secure; HttpOnly; SameSite=Strict` Cookie，服务端验证会话、精确 Origin 和目标会话所有权；WS 握手及 `/api/offer` 同样检查，拒绝跨源及缺失 Origin 的浏览器控制请求。信任身份头仅来自受控反代，直连 Core 不可从外网访问且反代必须清除客户端同名头。认证服务、凭据签发与证书部署需按现场设施实现；缺失时只保留原本地只读模式，禁止开启控制或对外开放 offer。会话过期断开或拒绝命令；安全审计白名单只增加具体受控入口，禁止扩大对任意 `fetch()`、内部端口的许可。

### 4.3 状态、时间和日志

修改 `core/events/protocol.py` 的事件枚举和校验白名单、`observer.py`、`bootstrap.py`、Gateway 的逐连接能力过滤和 `gateway/api/status.py`：快照增加 KWS 事件连接、音频 tap 连接、最近收音时间及 TTS `planned_sleep|ready|fault|unknown`；缺数据返回 `unknown/null`，不能用 WebSocket 已连代替 KWS 监听。新增 `turn.phase` 的 `phase=awake|listening|recognizing|thinking|synthesizing|playing|done|interrupted|error`，按 `turn_id` 单调 `seq` 去重；允许跳阶段，重连以服务端快照的当前轮次和序号为准，旧事件丢弃。各阶段有故障码与最后成功阶段；观察总线丢包不影响对话，快照用于恢复，不能把观测事件用于真实控制。

服务端以单调时钟记录同进程各阶段的开始/结束，日志另记 UTC 墙钟、进程启动 ID、conversation/session/turn 和 seq；客户端用 `performance.now()` 记录提示音发出和远端音频开始播放，不能跨机器直接减墙钟。问完到听见首字的验收用同一台录音设备同时录入用户话尾和实际扬声器首字，人工或波形标注后相减；仅播放事件是近似值，不能冒充听到首字。唤醒延迟同理，从唤醒词尾到提示音起点。服务端细分 ASR、后端首 token、聚合结束、TTS 请求/首 PCM、浏览器播放事件；报告各自时钟及不可归因间隙，重叠环节不相加伪造总耗时。Hermes 文档 11～12 秒为历史记录，未来须独立测量。

前端在 `ui/store.ts` 保存连接、权限、静音、KWS、轮次 phase 和错误分栏；`ui/adapter.ts` 唯一解释事件，`main.ts` 渲染。连接断开显示连接错误并保留最后阶段；快照恢复后清除过期错误，正常休眠显示待命。思考超过 3000 ms 显示“正在思考”，完成/中断立即清除；不默认额外播放声音。播放自动播放失败需显式提示用户点击恢复。

## 5. 任务 A：手机访问和受控手动唤醒（清单 1、2 前置）

1. 反代配置作为**新建部署文件**，现场确认可信域名及证书后，由同源 HTTPS `/<静态资源>` 转 `voice-web-live2d`，`/gateway/ws` 以 WSS 升级转 Gateway，`/api/offer` 转 Core；保留请求体、升级头、超时和身份信息。外网只开放 TLS 入口；内部服务和旧控制路径限制本机或受信网络。WebRTC 媒体走 ICE/UDP，不会自动被 HTTPS 代理：记录手机可达的 ICE 地址、防火墙及实际网络；现有 `iceServers: []`，跨网不能直连时先部署受控 TURN 并实测，不能宣称仅有反代即已打通。证书需被手机正常信任，不用不安全浏览器标志作为验收。
2. 修改 `clients/web/src/main.ts`、`voice/gateway.ts:toWsUrl()`、`voice/webrtc.ts:offerUrl()` 默认使用 `location.origin` 的同源 `/gateway/ws`、`/api/offer`；WS 将 `https:` 转 `wss:`。生产禁用任意 query URL 覆盖，开发覆盖仅显式开关且限定白名单。代理和 Core 都验证鉴权、Origin；校验真实媒体连接而不止 HTTP 200。
3. 依第 4 节新增受控 wake、身份绑定、审计与能力协商；状态机调用与幂等检查在一个受控调度流程内，失败不报 accepted。新增前端按钮复用静音状态；音频会话不存在、未授权、静音或连接中断时禁用并解释。更新 `clients/web/tools/audit_boundary.mjs` 精确规则和协议测试，所有旧保留命令继续拒绝。
4. 回退：关 `feature.gateway_wake`，不再发布 capability 并拒绝写命令；保留只读事件和原唤醒。证书、鉴权或反代故障时关闭新入口，不回退到不安全远程访问。

## 6. 任务 B：独立 KWS、外放与重连（清单 2）

- 从外部 `/opt/voice-kws` 的实际配置和协议记录基线、模型版本、阈值，首版继承现值；开发期间完成接口检查与功能联调，交接后才按体验调优手册及外部服务授权范围独立调参，逐次备份，其他参数不变。`kws_events_client.py:KwsEventsClient.run/_dispatch`、`services/kws/audio_tap.py:KwsAudioTap._sender/_pump` 分别统计事件及音频连接，暴露各自状态与最后真实音频时间；重试按第 3 节，断线后手动重试重置计数。避免为复用而重复建立订阅或音频副本。
- KWS 唤醒和手动唤醒汇入同一 `handle_wake()`；在受控层给同一次事件去重，只有状态确认接受时前端响一次提示音。提示音播放失败单独提示。音频 tap 的丢包和订阅中断可观测，不得阻塞主链路。
- `TalkSession.connect()` 已请求 `echoCancellation: true`、`noiseSuppression: true`、`autoGainControl: false`；记录浏览器 `getSettings()` 的实际结果，不假定请求一定生效。复用 Pipecat 的 `build_user_turn_processor()` 原生中断；首版不完全屏蔽播报期输入。若外放误触发，先对照耳机与 AEC 能力，再评估保守门控和阈值；门控必须以真实插话不被吞掉为验收条件，不能简单禁用插话。
- 真机样本、漏听与误唤醒比较及目标见 [体验调优手册](optimization-tuning.md)，不把开发期间的功能冒烟当作性能达标。

## 7. 任务 C：TTS、显存、插话和空闲（清单 3）

### 7.1 合成与取消

`WholeResponseTextAggregator.process_frame()` 当前等整段 LLM 结束后输出一次 TOKEN 聚合；`Qwen3TTSService.run_tts()` 调独立服务流式返回 PCM，默认初始缓冲 1000 ms。保留普通回答这一行为，禁止逐句发送；首段提前合成只留给独立实验，首版关闭。

`feature.long_tts=true` 且停止确认协议已验证时，聚合完成后以 Unicode 码点计算长度，令 L 为实际生效的 `tts.max_chars`（首版 200）；≤L 一次请求，>L 从当前位置最多取 L，优先在末尾向前 min(40, L−1) 码点内寻找句末标点，其次逗号或空白，否则在字符边界切分；切分不删字、不重复，不拆 Unicode 组合字符，无法安全切分则降级文本并记录原因。最后一段可短于 L−40；此算法采用 200 作为首版初值；集中实测自然度、开口和峰值后仅在有证据时调整。禁止逐 token/逐句队列。

新增每个 TTS 服务实例唯一异步锁，从提交到服务端确认任务停止期间持有；每段附 `turn_id/generation/task_id`。正常请求流结束且服务端确认完成后释放；用户插话先停止本地播放、递增 generation、清队列并请求取消，拒绝旧 generation 的迟到音频。超时同样取消。**关闭客户端连接、HTTP 结束或健康检查成功都不足以证明服务端任务停止**：首版需要外部 TTS 支持按 task ID 取消并可查询终态；若无此能力，只有通过受控 supervisor 确认旧进程退出且显存沉降、按策略重新就绪才可解除熔断。停止或恢复未获授权、未确认或超过 10 秒时继续锁定新合成、文本降级并提示；绝不为恢复擅自改变 park/auto_recover。异常最多按第 3 节重试，清理不能阻塞用户输入。

### 7.2 显存与状态机

按体验调优手册记录各场景的 GPU 占用和最低空闲。`reserve_mib=768` 是首版初值，实际最低余量未达或采样不可用则拒绝新 TTS 并输出文本；不得以此数值保证 OOM 不发生。恢复要满足服务端任务终态、互锁解除、连续 30 秒可用显存达到预算、健康检查成功且现行策略允许，再由用户请求或受控策略恢复；失败保留纯文本。外部 worker 恢复次数受限，计划休眠与故障明确区分。

改 `voice_state_machine.py` 现有状态机和调用点：增加同一轮次的忙碌集合（listening、recognizing、thinking、synthesizing、playing、pending；打断清理亦为忙碌），计时用 `time.monotonic()`。新用户活动清除空闲起点；最后一个忙碌标志清除、且无待播时设 `idle_since`。轮次失败必须在 finally 清理；若播放结束确认未知，保持忙碌并报错，不能盲目卸载。ticker 比较同一个 `idle_since`：≥60 s 进入 WARM_IDLE 并保留唤醒，≥300 s 仅 original 满足历史阈值时触发一次摘要，≥600 s 进入 IDLE 并按既有 facade 请求卸载 TTS；新活动取消尚未开始的摘要，摘要本身受版本校验。阈值以总空闲而非串行相加，ticker 精度及误差需记录。IDLE 唤醒按现有受控策略按需拉起；计划停止不触发故障恢复；park all 仍优先，不能保证发声时在 UI 提示。

## 8. 任务 D：会话持久化和偏好（清单 4、5）

- `core/session/hermes_session_map.py:HermesSessionMap` 已用 JSON 原子替换保存映射，默认 `per_user`，按 `per_connection` 时绑定方式不同；`core/controller/processors/hermes_agent.py` 与 `gateway/adapters/hermes_chat_agent.py` 为 Hermes 接入。只发本轮新消息，续接使用同一映射；不在 voice-agent 侧摘要、复制 Hermes 记忆、读写其 `state.db`。本轮请求超时且服务端是否已处理未知时标记 `uncertain`，禁止自动重发造成重复，显示人工确认/新轮次入口；Hermes 支持的幂等或查询能力必须先核实。
- original 首版新增 `core/session/conversation_store.py`，SQLite 单写事务，存 `conversation(id, owner, backend, version, updated_at)`、`turn(id, conversation_id, ordinal, user_text, assistant_text, status, created_at)`、`summary(conversation_id, through_ordinal, text, version)`；状态 `pending|completed|interrupted|failed|uncertain`，轮次 ID 唯一、`(conversation_id,ordinal)` 唯一。写入有效用户文本后才提交外部请求，结果完成或中断原子更新；崩溃后的 pending 标 uncertain，不自动重放。存储路径为部署配置指定的私有数据目录，目录 0700、文件 0600，备份和磁盘权限单独管控；写入失败提示并禁止声称可续聊，不能悄悄覆盖。
- original 构造上下文时保留最近 20 轮原文和较早摘要，上限默认 24000 字符且还要校验目标模型 token 上限；系统指令、当前轮次不被摘要吞掉。5 分钟空闲仅在超过上限且自上次摘要有新完成轮次时，将早于最近 20 轮且未摘要的范围送摘要；生成后以 conversation version 和范围做乐观校验，在一个事务更新摘要及覆盖游标。失败、超时、并发新消息或版本变化不覆盖旧摘要/原文，稍后重试；原文默认仍持久保存，构造上下文时按游标排除，避免重复。若最近 20 轮本身超模型上限，提示超长并拒绝该请求，不静默删除用户输入。
- 明确请求记住的偏好：先核对 Hermes 官方可用 API 和授权，能力缺失则标为不可用，不自行复制 Hermes 记忆；original 可新增 `preference(id, owner, key, value, updated_at, version)`，受相同身份及权限保护。新增 Gateway 受控 CRUD 能力需单独 capability、CSRF/Origin、审计和同样默认关闭；首版只对显式确认的长期设置写入，临时要求不写。删除 original 偏好时事务删除并使内存缓存失效；删除会话须清理原文、摘要、索引和缓存，备份按明确保留期清除。Hermes 删除需通过其官方能力并报告完成范围；无法删除备份或外部记忆时如实提示，不能宣称彻底删除。普通日志不存内容：现有 `qwen_tts_service.py:run_tts()` 会记录文本片段，应在实施时移除或默认脱敏，并检查 ASR、LLM 和异常日志；保留元数据建议 30 天、可配置，过期删除，隐私策略需部署前确认。

## 9. 任务 E：手机本地唤醒实验（清单 6）

只在前台亮屏、安全上下文实验；开发前先完成任务 A/B 的授权接口等基础依赖，开发中须在受控环境完成模式切换、鉴权和缓存交接功能联调；服务器模式真机基线与本地模式体验对比在交接后集中实测。`feature.local_kws` 默认关；开发时选定候选模型、检查许可和接口，固定版本、hash、加载超时与资源上限；小米 12S 兼容性在交接后集中真机验证，验证前保持该功能对外关闭；受控联调不等于真机兼容已验证。模型不可用则提示用户选择服务器模式或停用；不自动开始上传麦音。

需新增 `clients/web/src/voice/local_kws.ts`、AudioWorklet 采集器和受控音频桥接（服务端放在 Gateway/Core 边界），扩展 `TalkSession`。现有 `MediaStreamTrack.enabled=false` 可能发送静音 RTP，不能证明“停发”；首版候选用 `RTCRtpSender.replaceTrack(null)` 暂停麦音发送而保留接收与连接，在该浏览器实际抓包及 `getStats()` 证明无音频载荷上行；若浏览器仍发送音频载荷或连接无法恢复则实验失败，不采用。RTCP/连接保活控制包可以存在，报告分别计数。

推荐时序：①用户选择本地模式并同意缓存；停止实时上行，Worklet 仅本地环形保存最近 `local_kws.cache_ms` 毫秒 PCM（首版 2000 ms；单声道 16 kHz、16-bit 时约 64 KB，实际重采样和上限校验），本机模型推理。②检测时冻结含检测时刻的缓存并持续收集最多 2 秒后续音频，生成 event ID，调用第 4 节 `source=local_kws`；请求/授权期间只在内存保存。③服务端检查所有权、模式、静音与事件并返回一次性短期票据，只有接受后才允许绑定本轮音频；失败、超时、静音或切后台立即清空缓存，不上传。④采用新建的受控二进制 WebSocket 路径 `/gateway/audio-preroll`：同源鉴权、Origin 和一次性票据绑定用户/会话/事件，协议首帧声明格式、采样率、总字节数与起始序号；服务端上限 128 KB、5 秒内接收、严格序号和去重，只接受一个事件一次，拒绝过期或超限。只上传检测结果标记的唤醒词尾后的内容，若模型无法可靠标注尾部则以包含词尾的最短重叠区为候选并由 ASR 去重实验验证；不能可靠防吞字时不启用。⑤服务端按序将预录 PCM 注入该会话的唯一 ASR 输入，再切换到恢复的 WebRTC 实时轨；必须建立音频序号/切换屏障确保不重、不乱序、不漏数据，接收 ack 后客户端清空缓存。此桥接是新增能力，不能假装现有 WebRTC 已可插入缓存；若无法实现无缝交接，保持实验关闭。

模式切换采用服务端会话锁：先停旧检测和旧上传，再确认新模式就绪后提交；失败回到停发的安全状态并询问用户，不自动切换服务器上传。断线丢票据和缓存，重新授权；隐藏页面、锁屏、麦克风静音或权限撤销停止检测并清除缓存。同场性能、资源及采用标准见体验调优手册；未通过前保持默认关闭。

## 10. 任务 F：界面与 APK（清单 7、8）

`clients/web/src/ui/adapter.ts` 将服务端阶段映射到 `ui/store.ts`，`main.ts` 和 `clients/web/index.html` 渲染待命、倾听、思考、说话和故障；Live2D 继续读取 store，不直接控制服务。手机竖屏把静音、手动唤醒、设置放在易触及位置，显示当前唤醒方式及待机是否上传音频；不重复实现现有音量、静音及重连组件。键盘可达、按钮有文字标签；错误有可操作提示。

APK 暂不开发。仅在记录了具体息屏唤醒需求、网页前台方案不足且用户决定投入后，单独评估安卓后台权限、系统限制、耗电、重连与隐私；不 root、不加硬件。未来原机息屏原型需完成三小时稳定、长期待机、重启记忆恢复、耗电发热记录后再决定。

## 11. 开发完成功能验收与交接

### 11.1 完成定义与分级

**全套计划内开发完成**要求：按第 5～10 节实现并在授权的受控环境跑通各计划功能的端到端联调；关键异常可按本规格恢复或安全降级；功能验收全部通过，且无未解决的重大阻断缺陷。只完成代码、接口桩或单元检查不能称为完成。开发联调可以使用隔离环境、模拟设备和可控外部依赖，不做分阶段真机体验调参；这些结果不证明性能、真机兼容或可发布。

- **阻断**：主对话或计划功能无法跑通、数据丢失/重复、未授权操作、隐私泄露、无法停止的合成仍可并发、异常后不能恢复/安全降级、错误地标记成功，或测试前置条件缺失。停止交接该功能，先修复；安全/隐私问题立即关闭相关能力，不能用调参绕过。
- **非阻断**：不影响功能正确性、安全与数据完整性且有明确影响范围的界面瑕疵或待优化体验。记录问题、影响、临时措施、负责人和复验条件；如妨碍核心流程则升为阻断。不得把未知严重性默认列为非阻断。
- **外部或可选能力**：真实 Hermes 记忆管理、外部 TTS 停止确认、独立 KWS 配置接口、手机本地唤醒和实际设备/网络等，受可用性与授权限制。仅模拟通过时写“模拟联调通过，真实接口/设备未验证”，保持相关功能默认关闭或安全降级，不得写成真实能力完成。计划内功能必需的真实外部服务接口未接通时整体状态为“开发未完全完成，有阻断”，可以交付已完成部分用于审阅，但不得通知“全套开发完成”或进入全套调优；目标手机兼容性、生产网络和体验指标属于后续真机验证，不因尚未实测而倒置为联调前置条件，相关能力在验证通过前保持对外关闭；暂缓的 APK 不属于当前计划内交付，不构成阻断。若用户以后明确调整范围，按新范围重新列出完成与未完成项，未验证能力仍不得发布。

### 11.2 功能联调步骤与通过标准

在隔离环境使用首版初值及必要的模拟器/受控服务，临时启用待测开关；每项记录输入、可观察结果及证据，完成后恢复开关。代码、接口检查和必要的功能联调均在开发阶段执行，不在此阶段反复测性能、调四项参数。

| 范围 | 操作 | 功能通过标准 |
| --- | --- | --- |
| 配置与连接 | 检查 YAML、环境覆盖和来源；建立同源认证连接、offer 和音频链路；拒绝权限再恢复 | 生效值及来源可核对；成功收发音频，权限失败有提示，恢复后可重新连接；密钥不输出 |
| Gateway 和手动唤醒 | 建立音频会话，重复发送相同事件、跨源/未授权/过频请求，第二音频客户端尝试连接 | 合法意图只执行一次，非法请求拒绝并审计，第二端不抢占；旧客户端只读可用、边界审计通过 |
| KWS、状态与重连 | 用受控事件和音频检查服务器唤醒、提示、状态与最后收音；模拟断线、超过重试上限并手动恢复 | 音频与事件状态分别准确；一次唤醒一次提示，断线可见，恢复后可再次监听；不把连接等同监听 |
| 对话、TTS 与插话 | 完成短问短答、超长回答、播报插话；模拟超时、取消未确认、低显存、服务退出及恢复 | 普通回答整段流式，超长串行；插话停旧音且丢弃迟到数据；无终态确认不启动下一段，必要时纯文本并可按策略恢复，不改 park |
| 空闲与记忆 | 使用可控时钟检查忙碌保护和 1/5/10 分钟；各实际支持的后端保存、打断、重启续接及偏好增删改 | 播放/思考及清理期间不误休眠；仅 original 按条件摘要；会话不重复、不丢数据，Hermes 只发本轮且不自建摘要，删除与失败状态如实反馈 |
| 本地唤醒和界面 | 在受控环境检查模式切换、鉴权、缓存、预录与实时交接、静音/后台清理；检查竖屏状态和操作接口 | 未授权无缓存上传，授权后有序无重放；停发方式、权限撤销和失败回退可观测；界面能提示故障。真实手机停发、兼容及体验另行实测 |

注入断网、ASR/TTS 故障、存储失败及计划休眠各至少一次；核对恢复或规定降级，另按功能需要做重连、重复请求、会话中断复验。运行适用的基本构建、类型、接口及 `clients/web/tools/audit_boundary.mjs` 检查，并先阅读 `clients/web/tools/stage5_acceptance.sh` 的依赖与副作用，确认隔离且获授权后才在联调环境使用。不能证明外部服务真正停止时，必须保持 TTS 熔断，不得声称该能力已完成。

### 11.3 修复、复验与交接材料

发现阻断缺陷时记录复现条件、预期/实际、影响和脱敏证据；修复后重跑失败步骤及其直接关联的正常、异常和安全路径，直至通过。非阻断问题附责任人与后续处理，不掩盖。功能交接包至少包含版本/变更清单，环境与实际后端、首版参数和配置来源，功能验收逐项结果与时间，异常恢复及边界检查证据，外部依赖和真机未验证清单，未解决问题分级、开关状态和回退方案；不包含音频、正文或密钥。事实不足标“未测/阻断”，不得推断通过。

满足 11.1 且交接材料齐全后，主动通知用户“计划内功能已完成联调，接下来会集中实测体验和稳定性；四项参数已有首版值，我会结合您的使用场景按需调整”，并按 [体验调优手册](optimization-tuning.md) 收集场景。若有阻断，只报告完成部分、未验证范围和下一步，不发全套完成通知。

## 12. 调优、发布与回退边界

功能验收通过后，依 [体验调优手册](optimization-tuning.md) 在授权的隔离环境进行集中真机实测、独立调参和长时体验验收。测试临时启用相关开关，结束恢复原状态；不得扩大鉴权、Origin、隐私、停发或取消确认边界。

**发布另设门槛**：实际目标环境的安全、真实外部依赖与对应体验验收均通过，才按依赖逐项启用；未通过或未经验证的功能保持关闭或规定降级。调优结果及发布/回滚证据由手册负责记录；恢复原版本或配置前确认数据兼容并保护已有会话，禁止为了恢复清空用户数据或擅自改变 park、auto_recover。暂缓 APK 不阻碍网页版本的合格交付。
