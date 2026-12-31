#!/opt/voice-agent/.venv/bin/python3
"""Stage 4 自检（统一配置 + voicectl 管理入口）

    /opt/voice-agent/.venv/bin/python tools/stage4_check.py

检查项
  1. 配置层：voice.yaml 可解析 / 优先级 env>yaml>default / 缺失时回落默认不抛异常
  2. voicectl 可用性：status / doctor / logs 均能正确工作
  3. 生命周期边界（静态源码审计）：TTS 只走 facade，绝不 kill / 绝不 systemctl
  4. dry-run 零副作用：restart/stop --dry-run 前后 Core PID 不变
  5. Gateway 只读状态路由 /gateway/status
  6. Stage 3.3 零生成守卫（静态）
  7. 启动命令未被篡改（与生产历史上完全一致的 argv）

**刻意不做**：在测试端口再起一个 Controller。
        第二个 controller = 第二个 supervisor → 会重复探测甚至拉起第二个 TTS 实例，
        直接违反「禁止出现第二个 TTS 实例」。Stage 4 也没有改变 Controller 启动方式，
        因此不需要该验证（见 deploy/systemd/README.md 第五节）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
VENV = REPO / ".venv" / "bin" / "python"
VOICECTL = REPO / "scripts" / "voicectl"
sys.path.insert(0, str(REPO))

R: list = []


def add(name: str, ok: bool, detail: str = "", warn: bool = False) -> None:
    R.append({"name": name, "status": "PASS" if ok else ("WARN" if warn else "FAIL"),
              "detail": detail})


def run(args: list, timeout: int = 120) -> tuple:
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, cwd=str(REPO))
    return p.returncode, p.stdout + p.stderr


def py(code: str, timeout: int = 60, env: dict | None = None) -> tuple:
    e = dict(os.environ)
    if env:
        e.update(env)
    p = subprocess.run([str(VENV), "-c", code], capture_output=True, text=True,
                       timeout=timeout, cwd=str(REPO), env=e)
    return p.returncode, (p.stdout + p.stderr).strip()


def http(url: str, timeout: float = 6.0) -> tuple:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read(300000).decode("utf-8", "ignore")
    except Exception as e:  # noqa: BLE001
        return 0, f"{type(e).__name__}: {e}"


# ---------------------------------------------------------------- 1 配置层
def check_config() -> None:
    from core.config import loader as cfg
    cfg.load_dotenv()
    flat = cfg.load_yaml(use_cache=False)
    add("1.1 voice.yaml 可解析", len(flat) >= 20, f"{len(flat)} 键 {cfg.yaml_path()}")

    for key, want in (("gateway.port", 8000), ("asr.port", 8010),
                      ("tts.port", 8021), ("kws.port", 8070),
                      ("idle.warm_idle_seconds", 60), ("idle.tts_unload_seconds", 600)):
        got = cfg.get_int(key, -1)
        add(f"1.2 {key}", got == want, f"= {got} (期望 {want})")

    # 优先级 env > yaml
    code = (
        "import os;os.environ['GATEWAY_PORT']='19999';"
        "from core.config import loader as c;"
        "print(c.resolve('gateway.port'))"
    )
    rc, out = py(code)
    add("1.3 优先级 env > yaml", rc == 0 and "19999" in out and "env" in out, out[:110])

    # 缺失配置 → 回落默认，不抛异常
    rc, out = py(
        "from core.config import loader as c;"
        "print(c.get('gateway.port'), c.get('nope.deep.key', 'FALLBACK'))",
        env={"VOICE_CONFIG": "/nonexistent/voice.yaml"},
    )
    add("1.4 配置缺失不致命", rc == 0 and "FALLBACK" in out, f"rc={rc} {out[:90]}")

    # .env 不存在也不致命
    rc, out = py(
        "from core.config import loader as c;"
        "print('ok', c.get('asr.endpoint'))",
        env={"VOICE_DOTENV": "/nonexistent/.env", "VOICE_CONFIG": "/nonexistent/v.yaml"},
    )
    add("1.5 .env 缺失不致命", rc == 0 and "ok http" in out, f"rc={rc} {out[:90]}")

    hr = cfg.health_report()
    add("1.6 配置自检报告", hr["yaml_exists"] and hr["yaml_keys"] > 0,
        f"exists={hr['yaml_exists']} keys={hr['yaml_keys']} errors={len(hr['errors'])}")


# ---------------------------------------------------------------- 2 voicectl 可用
def check_voicectl() -> None:
    add("2.1 voicectl 存在且可执行", VOICECTL.exists() and os.access(VOICECTL, os.X_OK),
        str(VOICECTL))
    rc, out = run([str(VENV), "-m", "py_compile", str(VOICECTL)])
    add("2.2 语法编译", rc == 0, out.strip()[:80] or "OK")

    rc, out = run([str(VOICECTL), "status"])
    ok = rc == 0 and "Voice Core" in out and "Gateway" in out and "launch_count" in out
    add("2.3 voicectl status", ok, f"rc={rc}")

    rc, out = run([str(VOICECTL), "status", "--json"])
    okj = False
    try:
        d = json.loads(out)
        okj = {"voice_state", "asr", "tts", "kws", "gpu"} <= set(d)
    except Exception:  # noqa: BLE001
        pass
    add("2.4 voicectl status --json", rc == 0 and okj, f"rc={rc}")

    rc, out = run([str(VOICECTL), "doctor"], timeout=180)
    n_fail = len(re.findall(r"\[FAIL\]", out))
    msum = re.search(r"总结: (\w+)", out)
    add("2.5 voicectl doctor", rc == 0 and n_fail == 0,
        f"rc={rc} FAIL={n_fail} 总结={msum.group(1) if msum else '?'}")

    for tgt in ("core", "tts", "asr", "kws"):
        rc, out = run([str(VOICECTL), "logs", tgt, "-n", "2"])
        bad = "Traceback" in out or "不存在" in out
        add(f"2.6 voicectl logs {tgt}", rc == 0 and not bad, f"rc={rc} {len(out.splitlines())} 行")


# ---------------------------------------------------------------- 3 边界审计
def check_boundaries() -> None:
    raw = VOICECTL.read_text(encoding="utf-8")
    # 只审计**代码行**：剥掉 # 注释与三引号文档，避免误报（注释里会讨论 kill TTS 这件事）
    code_lines = []
    in_doc = False
    for ln in raw.splitlines():
        s = ln.strip()
        if s.count('"""') == 1 or s.count("'''") == 1:
            in_doc = not in_doc
            continue
        if in_doc or s.startswith("#"):
            continue
        code_lines.append(ln.split("#", 1)[0])
    code = "\n".join(code_lines)

    # 所有 worker 启停都必须走 facade 路由
    facade_hits = len(re.findall(r"/control/gpu-worker/(start|stop)/", code))
    add("3.1 TTS/ASR 启停走 facade", facade_hits >= 2, f"{facade_hits} 处调用控制路由")

    # 不允许对任何进程用 pkill/killall（尤其 TTS）
    bad_kill = re.findall(r"\b(pkill|killall)\b[^\n]*", code, re.I)
    add("3.2 绝不 kill TTS 进程", not bad_kill,
        f"命中={bad_kill}" if bad_kill else "代码中无 pkill/killall；kill 仅 SIGTERM Core")

    # 不允许用 systemctl 管理 TTS（代码行里 systemctl 参数不得含 tts）
    bad_sys = [ln.strip() for ln in code.splitlines()
               if re.search(r"systemctl", ln) and re.search(r"tts", ln, re.I)]
    add("3.3 绝不用 systemctl 管 TTS", not bad_sys, f"命中={bad_sys}" if bad_sys else "无")

    # kill 只允许出现在 Core（SIGTERM 优雅停机）
    kills = [ln.strip() for ln in code.splitlines() if re.search(r"os\.kill\(", ln)]
    ok = len(kills) > 0 and all("SIGTERM" in k for k in set(kills)) and len(set(kills)) == 1
    add("3.4 os.kill 仅用于 Core SIGTERM", ok, f"{len(kills)} 处: {set(kills)}")

    # restart 不得触碰 ASR/KWS/TTS
    m = re.search(r"def cmd_restart.*?(?=\ndef |\Z)", raw, re.S)
    body = m.group(0) if m else ""
    body_code = "\n".join(ln.split("#", 1)[0] for ln in body.splitlines())
    risky = [w for w in ("start/tts", "stop/tts", "start/asr", "stop/asr", "systemctl")
             if w in body_code]
    add("3.5 restart 不碰 TTS/ASR/KWS", not risky, f"发现={risky}" if risky else "仅操作 Core")

    # 明确声明 TTS 不随 start 启动
    mstart = re.search(r"def cmd_start.*?(?=\ndef |\Z)", raw, re.S)
    sbody = (mstart.group(0) if mstart else "")
    sbody_code = "\n".join(ln.split("#", 1)[0] for ln in sbody.splitlines())
    add("3.6 start 不启动 TTS", "TTS：不启动" in sbody and "start/tts" not in sbody_code,
        "start 路径不含 start/tts")


