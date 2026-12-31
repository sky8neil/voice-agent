# voice-agent 部署与 systemd 说明（Stage 4）

> 本目录**只做归档与说明**，Stage 4 **不改变任何部署方式**。
> 现行生产部署 = 混合式：KWS 是 systemd，其余是「控制器自管」。

## 一、当前生产部署现状（2026-09-11 实测）

| 组件 | 进程 | 启动方式 | 端口 | systemd? | 谁负责生命周期 |
|---|---|---|---|---|---|
| **Voice Core / Gateway** | `voice_agent_stage2.py` | `voicectl start/restart`（内部：`su - neilxu -c '…python -u voice_agent_stage2.py -t webrtc --host 0.0.0.0 --port 8000'`）| 8000 | ❌ 非 systemd（**刻意保留**） | 人工 / voicectl |
| **ASR** | `vllm serve`（Qwen3-ASR）| 由 **GpuWorkerSupervisor** 经 facade 拉起 | 8010 | ❌ 非 systemd | facade → supervisor（**独立进程，不并入 Core**）|
| **TTS** | `tts-server`（qwentts-cpp Q8）| 由 **GpuWorkerSupervisor** 经 facade 按需拉起 | 8021 | ❌ 非 systemd | facade → supervisor（**按需**生命周期）|
| **KWS** | `voice-kws` | **systemd**（`/etc/systemd/system/voice-kws.service`）| 8070 | ✅ systemd | systemd |
| **Web UI + Live2D** | `node serve_dist.mjs 8090` | **systemd（系统级）** `voice-web-live2d`（2026-09-13 19:32 由 user 级升级）| 8090 | ✅ systemd | systemd（`User=neilxu`）|

### 关键点：三个 **不是** 一个进程
ASR / TTS / KWS 始终是**独立进程**，Core 只是它们的编排者：
```
Core(controller, :8000) ──facade──► GpuWorkerSupervisor ──spawn──► ASR(:8010) / TTS(:8021)
        │
        └──(只读订阅)──► KWS(:8070, systemd, CPU)
```
> Stage 4 明确禁止「把 ASR/TTS/KWS 合并进一个进程」，也禁止 voicectl 直接 kill 它们。

## 二、为什么 Controller 暂时不 systemd 化（Stage 4 决定）

用户在 Stage 4 的规定：
> 「不强制把当前非 systemd controller 立刻 systemd 化」「本阶段优先做统一管理入口，不要顺手大改部署方式」

因此 Stage 4 的做法是：
1. 保留现有启动方式**逐字不变**（`su - neilxu -c …`），只是把它**从人脑记忆搬进 `config/voice.yaml`** 的 `controller.launch_cmd`；
2. 由 `voicectl start/restart/stop` 统一调用；
3. 未来若要 systemd 化，用本目录的 `.example` 模板，**且必须先在测试端口验证**（见下）。

## 三、文件清单

| 文件 | 作用 | 是否生效 |
|---|---|---|
| `voice-kws.service` | **现行稳定 unit 的只读参考副本**（真身在 `/etc/systemd/system/`）| 归档；**不要用此文件覆盖生产** |
| `voice-agent-controller.service.example` | 未来可选：把 Controller 交给 systemd | ❌ **未启用**，仅模板 |
| `README.md` | 本文件 | 文档 |

## 四、KWS（唯一 systemd 组件）—— 运维命令

```bash
systemctl status voice-kws
voicectl logs kws -f            # 等价 journalctl -u voice-kws -f
voicectl start                  # 若未运行 → systemctl start voice-kws
voicectl stop --kws --yes       # 显式停机时才停 KWS
```
**Stage 4 不修改该 unit 的任何字段**（User/Group/ExecStart/加固项全部原样）。

## 五、Controller 若将来要 systemd 化（**本阶段不执行**）

必须先做的验证（硬要求：先在测试端口验证，不影响生产）：

```bash
# 1) 在测试端口起一份，确认能正常 boot 且不抢生产端口
cd /opt/voice-agent && .venv/bin/python -u voice_agent_stage2.py \
    -t webrtc --host 127.0.0.1 --port 8099
# 2) 确认 /gateway/health 与 /gateway/status 均 200
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8099/gateway/health
# 3) 确认 ASR/KWS PID 未被影响，再杀掉测试实例
```
只有 1–3 全通过后，才允许把 `.example` 模板安装到 `/etc/systemd/system/`。