# ---------------------------------------------------------------- 4 dry-run 零副作用
def check_dry_run() -> None:
    def core_pids() -> list:
        rc, out = py(
            "from core.config import loader as c;c.load_dotenv();"
            "import subprocess,os;"
            "print(' '.join(str(p) for p in "
            "[int(x) for x in subprocess.run(['pgrep','-f',str(c.get('controller.proc_pattern'))],"
            "capture_output=True,text=True).stdout.split()]))"
        )
        return out.split() if rc == 0 else []

    before = core_pids()
    run([str(VOICECTL), "restart", "--dry-run"])
    run([str(VOICECTL), "stop", "--dry-run"])
    run([str(VOICECTL), "start", "--dry-run"])
    after = core_pids()
    add("4.1 dry-run 零副作用", before == after and len(before) >= 1,
        f"Core PID {before} -> {after}")

    # stop 不带 --yes 必须零动作
    rc, out = run([str(VOICECTL), "stop"])
    add("4.2 stop 无 --yes 零动作", "未执行任何动作" in out and core_pids() == before,
        "要求显式确认")


# ---------------------------------------------------------------- 5 Gateway 路由
def check_gateway() -> None:
    st, body = http("http://127.0.0.1:8000/gateway/status")
    ok = st == 200
    keys = {}
    if ok:
        try:
            keys = json.loads(body)
        except Exception:  # noqa: BLE001
            ok = False
    add("5.1 /gateway/status 200", ok and keys.get("ok") is True, f"HTTP {st}")
    need = {"gateway", "core", "workers", "sessions", "gpu"}
    add("5.2 含 sessions/workers/gpu", need <= set(keys), f"缺={need - set(keys)}")
    sess = keys.get("sessions") or {}
    add("5.3 session/client 可读", "clients_total" in sess and "sessions_total" in sess,
        f"clients={sess.get('clients_total')} sessions={sess.get('sessions_total')}")

    st2, _ = http("http://127.0.0.1:8000/gateway/health")
    add("5.4 /gateway/health 未受影响", st2 == 200, f"HTTP {st2}")

    # 只读：不带参数、GET 只有读语义
    st3, _ = http("http://127.0.0.1:8000/gateway/status")
    add("5.5 幂等只读（连查两次同 200）", st3 == 200, f"HTTP {st3}")