## 六、回滚

Stage 4 新增文件全部是**新增**，未改动既有部署：
```bash
# 代码备份（Stage 4 改动前的版本）
ls /opt/voice-agent-backup-stage4/
# 回滚单文件
cp /opt/voice-agent-backup-stage4/server.py /opt/voice-agent/gateway/websocket/server.py
```

---

## 七、Web UI + Live2D 静态托管（2026-09-13）

原先 `:8090` 是手工 `node tools/serve_dist.mjs 8090`，进程掉了页面就没了。
2026-09-13 19:32 由 **NAS 本机 root** 升级为**系统级 systemd**（此前因 neilxu 无 sudo，只能先做用户级）。

| 文件 | 作用 | 是否生效 |
|---|---|---|
| `voice-web-live2d.service` | **系统级 unit**（真身 `/etc/systemd/system/`，`User=neilxu`） | ✅ **enabled + active**（2026-09-13 19:33 实测：`/`、cubism core、`assets/index-*.js`、`models/haru/*.json` 全 200；restart 后仍 200） |
| `voice-web-live2d.user.service` | 用户级 unit（无 root 时的退路） | ⏹ 已 `disable --now`（避免抢 8090），保留备查 |
| `install-voice-web-live2d-system.sh` | 一键升级脚本（停用户级 → 拷 unit → `enable --now` → curl 验收） | ✅ 已执行（2026-09-13 19:32） |

```bash
systemctl status voice-web-live2d          # 系统级（root / 普通用户均可查）
systemctl restart voice-web-live2d
journalctl -u voice-web-live2d -f
curl -sI http://127.0.0.1:8090/ | head -5
```

**开机自启已闭环**：`WantedBy=multi-user.target` + `multi-user.target.wants/` 软链，**不再依赖 neilxu 登录**；
`Linger=yes`（脚本顺带打开）只是兜底，非必需。

> **Web 正式服务一律用系统级 `systemctl`**：
> ```bash
> systemctl status  voice-web-live2d
> systemctl restart voice-web-live2d
> journalctl -u voice-web-live2d -f
> ```
> **禁止** `systemctl --user`（用户级同名单元会被同时拉起，**抢 8090**）。

回滚到用户级：
```bash
systemctl disable --now voice-web-live2d
rm /etc/systemd/system/voice-web-live2d.service && systemctl daemon-reload
sudo -u neilxu XDG_RUNTIME_DIR=/run/user/1000 systemctl --user enable --now voice-web-live2d
```

不 Requires Core：页面是观察端，Core 挂了仍能开（只是没事件）。

---

## 八、FeatherTalk Avatar Worker（2026-09-13）

`voice-avatar-feathertalk` 是**独立进程/独立 venv** 的数字人推理 worker（SPEC §7/§14），
监听 `:8099`，向浏览器输出 MJPEG。它**不**并入 Core、**不**碰 ASR/LLM/TTS/KWS 主链路。

| 文件 | 作用 | 是否生效 |
|---|---|---|
| `voice-avatar-feathertalk.service` | **系统级 unit**（`User=neilxu`，CPU、`MemoryMax=4G`） | ⏳ 归档；安装见文件头注释 |

```bash
# 安装（NAS 本机 root）
ss -lntup | grep 8099                      # 先复核端口空闲
cp /opt/voice-agent/deploy/systemd/voice-avatar-feathertalk.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now voice-avatar-feathertalk

# 运维
systemctl status voice-avatar-feathertalk
systemctl restart voice-avatar-feathertalk
journalctl -u voice-avatar-feathertalk -f
curl -s http://127.0.0.1:8099/health
```

关键点：
- `ExecStart` 用 `/opt/feathertalk/.venv/bin/python`（**不是** `/opt/voice-agent/.venv`）；默认 `--device cpu`，保护 P4 上的 ASR。
- 只写 `/opt/voice-agent-data/avatars`（`ReadWritePaths`）。
- **不监听 8090**、**不 Requires Core**；`voice-web-live2d.service` 字段不变。
- 详细切换/回滚见 `docs/feathertalk-avatar-profiles.md`。