# ---------------------------------------------------------------- 6/7 守卫
def check_guards() -> None:
    sup = (REPO / "core" / "gpu_manager" / "supervisor.py").read_text(
        encoding="utf-8", errors="ignore")
    add("6.1 TTS 探针 = health_ready",
        'deep_probe=_env("TTS_DEEP_PROBE", "health_ready")' in sup, "零生成默认值")
    add("6.2 tts_speech 已硬禁用", '"tts_speech"' in sup and "已禁用" in sup, "含禁用分支")

    # 启动 argv 与生产一致
    from core.config import loader as cfg
    cfg.load_dotenv()
    cmd = str(cfg.get("controller.launch_cmd"))
    same = ("voice_agent_stage2.py" in cmd and "-t webrtc" in cmd
            and "--host 0.0.0.0" in cmd and "--port 8000" in cmd)
    add("7.1 启动命令与生产一致", same, cmd[:100])
    rc, out = run([str(VOICECTL), "restart", "--dry-run"])
    add("7.2 dry-run 展示同一 argv", "-t webrtc" in out and "--port 8000" in out, "未改启动方式")


def main() -> int:
    for fn in (check_config, check_voicectl, check_boundaries,
               check_dry_run, check_gateway, check_guards):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            add(f"{fn.__name__} 异常", False, f"{type(e).__name__}: {e}")

    fails = [r for r in R if r["status"] == "FAIL"]
    warns = [r for r in R if r["status"] == "WARN"]
    print("=" * 78)
    print(f"Stage 4 自检  ({len(R)} 项)")
    print("=" * 78)
    for r in R:
        print(f"[{r['status']:4}] {r['name']:<32} {r['detail']}")
    print("-" * 78)
    print(f"PASS={len(R) - len(fails) - len(warns)}  WARN={len(warns)}  FAIL={len(fails)}"
          f"  →  {'✅ ALL PASS' if not fails else '❌ FAIL'}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
