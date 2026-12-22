#!/usr/bin/env python3
"""
Emergent QA Replay & Trace Web Console (dashboard.py)
Unified Zero-CLI visual control panel for BOTH Unity Games & Web Apps:
  - Unity Game Mode: launch any Unity executable via HTTP bridge, record H.264 .mp4 video
    with burned-in Chinese HUD / 4-line red diagnosis cards / 2D mini-radar, run 0-token
    Unity replays, inspect 2D tactical radar trace replay, and close the auto-fix/verify loop.
  - Web Browser Mode: original browser-use 1.0 + emergent_agent + Playwright replay & trace.zip.
  - Shared Closed-Loop Ticket Pool (memory/bugs_store.json): auto-dispatch to DSH/Claude/Codex
    or desktop agent claim (/api/bugs/next), auto-verify on notify-fixed, bounce back up to 3 rounds.

Run: py -3 scripts/dashboard.py --port 39899
"""

import argparse
import json
import mimetypes
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from unity_sandbox_pool import UnitySandboxPool


def _load_dotenv():
    env_p = Path(__file__).resolve().parent.parent / ".env"
    if not env_p.exists():
        return
    for raw in env_p.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

SKILL_ROOT = Path(__file__).resolve().parent.parent
CASES_DIR = SKILL_ROOT / "cases"
RUNS_DIR = SKILL_ROOT / "runs"
REPLAY_PY = SKILL_ROOT / "scripts" / "replay.py"
EMERGENT_PY = SKILL_ROOT / "scripts" / "emergent_agent.py"
BROWSER_USE_PY = SKILL_ROOT / "scripts" / "browser_use_agent.py"
UNITY_AGENT_PY = SKILL_ROOT / "scripts" / "unity_agent.py"
UNITY_REPLAY_PY = SKILL_ROOT / "scripts" / "unity_replay.py"
UNITY_TRACE_HTML = SKILL_ROOT / "scripts" / "unity_trace_viewer.html"
BUGS_STORE = SKILL_ROOT / "memory" / "bugs_store.json"
BUGS_LOCK = threading.Lock()
MAX_FIX_ROUNDS = 3

JOBS = {}
JOB_SEQ = 0
JOB_LOCK = threading.Lock()
REPO_QUEUES: dict[str, queue.Queue] = {}
QUEUE_LOCK = threading.Lock()
LIVE_FIXER_CFG = {"fixer": "desktop", "repo_dir": ""}
UNITY_POOL = UnitySandboxPool(max_slots=3)


def resolve_repo_dir(bug_url: str, requested_repo: str) -> str:
    req = (requested_repo or "").strip()
    return req or LIVE_FIXER_CFG["repo_dir"] or os.getcwd()


def list_cases():
    CASES_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for p in sorted(CASES_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            items.append({
                "file": p.name,
                "name": data.get("name", p.stem),
                "target_type": data.get("target_type", "web"),
                "steps": len(data.get("steps", [])),
                "has_teardown": bool(data.get("teardown")),
                "bugs_count": len(data.get("bugs_discovered", [])),
            })
        except Exception as e:
            items.append({"file": p.name, "name": p.stem, "target_type": "web", "steps": 0, "error": str(e)})
    return items


def list_runs():
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for d in sorted([x for x in RUNS_DIR.iterdir() if x.is_dir()], key=lambda x: x.stat().st_mtime, reverse=True)[:30]:
        trace = d / "trace.zip"
        unity_trace = d / "emergent_trace.jsonl"
        report_p = d / "report.json"
        vid_dir = d / "video"
        videos = []
        if vid_dir.exists():
            videos = sorted(list(vid_dir.glob("*.mp4")) + list(vid_dir.glob("*.webm")))
        shots = sorted([f.name for f in d.glob("*.png")])
        report = None
        bugs_hit = 0
        fails = 0
        steps_done = 0
        target_type = "unity" if (unity_trace.exists() or "-unity" in d.name) else "web"
        if report_p.exists():
            try:
                report = json.loads(report_p.read_text(encoding="utf-8-sig"))
                if report.get("target_type"):
                    target_type = report["target_type"]
                res = report.get("results", [])
                steps_done = len(res)
                bugs_hit = sum(1 for r in res if r.get("status") == "BUG_REPRODUCED")
                fails = sum(1 for r in res if r.get("status") == "FAIL")
            except Exception:
                pass
        vid_name = f"video/{videos[0].name}" if videos else None
        vid_ext = videos[0].suffix.lstrip(".") if videos else "mp4"
        items.append({
            "id": d.name,
            "case": report.get("case", d.name) if report else d.name,
            "target_type": target_type,
            "bug_id": report.get("bug_id", "") if report else "",
            "fixed": report.get("fixed") if report else None,
            "has_trace": trace.exists(),
            "has_unity_trace": unity_trace.exists() and unity_trace.stat().st_size > 0,
            "video": vid_name,
            "video_ext": vid_ext,
            "shots": shots,
            "steps_done": steps_done,
            "bugs_hit": bugs_hit,
            "fails": fails,
        })
    return items


def _spawn_job(label: str, cmd: list, kind: str = "browser", on_done=None, cwd: str | None = None, env: dict | None = None, stdin_text: str | None = None):
    global JOB_SEQ
    with JOB_LOCK:
        JOB_SEQ += 1
        jid = f"job-{JOB_SEQ}"
        if kind == "cli":
            start_msg = f"正在后台启动命令行任务: {label} ..."
        elif kind == "unity":
            start_msg = f"正在启动 Unity 游戏内核与录屏引擎: {label} ..."
        else:
            start_msg = f"正在启动独立浏览器: {label} ..."
        JOBS[jid] = {"id": jid, "kind": kind, "running": True, "case": label, "pid": None, "logs": [start_msg], "exit_code": None}

    done_ev = threading.Event()

    def runner():
        proc = subprocess.Popen(
            cmd,
            cwd=cwd or None,
            env=env,
            stdin=subprocess.PIPE if stdin_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        with JOB_LOCK:
            JOBS[jid]["pid"] = proc.pid
        if stdin_text is not None and proc.stdin is not None:
            try:
                proc.stdin.write(stdin_text.encode("utf-8"))
                proc.stdin.flush()
            except Exception:
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
        assert proc.stdout is not None

        def drain():
            try:
                for raw_line in iter(proc.stdout.readline, b""):
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    with JOB_LOCK:
                        LOGS = JOBS[jid]["logs"]
                        LOGS.append(line)
                        if len(LOGS) > 250:
                            JOBS[jid]["logs"] = LOGS[-250:]
            except Exception:
                pass

        dt = threading.Thread(target=drain, daemon=True)
        dt.start()
        rc = proc.wait()
        dt.join(timeout=1.5)
        try:
            proc.stdout.close()
        except Exception:
            pass
        with JOB_LOCK:
            JOBS[jid]["running"] = False
            JOBS[jid]["exit_code"] = rc
            JOBS[jid]["logs"].append(f"=== 任务结束 (exit_code={rc}) ===")
        done_ev.set()
        if on_done:
            try:
                on_done(rc, jid)
            except Exception:
                pass

    threading.Thread(target=runner, daemon=True).start()
    verb = {"cli": "已在后台拉起命令行任务", "unity": "已拉起 Unity 录屏测试任务"}.get(kind, "已拉起独立浏览器")
    return True, f"{verb}「{label}」({jid})", done_ev


def _spawn_unity_slot_job(label: str, source_exe: str, build_cmd_fn, attach: bool = False):
    """Allocate a lightweight junctioned sandbox slot (or bypass when attach=True),
    sync latest DLLs, assign non-overlapping bridge ports, run the Unity job, and release slot on exit."""
    if attach:
        cmd = build_cmd_fn(None)
        ok, msg, _ = _spawn_job(label, cmd, kind="unity")
        return ok, msg

    global JOB_SEQ
    with JOB_LOCK:
        JOB_SEQ += 1
        jid = f"job-{JOB_SEQ}"
        JOBS[jid] = {
            "id": jid,
            "kind": "unity",
            "running": True,
            "case": label,
            "pid": None,
            "slot_id": None,
            "logs": [f"正在为「{label}」分配空闲 Unity 沙盒槽位并同步最新 DLL..."],
            "exit_code": None,
        }

    def runner():
        slot = None
        try:
            slot = UNITY_POOL.acquire(source_exe, label=label, job_id=jid, timeout=1800.0)
            if not slot:
                with JOB_LOCK:
                    JOBS[jid]["running"] = False
                    JOBS[jid]["exit_code"] = -1
                    JOBS[jid]["logs"].append("=== 等待空闲沙盒槽位超时 ===")
                return

            with JOB_LOCK:
                JOBS[jid]["slot_id"] = slot["id"]
                JOBS[jid]["case"] = f"[槽位{slot['id']}] {label}"
                JOBS[jid]["logs"].append(
                    f"已分配槽位 #{slot['id']} ({slot['slot_dir']}) | 端口={slot['emergent_port']}/{slot['dev_port']}/{slot['cli_port']}"
                )

            cmd = build_cmd_fn(slot)
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
            )
            with JOB_LOCK:
                JOBS[jid]["pid"] = proc.pid
            assert proc.stdout is not None

            def drain():
                try:
                    for raw_line in iter(proc.stdout.readline, b""):
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        with JOB_LOCK:
                            LOGS = JOBS[jid]["logs"]
                            LOGS.append(line)
                            if len(LOGS) > 250:
                                JOBS[jid]["logs"] = LOGS[-250:]
                except Exception:
                    pass

            dt = threading.Thread(target=drain, daemon=True)
            dt.start()
            rc = proc.wait()
            dt.join(timeout=1.5)
            try:
                proc.stdout.close()
            except Exception:
                pass
            with JOB_LOCK:
                JOBS[jid]["running"] = False
                JOBS[jid]["exit_code"] = rc
                JOBS[jid]["logs"].append(f"=== 槽位 #{slot['id']} 任务结束 (exit_code={rc}) ===")
        except Exception as exc:
            with JOB_LOCK:
                JOBS[jid]["running"] = False
                JOBS[jid]["exit_code"] = -1
                JOBS[jid]["logs"].append(f"=== 槽位启动异常: {exc} ===")
        finally:
            if slot is not None:
                UNITY_POOL.release(slot["id"])

    threading.Thread(target=runner, daemon=True, name=f"unity-slot-{jid}").start()
    return True, f"已提交多窗口 Unity 任务「{label}」({jid})，自动分配独立沙盒槽位与端口"


def start_replay(case_file: str, slow: int, headless: bool, exe_override: str = ""):
    target = CASES_DIR / Path(case_file).name
    if not target.exists():
        return False, f"用例不存在: {case_file}"
    try:
        meta = json.loads(target.read_text(encoding="utf-8-sig"))
    except Exception:
        meta = {}
    if meta.get("target_type") == "unity":
        src_exe = exe_override or meta.get("exe") or os.environ.get("QUESTPOOL_UNITY_EXE", "")

        def _build_replay_cmd(slot):
            cmd = [sys.executable, str(UNITY_REPLAY_PY), str(target), "--slow", str(slow)]
            if slot:
                cmd.extend([
                    "--exe", slot["exe_path"],
                    "--emergent-port", str(slot["emergent_port"]),
                    "--dev-port", str(slot["dev_port"]),
                    "--cli-port", str(slot["cli_port"]),
                    "--slot-id", str(slot["id"]),
                ])
            elif exe_override:
                cmd.extend(["--exe", exe_override])
            if headless:
                cmd.append("--headless")
            return cmd

        return _spawn_unity_slot_job(f"Unity回放 {target.name}", src_exe, _build_replay_cmd, attach=False)

    cmd = [sys.executable, str(REPLAY_PY), str(target), "--slow", str(slow), "--keep-open", "4"]
    if headless:
        cmd.append("--headless")
    ok, msg, _ = _spawn_job(target.name, cmd, kind="browser")
    return ok, msg


def load_bugs():
    with BUGS_LOCK:
        if BUGS_STORE.exists():
            try:
                return json.loads(BUGS_STORE.read_text(encoding="utf-8-sig"))
            except Exception:
                return []
        return []


def save_bugs(items):
    with BUGS_LOCK:
        BUGS_STORE.parent.mkdir(parents=True, exist_ok=True)
        BUGS_STORE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def claim_next_bug(req_repo: str = "", worker_name: str = "desktop"):
    """Atomically claim the next OPEN/STILL_BROKEN bug under BUGS_LOCK so concurrent sessions never double-claim."""
    with BUGS_LOCK:
        items = []
        if BUGS_STORE.exists():
            try:
                items = json.loads(BUGS_STORE.read_text(encoding="utf-8-sig"))
            except Exception:
                items = []
        picked = None
        for b in items:
            st = b.get("status", "")
            if st in ("OPEN", "STILL_BROKEN") and int(b.get("round", 0)) < MAX_FIX_ROUNDS:
                if req_repo:
                    resolved = resolve_repo_dir(b.get("url", ""), req_repo)
                    if resolved.lower() != req_repo.lower():
                        continue
                picked = b
                break
        if not picked:
            return None
        picked["round"] = int(picked.get("round", 0)) + 1
        picked["fixer"] = worker_name or "desktop"
        picked["repo_dir"] = req_repo or picked.get("repo_dir") or LIVE_FIXER_CFG["repo_dir"]
        picked["status"] = f"FIXING_R{picked['round']}"
        picked.setdefault("history", []).append(f"第 {picked['round']} 轮：已由桌面端 Agent ({picked['fixer']}) 原子领单修复")
        BUGS_STORE.parent.mkdir(parents=True, exist_ok=True)
        BUGS_STORE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        return dict(picked)


def _ensure_repo_worker(repo_dir: str) -> queue.Queue:
    key = str(Path(repo_dir).resolve()).lower() if repo_dir else "default"
    with QUEUE_LOCK:
        if key not in REPO_QUEUES:
            q: queue.Queue = queue.Queue()
            REPO_QUEUES[key] = q

            def worker():
                while True:
                    task = q.get()
                    try:
                        _run_fix_task_now(task)
                    except Exception as e:
                        print(f"[repo-worker] error: {e}", flush=True)
                    finally:
                        q.task_done()

            threading.Thread(target=worker, daemon=True, name=f"fix-worker-{key[-12:]}").start()
        return REPO_QUEUES[key]


def _run_fix_task_now(task: dict):
    bug_id = task["bug_id"]
    fixer = task["fixer"]
    repo_dir = task["repo_dir"]
    extra_feedback = task.get("extra_feedback", "")

    items = load_bugs()
    bug = next((b for b in items if b.get("id") == bug_id), None)
    if not bug:
        return
    rnd = int(bug.get("round", 1))
    bug["status"] = f"FIXING_R{rnd}"
    bug.setdefault("history", []).append(f"第 {rnd} 轮：{fixer} 正在仓库 {repo_dir} 执行修复")
    save_bugs(items)

    callback_cmd = (
        f"Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:39899/api/bugs/notify-fixed' "
        f"-ContentType 'application/json; charset=utf-8' "
        f"-Body (@{{id='{bug_id}'; summary='已完成修复并部署'}} | ConvertTo-Json)"
    )

    if bug.get("target_type") == "unity":
        exe_path = bug.get("exe_path", "")
        sandbox_plugins = str(Path(exe_path).parent / "BepInEx" / "plugins") if exe_path else ""
        prompt = (
            f"请你修复下面这条 Unity 游戏实机测试发现的缺陷（第 {rnd} 轮）：\n"
            f"- 缺陷编号：{bug['id']}\n"
            f"- 标题：{bug['title']}\n"
            f"- 游戏场景/阶段：{bug.get('scene', bug.get('url', ''))} ({bug.get('phase', '')})\n"
            f"- 触发坐标：{bug.get('coords', '')}\n"
            f"- 判定依据：{bug.get('source', '')}\n"
            f"- 预期效果：{bug.get('expected', '')}\n"
            f"- 实际现象：{bug.get('actual', '')}\n"
            f"- 改进建议：{bug.get('fix_idea', '')}\n"
            f"- 遥测轨迹文件：{bug.get('trace_path', '')}\n"
            f"- 诊断截图：{bug.get('screenshot', '')}\n"
            + (f"- 上一轮自动验收打回原因：{extra_feedback}\n" if extra_feedback else "")
            + "\n请在当前 Unity Mod 仓库定位并修复 C# 源码（例如 ModSource/**），使用 `dotnet build <proj> -c Release --nologo -v minimal` 编译确认 0 errors，"
            + "将编译产物 DLL 部署到主目录 `BepInEx\\plugins\\`"
            + (f" 以及测试沙盒 `{sandbox_plugins}`（如文件被占用先重命名为 `.old_<HHmmss>` 再拷贝）" if sandbox_plugins else "")
            + f"。完成后务必执行下面命令通知 QA 工具自动拉起 Unity 游戏复测并录屏验收：\n{callback_cmd}"
        )
    else:
        prompt = (
            f"请你修复下面这条线上测试发现的缺陷（第 {rnd} 轮）：\n"
            f"- 缺陷编号：{bug['id']}\n"
            f"- 标题：{bug['title']}\n"
            f"- 页面地址：{bug.get('url','')}\n"
            f"- 判定依据：{bug.get('source','')}\n"
            f"- 预期效果：{bug.get('expected','')}\n"
            f"- 实际现象：{bug.get('actual','')}\n"
            f"- 改进建议：{bug.get('fix_idea','')}\n"
            + (f"- 上一轮自动验收打回原因：{extra_feedback}\n" if extra_feedback else "")
            + f"\n请在当前仓库定位并修复该问题，构建并部署到测试环境。完成后务必执行下面命令通知 QA 工具自动复测验收：\n{callback_cmd}"
        )

    if fixer in ("desktop", "antigravity"):
        # Wait for any local desktop Agent session (Antigravity / Claude / Codex / DSH) to claim via GET /api/bugs/next
        bug["status"] = "OPEN" if rnd <= 1 else "STILL_BROKEN"
        bug["round"] = max(0, rnd - 1)
        bug.setdefault("history", []).append("已放入待领单队列（等待桌面端 Agent 轮询 GET /api/bugs/next 领单修复）")
        save_bugs(items)
        return

    if fixer == "antigravity-auto":
        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        proj_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
        if not ls_addr or not csrf:
            bug["status"] = "OPEN" if rnd <= 1 else "STILL_BROKEN"
            bug["round"] = max(0, rnd - 1)
            bug.setdefault("history", []).append("未检测到 ANTIGRAVITY_LS_ADDRESS，已转为等待反重力会话主动领单")
            save_bugs(items)
            return
        payload = {
            "title": f"QA修复 {bug_id} R{rnd}: {bug['title'][:28]}",
            "tags": ["emergent-qa", "unity" if bug.get("target_type") == "unity" else "web"],
            "prompt": [{"text": prompt}],
        }
        if proj_id:
            payload["projectId"] = proj_id
        try:
            req = urllib.request.Request(
                f"http://{ls_addr}/product.v1.ConversationService/CreateConversation",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-antigravity-csrf-token": csrf,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                resp = json.loads(r.read().decode("utf-8", errors="replace"))
            cid = (resp.get("conversation") or {}).get("id", "")
            bug.setdefault("history", []).append(f"已自动创建反重力修复会话 ({cid or 'ok'})，等待修复后回调 /api/bugs/notify-fixed")
            save_bugs(items)
        except Exception as ex:
            bug["status"] = "OPEN" if rnd <= 1 else "STILL_BROKEN"
            bug["round"] = max(0, rnd - 1)
            bug.setdefault("history", []).append(f"自动创建反重力会话失败 ({ex})，已放回待领单队列")
            save_bugs(items)
        return

    pfile = SKILL_ROOT / "memory" / f"fix_prompt_{bug_id}.txt"
    pfile.write_text(prompt, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if env.get("QA_API_KEY") and not env.get("OPENAI_API_KEY"):
        env["OPENAI_API_KEY"] = env["QA_API_KEY"]
    if fixer == "claude":
        exe = "claude.cmd" if os.name == "nt" else "claude"
        cmd = [exe, "-p"]
    elif fixer == "codex":
        exe = "codex.cmd" if os.name == "nt" else "codex"
        cmd = [exe, "exec", "-"]
    else:
        exe = "dsh.cmd" if os.name == "nt" else "dsh"
        cmd = [exe, "--profile", "headless", "--approval-policy", "never", "-"]

    _, _, done_ev = _spawn_job(f"AI修复[{fixer}] {bug_id} R{rnd}", cmd, kind="cli", cwd=repo_dir, env=env, stdin_text=prompt)
    done_ev.wait()
    time.sleep(1.5)
    # Fallback auto-verify: if fixer exited cleanly without calling /api/bugs/notify-fixed, trigger verification automatically!
    items_after = load_bugs()
    b_after = next((b for b in items_after if b.get("id") == bug_id), None)
    if b_after and b_after.get("status") == f"FIXING_R{rnd}":
        vcfg = b_after.get("verify_cfg") or {}
        trigger_bug_verify(
            bug_id,
            fix_summary=f"{fixer} 第 {rnd} 轮执行结束，自动触发复测验收",
            model=vcfg.get("model", os.environ.get("QA_MODEL", "gpt-4o-mini")),
            username=vcfg.get("username", ""),
            password=vcfg.get("password", ""),
            exe=vcfg.get("exe", ""),
        )


def dispatch_bug_to_fixer(bug_id: str, fixer: str, repo_dir: str, extra_feedback: str = "", verify_cfg: dict | None = None):
    items = load_bugs()
    bug = next((b for b in items if b.get("id") == bug_id), None)
    if not bug:
        return False, f"未找到缺陷 {bug_id}"
    bug["round"] = int(bug.get("round", 0)) + 1
    bug["fixer"] = fixer
    resolved_repo = resolve_repo_dir(bug.get("url", ""), repo_dir)
    bug["repo_dir"] = resolved_repo
    if verify_cfg:
        bug["verify_cfg"] = verify_cfg
    bug["status"] = f"QUEUED_R{bug['round']}"
    bug.setdefault("history", []).append(f"第 {bug['round']} 轮：已进入 {fixer} 修复队列 ({resolved_repo})")
    save_bugs(items)

    q = _ensure_repo_worker(resolved_repo)
    q.put({"bug_id": bug_id, "fixer": fixer, "repo_dir": resolved_repo, "extra_feedback": extra_feedback})
    return True, f"已将 {bug_id} 加入 {fixer} 串行修复队列（{resolved_repo}，第 {bug['round']} 轮，当前排队 {q.qsize()} 个）"


def trigger_bug_verify(bug_id: str, fix_summary: str = "", model: str = "", username: str = "", password: str = "", exe: str = ""):
    items = load_bugs()
    bug = next((b for b in items if b.get("id") == bug_id), None)
    if not bug:
        return False, f"未找到缺陷 {bug_id}"
    if bug.get("status") == "VERIFYING":
        return True, f"{bug_id} 正在验收中，跳过重复触发"
    vcfg = bug.get("verify_cfg") or {}
    use_model = model or vcfg.get("model") or os.environ.get("QA_MODEL", "gpt-4o-mini")
    cb_url = f"http://127.0.0.1:39899/api/bugs/verify-result?id={urllib.parse.quote(bug_id)}"

    if bug.get("target_type") == "unity":
        use_exe = exe or vcfg.get("exe") or bug.get("exe_path") or os.environ.get("QUESTPOOL_UNITY_EXE", "")
        bug["status"] = "VERIFYING"
        bug.setdefault("history", []).append(f"收到修复完成通知（{fix_summary or '手动触发'}），分配独立 Unity 沙盒槽位开始实机录屏复测")
        save_bugs(items)

        def _build_verify_cmd(slot):
            cmd = [
                sys.executable, str(UNITY_AGENT_PY),
                "--mode", "verify",
                "--bug-id", bug_id,
                "--fix-summary", fix_summary or "已完成修复",
                "--model", use_model,
                "--callback-url", cb_url,
                "--vision",
                "--headless",
            ]
            if slot:
                cmd.extend([
                    "--exe", slot["exe_path"],
                    "--exe-override",
                    "--emergent-port", str(slot["emergent_port"]),
                    "--dev-port", str(slot["dev_port"]),
                    "--cli-port", str(slot["cli_port"]),
                    "--slot-id", str(slot["id"]),
                ])
            elif use_exe:
                cmd.extend(["--exe", use_exe])
            if vcfg.get("width"):
                cmd.extend(["--width", str(vcfg["width"])])
            if vcfg.get("height"):
                cmd.extend(["--height", str(vcfg["height"])])
            if vcfg.get("timescale"):
                cmd.extend(["--timescale", str(vcfg["timescale"])])
            return cmd

        return _spawn_unity_slot_job(f"Unity自动验收 {bug_id}", use_exe, _build_verify_cmd, attach=False)

    use_user = username or vcfg.get("username") or ""
    use_pass = password or vcfg.get("password") or ""
    bug["status"] = "VERIFYING"
    bug.setdefault("history", []).append(f"收到修复完成通知（{fix_summary or '手动触发'}），开始 browser-use 自动复测验收")
    save_bugs(items)

    cmd = [
        sys.executable, str(BROWSER_USE_PY),
        "--mode", "verify",
        "--bug-id", bug_id,
        "--fix-summary", fix_summary or "已完成修复",
        "--model", use_model,
        "--username", use_user,
        "--password", use_pass,
        "--callback-url", cb_url,
    ]
    ok, msg, _ = _spawn_job(f"自动验收 {bug_id}", cmd, kind="browser")
    return ok, msg


def handle_verify_result(bug_id: str, fixed: bool, evidence: str, remaining_issue: str):
    items = load_bugs()
    bug = next((b for b in items if b.get("id") == bug_id), None)
    if not bug:
        return False, "bug not found"
    if fixed:
        bug["status"] = "FIXED"
        bug.setdefault("history", []).append(f"✅ 第 {bug.get('round', 1)} 轮验收通过：{evidence}")
        save_bugs(items)
        return True, "已标记为已解决"
    else:
        bug["status"] = "STILL_BROKEN"
        msg = f"❌ 第 {bug.get('round', 1)} 轮验收未通过：{evidence} {remaining_issue}".strip()
        bug.setdefault("history", []).append(msg)
        save_bugs(items)
        if bug.get("fixer") in ("desktop", "antigravity", "antigravity-auto", "dsh-desktop"):
            return True, "验收未通过，已放回待修复队列，等待桌面端 Agent 认领下一轮修复"
        if int(bug.get("round", 0)) < MAX_FIX_ROUNDS and bug.get("fixer") and bug.get("repo_dir"):
            dispatch_bug_to_fixer(bug_id, bug["fixer"], bug["repo_dir"], extra_feedback=msg, verify_cfg=bug.get("verify_cfg"))
            return True, f"验收未通过，已自动打回给 {bug['fixer']} 重新排队修复（第 {int(bug.get('round',0))+1} 轮）"
        return True, "验收未通过（已达最大自动重试轮次或未配置修复器）"


def start_emergent(
    start_url: str,
    goal: str,
    model: str,
    max_steps: int,
    headless: bool,
    username: str = "",
    password: str = "",
    duration_minutes: float = 0.0,
    engine: str = "browser-use",
    vision: bool = True,
    auto_fix: bool = False,
    fixer: str = "dsh",
    repo_dir: str = "",
):
    mode_txt = f"限时 {duration_minutes:g} 分钟(无限步)" if duration_minutes > 0 else f"{max_steps} 步"
    loop_tag = f"·全自动→{fixer}" if auto_fix else ""
    auto_args = [
        "--auto-dispatch-url", "http://127.0.0.1:39899/api/bugs/auto-dispatch",
        "--fixer", fixer,
        "--repo-dir", repo_dir,
    ] if auto_fix else []

    if engine == "browser-use":
        cmd = [
            sys.executable, str(BROWSER_USE_PY),
            "--mode", "explore",
            "--model", model,
            "--start-url", start_url,
            "--goal", goal,
            "--max-steps", str(max(12, max_steps if max_steps < 100 else 25)),
            "--duration-minutes", str(duration_minutes),
            "--username", username,
            "--password", password,
        ] + auto_args
        if vision:
            cmd.append("--vision")
        if headless:
            cmd.append("--headless")
        ok, msg, _ = _spawn_job(f"魔改browser-use({model}·{mode_txt}{loop_tag})", cmd, kind="browser")
        return ok, msg

    cmd = [
        sys.executable, str(EMERGENT_PY),
        "--model", model,
        "--start-url", start_url,
        "--goal", goal,
        "--max-steps", str(max_steps),
        "--duration-minutes", str(duration_minutes),
        "--username", username,
        "--password", password,
    ] + auto_args
    if headless:
        cmd.append("--headless")
    ok, msg, _ = _spawn_job(f"自主涌现({model}·{mode_txt}{loop_tag})", cmd, kind="browser")
    return ok, msg


def start_unity_emergent(body: dict):
    exe = str(body.get("exe") or "").strip()
    scene = str(body.get("scene") or "").strip()
    model = str(body.get("model") or os.environ.get("QA_MODEL", "gpt-4o-mini")).strip()
    goal = str(body.get("goal") or "按真实玩法规则自主探索，排查 3D 卡模、镜头遮挡、战斗判定与 C# 异常").strip()
    max_steps = int(body.get("max_steps", 15))
    duration_minutes = float(body.get("duration_minutes", 0.0))
    width = int(body.get("width", 1920))
    height = int(body.get("height", 1080))
    timescale = float(body.get("timescale", 1.5))
    emg_port = int(body.get("emergent_port", 18899))
    dev_port = int(body.get("dev_port", 18420))
    cli_port = int(body.get("cli_port", 18998))
    attach = bool(body.get("attach", False))
    enable_duty = bool(body.get("enable_duty", True))
    vision = bool(body.get("vision", True))
    headless = bool(body.get("headless", False))
    auto_fix = bool(body.get("auto_fix", False))
    fixer = str(body.get("fixer") or LIVE_FIXER_CFG["fixer"] or "claude")
    repo_dir = str(body.get("repo_dir") or LIVE_FIXER_CFG["repo_dir"] or "")

    mode_txt = f"限时 {duration_minutes:g} 分钟" if duration_minutes > 0 else f"{max_steps} 步"
    loop_tag = f"·全自动→{fixer}" if auto_fix else ""

    def _build_explore_cmd(slot):
        use_exe = slot["exe_path"] if slot else exe
        use_emg = slot["emergent_port"] if slot else emg_port
        use_dev = slot["dev_port"] if slot else dev_port
        use_cli = slot["cli_port"] if slot else cli_port
        cmd = [
            sys.executable, str(UNITY_AGENT_PY),
            "--mode", "explore",
            "--exe", use_exe,
            "--scene", scene,
            "--model", model,
            "--goal", goal,
            "--max-steps", str(max_steps),
            "--duration-minutes", str(duration_minutes),
            "--width", str(width),
            "--height", str(height),
            "--timescale", str(timescale),
            "--emergent-port", str(use_emg),
            "--dev-port", str(use_dev),
            "--cli-port", str(use_cli),
        ]
        if slot:
            cmd.extend(["--slot-id", str(slot["id"])])
        if attach:
            cmd.append("--attach")
        if not enable_duty:
            cmd.append("--no-duty")
        if vision:
            cmd.append("--vision")
        if headless:
            cmd.append("--headless")
        if auto_fix:
            cmd.extend([
                "--auto-dispatch-url", "http://127.0.0.1:39899/api/bugs/auto-dispatch",
                "--fixer", fixer,
                "--repo-dir", repo_dir,
            ])
        return cmd

    return _spawn_unity_slot_job(
        f"Unity探索({Path(exe).stem if exe else 'Game'}·{scene or 'default'}·{mode_txt}{loop_tag})",
        exe,
        _build_explore_cmd,
        attach=attach,
    )


def stop_active_job(job_id: str = ""):
    with JOB_LOCK:
        targets = [JOBS[job_id]] if (job_id and job_id in JOBS and JOBS[job_id]["running"]) else [j for j in JOBS.values() if j["running"]]
    if not targets:
        return False, "当前没有正在运行的任务"
    for j in targets:
        pid = j.get("pid")
        if pid:
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    os.kill(pid, 9)
            except Exception:
                pass
        with JOB_LOCK:
            j["running"] = False
            j["logs"].append("=== 用户手动停止 ===")
    return True, f"已停止 {len(targets)} 个任务"


def open_trace_viewer(run_id: str):
    trace = RUNS_DIR / Path(run_id).name / "trace.zip"
    if not trace.exists():
        return False, "该记录没有 trace.zip"
    npx_cmd = "npx.cmd" if os.name == "nt" else "npx"
    subprocess.Popen(
        [npx_cmd, "playwright", "show-trace", str(trace)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    return True, "已拉起 Playwright 可视化时间轴窗口"


HTML_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Emergent QA 统一闭环控制台（Unity 游戏 / Web 浏览器）</title>
<style>
  :root { --bg:#f5f7fb; --card:#fff; --text:#0f172a; --muted:#64748b; --border:#e2e8f0; --primary:#2563eb; --danger:#dc2626; --ok:#16a34a; --unity:#7c3aed; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:"Microsoft YaHei","Segoe UI",sans-serif; background:var(--bg); color:var(--text); }
  header { background:#0f172a; color:#fff; padding:14px 28px; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:12px; }
  header h1 { margin:0; font-size:18px; font-weight:700; }
  header span.sub { font-size:12.5px; color:#94a3b8; display:block; margin-top:2px; }
  .mode-tabs { display:flex; gap:8px; background:#1e293b; padding:4px; border-radius:10px; }
  .mode-tabs button { background:transparent; color:#cbd5e1; border:none; padding:7px 14px; border-radius:7px; font-weight:600; font-size:13px; cursor:pointer; }
  .mode-tabs button.active { background:#7c3aed; color:#fff; }
  .mode-tabs button.active.web-active { background:#2563eb; }
  main { max-width:1320px; margin:20px auto; padding:0 20px 40px; display:grid; grid-template-columns:1fr 1.15fr; gap:20px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:18px; box-shadow:0 2px 8px rgba(15,23,42,.04); }
  .card h2 { margin:0 0 12px; font-size:15.5px; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; }
  .row { border:1px solid var(--border); border-radius:10px; padding:12px 14px; margin-bottom:10px; display:flex; flex-direction:column; gap:8px; }
  .row-top { display:flex; justify-content:space-between; align-items:flex-start; gap:10px; }
  .title { font-weight:700; font-size:14px; }
  .meta { font-size:12px; color:var(--muted); display:flex; flex-wrap:wrap; gap:10px; }
  .btns { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
  button, select, input.inp { font-family:inherit; font-size:12.5px; border-radius:7px; padding:6px 11px; border:1px solid var(--border); background:#fff; }
  button { cursor:pointer; }
  button.primary { background:var(--primary); color:#fff; border-color:var(--primary); font-weight:600; }
  button.primary:hover { background:#1d4ed8; }
  button.trace { background:var(--unity); color:#fff; border-color:var(--unity); font-weight:600; }
  button.trace:hover { background:#6d28d9; }
  button:disabled { opacity:.5; cursor:not-allowed; }
  .badge { display:inline-block; padding:2px 7px; border-radius:999px; font-size:11px; font-weight:700; }
  .b-bug { background:#fee2e2; color:#b91c1c; }
  .b-ok { background:#dcfce7; color:#15803d; }
  .b-info { background:#dbeafe; color:#1d4ed8; }
  .b-unity { background:#ede9fe; color:#6d28d9; }
  pre.log { background:#0b1220; color:#e2e8f0; padding:12px; border-radius:8px; font-size:12px; height:240px; overflow:auto; margin:8px 0 0; white-space:pre-wrap; }
  .gallery { display:grid; grid-template-columns:repeat(auto-fill,minmax(170px,1fr)); gap:10px; margin-top:10px; }
  .gallery a { display:block; border:1px solid var(--border); border-radius:8px; overflow:hidden; text-decoration:none; color:var(--text); background:#f8fafc; }
  .gallery img { width:100%; height:105px; object-fit:cover; display:block; }
  .gallery span { display:block; padding:4px 6px; font-size:11px; color:var(--muted); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  video { width:100%; border-radius:8px; margin-top:10px; background:#000; }
  .toolbar { display:flex; gap:8px; align-items:center; margin-bottom:12px; }
  .video-modal { position:fixed; inset:0; background:rgba(2,6,23,.92); z-index:9999; display:none; flex-direction:column; align-items:center; justify-content:center; padding:18px; }
  .video-modal.open { display:flex; }
  .video-modal-bar { width:min(96vw,1500px); display:flex; justify-content:space-between; align-items:center; color:#f8fafc; margin-bottom:10px; font-size:14px; font-weight:600; }
  .video-modal video { width:min(96vw,1500px); height:84vh; max-height:84vh; margin:0; border-radius:10px; background:#000; object-fit:contain; }
  .video-modal button { background:#1e293b; color:#fff; border-color:#475569; }
  details.log-fold { margin-top:14px; }
  details.log-fold summary { cursor:pointer; font-size:12.5px; color:var(--muted); user-select:none; }
  .grid2 { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
  @media (max-width:960px) { main { grid-template-columns:1fr; } }
</style>
</head>
<body>
<header>
  <div>
    <h1>QuestPool (Unity) — Vision-Verified QA Bounty Pool</h1>
    <span class="sub">全程录屏留证 · 原生视觉审图 · 独立盲测验货 · 假修一键驳回重做（多槽位 Unity 沙盒任务池）</span>
  </div>
  <div class="mode-tabs">
    <button id="tabUnity" class="active" onclick="switchMode('unity')">🎮 Unity 游戏模式</button>
    <button id="tabWeb" onclick="switchMode('web')">🌐 Web 浏览器模式</button>
  </div>
</header>
<main>
  <section>
    <!-- UNITY EXPLORATION PANEL -->
    <div id="panelUnity" class="card" style="margin-bottom:18px;border-color:#c4b5fd;">
      <h2>
        <span>🎮 Unity 自主涌现探索（实机游戏录屏 + 2D 雷达 + C# 监控）</span>
        <span class="badge b-unity">EmergentTestBridge</span>
      </h2>
      <div style="display:flex;flex-direction:column;gap:8px;">
        <div class="btns">
          <select id="uPreset" onchange="applyUnityPreset()" style="flex:1;"></select>
          <button onclick="saveUnityPreset()">💾 记住当前游戏</button>
        </div>
        <input id="uExe" class="inp" value="" placeholder="Unity 游戏可执行文件路径 (例如 D:\MyUnityGame\Game.exe)" />
        <div class="btns">
          <input id="uModel" class="inp" list="modelChoices" value="gemini-3-flash-preview" style="flex:1;" placeholder="模型名称 (如 gemini-3-flash-preview / gpt-4o-mini)" />
          <datalist id="modelChoices">
            <option value="gemini-3-flash-preview"></option>
            <option value="deepseek-v4.1-flash"></option>
            <option value="gpt-4o-mini"></option>
            <option value="deepseek-chat"></option>
            <option value="claude-3-7-sonnet-latest"></option>
          </datalist>
          <select id="uBudget">
            <option value="steps:50" selected>🔢 深度扫图 50 步（Deep Raid 默认）</option>
            <option value="steps:25">🔢 中度探索 25 步</option>
            <option value="steps:12">🔢 快速冒烟 12 步</option>
            <option value="time:5">⏱ 限时 5 分钟</option>
            <option value="time:10">⏱ 限时 10 分钟</option>
            <option value="time:30">⏱ 限时 30 分钟</option>
          </select>
          <input id="uScene" class="inp" value="" style="width:160px;" placeholder="起始场景名 (留空不跳转)" />
        </div>
        <div class="btns">
          <select id="uRes">
            <option value="1920x1080" selected>录屏 1920x1080 (1080P 大屏原画 · 默认)</option>
            <option value="1280x720">录屏 1280x720 (720P 高清)</option>
            <option value="960x540">录屏 960x540 (轻量快速)</option>
          </select>
          <select id="uScale">
            <option value="1.0">倍速 1.0x</option>
            <option value="1.5" selected>倍速 1.5x</option>
            <option value="2.0">倍速 2.0x</option>
          </select>
          <input id="uPorts" class="inp" value="18899,18420,18998" style="width:170px;" title="EmergentPort, DevPort, CliPort" placeholder="端口: 18899,18420,18998" />
        </div>
        <div class="btns">
          <label style="font-size:12px;display:flex;align-items:center;gap:4px;"><input type="checkbox" id="uVision" checked /> 👁 视觉截屏看图</label>
          <label style="font-size:12px;display:flex;align-items:center;gap:4px;"><input type="checkbox" id="uDuty" /> 🎯 自动启用测试模式参数</label>
          <label style="font-size:12px;display:flex;align-items:center;gap:4px;"><input type="checkbox" id="uAttach" /> 🔗 附着已运行游戏</label>
        </div>
        <label style="font-size:12.5px;display:flex;align-items:center;gap:6px;background:#f5f3ff;border:1px solid #ddd6fe;padding:7px 10px;border-radius:8px;color:#4c1d95;font-weight:600;">
          <input type="checkbox" id="uAutoFix" />
          🔄 开启全自动大循环（发现游戏 Bug 立即派给右侧 DSH/Claude/Codex 改 C# 编译部署 → 自动开游戏录屏复测 → 没过打回重试，最多 3 轮）
        </label>
        <input id="uGoal" class="inp" value="按游戏真实玩法规则深度探索 50 步，排查 3D 卡模、镜头遮挡、UI 重叠截断、状态机异常、重复进图残留与 C# 运行报错" placeholder="探索目标" />
        <div style="background:#f8fafc;border:1px solid var(--border);border-radius:9px;padding:9px 11px;display:flex;flex-direction:column;gap:6px;">
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:6px;">
            <span style="font-size:12.5px;font-weight:700;color:#4c1d95;">🪟 多窗口沙盒槽位池（NTFS 联接 0 冗余 · 自动分配独立端口与最新 DLL）</span>
            <div class="btns">
              <select id="uMaxSlots" onchange="updateSlotCount()" style="padding:3px 8px;font-size:12px;">
                <option value="2">2 窗口并发</option>
                <option value="3" selected>3 窗口并发</option>
                <option value="4">4 窗口并发</option>
                <option value="6">6 窗口并发</option>
              </select>
              <button style="padding:3px 9px;font-size:12px;" onclick="syncUnitySlots()">🔄 预建并同步最新 DLL</button>
            </div>
          </div>
          <div id="slotsBar" class="btns" style="font-size:12px;color:var(--muted);">加载槽位状态...</div>
        </div>
        <div class="btns">
          <button class="trace" onclick="runUnityEmergent(false)">🎮 启动可见游戏自主探索（录视频）</button>
          <button onclick="runUnityEmergent(true)">⚡ 后台不抢焦点探索（可连续点开多窗口）</button>
          <button style="color:#dc2626;border-color:#fca5a5;" onclick="stopJob()">⏹ 紧急停止</button>
        </div>
      </div>
    </div>

    <!-- WEB EXPLORATION PANEL -->
    <div id="panelWeb" class="card" style="margin-bottom:18px;border-color:#93c5fd;display:none;">
      <h2>
        <span>🧠 Web AI 自主涌现探索（无剧本 Guitar Solo）</span>
        <span class="badge b-info">OpenAI-Compatible API</span>
      </h2>
      <div style="display:flex;flex-direction:column;gap:8px;">
        <div class="btns">
          <select id="emEngine">
            <option value="browser-use" selected>🔥 browser-use 1.0（成熟开源内核）</option>
            <option value="custom">🎥 自研引擎（红框四行批注 + 视频）</option>
          </select>
          <select id="emModel">
            <option value="gpt-4o-mini" selected>gpt-4o-mini</option>
            <option value="deepseek-chat">deepseek-chat</option>
            <option value="claude-3-7-sonnet-latest">claude-3-7-sonnet-latest</option>
          </select>
          <select id="emBudget">
            <option value="time:3">⏱ 限时 3 分钟（无限步）</option>
            <option value="time:5" selected>⏱ 限时 5 分钟（无限步）</option>
            <option value="time:10">⏱ 限时 10 分钟（无限步）</option>
            <option value="time:30">⏱ 限时 30 分钟（无限步）</option>
            <option value="steps:12">🔢 固定 12 步</option>
          </select>
          <label style="font-size:12px;display:flex;align-items:center;gap:4px;"><input type="checkbox" id="emVision" checked /> 👁 视觉看图 + 自动排版扫描</label>
        </div>
        <label style="font-size:12.5px;display:flex;align-items:center;gap:6px;background:#f5f3ff;border:1px solid #ddd6fe;padding:7px 10px;border-radius:8px;color:#4c1d95;font-weight:600;">
          <input type="checkbox" id="emAutoFix" />
          🔄 开启全自动大循环（发现 Bug 立即排队发给右侧 DSH/Claude/Codex 修复 → 修完自动开浏览器验收 → 不通过再打回重试，最多 3 轮）
        </label>
        <div class="btns">
          <select id="emPreset" onchange="applyPreset()" style="flex:1;">
            <option value="">📂 选择已保存的网站账号...</option>
          </select>
          <button onclick="savePreset()">💾 记住当前站点</button>
        </div>
        <input id="emUrl" class="inp" value="http://localhost:3000" placeholder="起点网址（支持任意平台）" />
        <div class="btns">
          <input id="emUser" class="inp" value="" style="flex:1;" placeholder="登录账号（留空则手动登录）" />
          <input id="emPass" class="inp" type="password" value="" style="flex:1;" placeholder="登录密码（留空则手动登录）" />
        </div>
        <input id="emGoal" class="inp" value="自由探索平台找边界校验、弹窗空白、风格不一致、F12接口报错，不留脏数据" placeholder="探索目标" />
        <div class="btns">
          <button class="trace" onclick="runEmergent(false)">🎸 启动可见浏览器自主 Solo（录视频）</button>
          <button onclick="runEmergent(true)">⚡ 后台静默涌现探索</button>
          <button style="color:#dc2626;border-color:#fca5a5;" onclick="stopJob()">⏹ 紧急停止</button>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>
        <span>0-Token 确定性回放用例库</span>
        <button onclick="refreshAll()">刷新</button>
      </h2>
      <div class="toolbar">
        <span style="font-size:12.5px;color:#475569;">回放间隔：</span>
        <select id="slowMs">
          <option value="1100">慢速演示 (1.1s/步)</option>
          <option value="600" selected>标准观看 (0.6s/步)</option>
          <option value="200">快速回归 (0.2s/步)</option>
        </select>
      </div>
      <div id="casesList">加载中...</div>
    </div>

    <div class="card" style="margin-top:18px;">
      <h2>
        <span>运行中的后台任务</span>
        <span id="jobBadge" class="badge b-info">空闲</span>
      </h2>
      <div id="jobsList" style="margin-bottom:8px;"></div>
      <details class="log-fold" open>
        <summary>展开/折叠底层运行日志</summary>
        <pre id="liveLog" class="log">点击上方任意自主探索或回放用例即可拉起 Unity 游戏或浏览器...</pre>
      </details>
    </div>
  </section>

  <section>
    <div class="card" style="margin-bottom:18px;border-color:#93c5fd;">
      <h2>
        <span>🔁 缺陷闭环工单（自动派单 / 桌面端领单修复 → 自动复测打回）</span>
        <div class="btns">
          <button class="trace" onclick="copyDshDesktopPrompt()">📋 复制桌面端接单指令</button>
          <a href="/api/bugs/export?fmt=csv" download="bugs_report.csv"><button>📥 CSV</button></a>
          <a href="/api/bugs/export?fmt=json" download="bugs_report.json"><button>📥 JSON</button></a>
          <button onclick="refreshAll()">刷新</button>
        </div>
      </h2>
      <div class="btns" style="margin-bottom:10px;">
        <select id="fixerAgent" onchange="syncFixerCfg()">
          <option value="desktop" selected>桌面端 Agent 主动领单 (/api/bugs/next)</option>
          <option value="claude">Claude Code (claude -p)</option>
          <option value="codex">Codex (codex exec)</option>
          <option value="dsh">DSH (DeepSeek Harness)</option>
        </select>
        <input id="fixerRepo" class="inp" onchange="syncFixerCfg()" value="" style="flex:1;" placeholder="代码仓库路径（如你的 Unity 项目 / Mod 源码仓库路径）" />
      </div>
      <div id="bugsList" class="meta">暂无待闭环缺陷（运行探索后会自动入池）</div>
    </div>

    <div class="card">
      <h2>
        <span>历史录屏、红框截图与时间轴 / 2D 雷达回放</span>
        <button onclick="refreshAll()">刷新记录</button>
      </h2>
      <div id="runsList">加载中...</div>
    </div>
  </section>
</main>

<div id="videoModal" class="video-modal" onclick="if(event.target===this)closeVideo()">
  <div class="video-modal-bar">
    <span id="videoTitle">录像播放</span>
    <div class="btns">
      <a id="videoDownloadBtn" href="#" download="qa-replay.mp4"><button>⬇ 下载视频</button></a>
      <button onclick="enterFullScreen()">⛶ 铺满整屏</button>
      <button onclick="closeVideo()">✕ 关闭 (ESC)</button>
    </div>
  </div>
  <video id="modalVideo" controls autoplay playsinline></video>
</div>

<script>
let CURRENT_MODE = localStorage.getItem('qa_mode') || 'unity';

const DEFAULT_UNITY_PRESETS = [
  {
    name: '示例 Unity 项目 (请修改为你的游戏路径)',
    exe: 'D:\\MyUnityGame\\MyGame.exe',
    repo: 'D:\\MyUnityGame\\Source',
    scene: 'MainScene',
    ports: '18899,18420,18998'
  }
];

function switchMode(mode) {
  CURRENT_MODE = mode;
  localStorage.setItem('qa_mode', mode);
  document.getElementById('panelUnity').style.display = mode === 'unity' ? 'block' : 'none';
  document.getElementById('panelWeb').style.display = mode === 'web' ? 'block' : 'none';
  const tu = document.getElementById('tabUnity');
  const tw = document.getElementById('tabWeb');
  tu.className = mode === 'unity' ? 'active' : '';
  tw.className = mode === 'web' ? 'active web-active' : '';
  if (mode === 'unity' && !document.getElementById('fixerRepo').value.trim()) {
    syncFixerCfg();
  }
}

async function api(url, opts) {
  const r = await fetch(url, opts);
  return await r.json();
}

async function stopJob(jobId) {
  const res = await api('/api/stop', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ id: jobId || '' }) });
  if (!res.ok) alert(res.message);
  pollJob();
}

function getUnityPresets() {
  try {
    const saved = JSON.parse(localStorage.getItem('qa_unity_presets') || '[]');
    return saved.length ? saved : DEFAULT_UNITY_PRESETS;
  } catch { return DEFAULT_UNITY_PRESETS; }
}
function renderUnityPresets() {
  const sel = document.getElementById('uPreset');
  if (!sel) return;
  const list = getUnityPresets();
  sel.innerHTML = '<option value="">🎮 选择已保存的 Unity 游戏预设 (' + list.length + ')...</option>' +
    list.map((p, i) => `<option value="${i}">${p.name} (${p.scene || '默认'})</option>`).join('');
}
function saveUnityPreset() {
  const exe = document.getElementById('uExe').value.trim();
  const repo = document.getElementById('fixerRepo').value.trim();
  const scene = document.getElementById('uScene').value;
  const ports = document.getElementById('uPorts').value.trim();
  if (!exe) return;
  const name = exe.split(/[\\/]/).pop().replace(/\.exe$/i, '') + ' · ' + (scene || 'default');
  const list = getUnityPresets().filter(p => !(p.exe === exe && p.scene === scene));
  list.unshift({ name, exe, repo, scene, ports });
  localStorage.setItem('qa_unity_presets', JSON.stringify(list.slice(0, 15)));
  renderUnityPresets();
}
function applyUnityPreset() {
  const idx = document.getElementById('uPreset').value;
  if (idx === '') return;
  const p = getUnityPresets()[Number(idx)];
  if (!p) return;
  document.getElementById('uExe').value = p.exe || '';
  document.getElementById('uScene').value = p.scene || 'park';
  document.getElementById('uPorts').value = p.ports || '18899,18420,18998';
  if (p.repo) {
    document.getElementById('fixerRepo').value = p.repo;
    syncFixerCfg();
  }
}

async function runUnityEmergent(headless) {
  const bVal = document.getElementById('uBudget').value || 'steps:12';
  const [bKind, bNum] = bVal.split(':');
  const [w, h] = (document.getElementById('uRes').value || '1920x1080').split('x').map(Number);
  const ports = (document.getElementById('uPorts').value || '18899,18420,18998').split(',').map(x => Number(x.trim()) || 0);
  const res = await api('/api/unity/emergent', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({
      exe: document.getElementById('uExe').value.trim(),
      scene: document.getElementById('uScene').value,
      model: document.getElementById('uModel').value.trim(),
      max_steps: bKind === 'steps' ? Number(bNum) : 999,
      duration_minutes: bKind === 'time' ? Number(bNum) : 0,
      width: w || 1920,
      height: h || 1080,
      timescale: Number(document.getElementById('uScale').value || 1.5),
      emergent_port: ports[0] || 18899,
      dev_port: ports[1] || 18420,
      cli_port: ports[2] || 18998,
      vision: document.getElementById('uVision').checked,
      enable_duty: document.getElementById('uDuty').checked,
      attach: document.getElementById('uAttach').checked,
      auto_fix: document.getElementById('uAutoFix').checked,
      fixer: document.getElementById('fixerAgent').value,
      repo_dir: document.getElementById('fixerRepo').value.trim(),
      goal: document.getElementById('uGoal').value.trim(),
      headless
    })
  });
  if (!res.ok) alert(res.message);
  pollJob();
}

function getPresets() {
  try { return JSON.parse(localStorage.getItem('qa_site_presets') || '[]'); } catch { return []; }
}
function renderPresets() {
  const sel = document.getElementById('emPreset');
  if (!sel) return;
  const list = getPresets();
  sel.innerHTML = '<option value="">📂 选择已保存的网站账号 (' + list.length + ')...</option>' +
    list.map((p, i) => `<option value="${i}">${p.url} (${p.user || '手动登录'})</option>`).join('');
}
function savePreset() {
  const url = document.getElementById('emUrl').value.trim();
  const user = document.getElementById('emUser').value.trim();
  const pass = document.getElementById('emPass').value;
  if (!url) return;
  const list = getPresets().filter(p => !(p.url === url && p.user === user));
  list.unshift({ url, user, pass });
  localStorage.setItem('qa_site_presets', JSON.stringify(list.slice(0, 20)));
  renderPresets();
}
function applyPreset() {
  const idx = document.getElementById('emPreset').value;
  if (idx === '') return;
  const p = getPresets()[Number(idx)];
  if (!p) return;
  document.getElementById('emUrl').value = p.url || '';
  document.getElementById('emUser').value = p.user || '';
  document.getElementById('emPass').value = p.pass || '';
}

async function runEmergent(headless) {
  savePreset();
  const bVal = document.getElementById('emBudget').value || 'time:5';
  const [bKind, bNum] = bVal.split(':');
  const res = await api('/api/emergent', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({
      engine: document.getElementById('emEngine').value,
      model: document.getElementById('emModel').value,
      max_steps: bKind === 'steps' ? Number(bNum) : 9999,
      duration_minutes: bKind === 'time' ? Number(bNum) : 0,
      start_url: document.getElementById('emUrl').value,
      username: document.getElementById('emUser').value,
      password: document.getElementById('emPass').value,
      goal: document.getElementById('emGoal').value,
      vision: document.getElementById('emVision').checked,
      auto_fix: document.getElementById('emAutoFix').checked,
      fixer: document.getElementById('fixerAgent').value,
      repo_dir: document.getElementById('fixerRepo').value,
      headless
    })
  });
  if (!res.ok) alert(res.message);
  pollJob();
}

async function runCase(file, headless) {
  const slow = Number(document.getElementById('slowMs').value || 600);
  const res = await api('/api/run', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ file, slow, headless })
  });
  if (!res.ok) alert(res.message);
  pollJob();
}

async function openTrace(id) {
  const res = await api('/api/trace', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ id })
  });
  if (!res.ok) alert(res.message);
}

function openVideo(src, title, fname, ext) {
  const modal = document.getElementById('videoModal');
  const v = document.getElementById('modalVideo');
  const dl = document.getElementById('videoDownloadBtn');
  document.getElementById('videoTitle').textContent = title;
  if (dl) { dl.href = src; dl.download = (fname || 'qa-replay') + '.' + (ext || 'mp4'); }
  v.src = src;
  modal.classList.add('open');
  v.play().catch(() => {});
}
function enterFullScreen() {
  const v = document.getElementById('modalVideo');
  if (v.requestFullscreen) v.requestFullscreen().catch(() => {});
}
function closeVideo() {
  const modal = document.getElementById('videoModal');
  const v = document.getElementById('modalVideo');
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  v.pause();
  v.removeAttribute('src');
  modal.classList.remove('open');
}
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeVideo(); });

function togglePreview(id, type) {
  const el = document.getElementById(type + '_' + id);
  if (el) el.style.display = el.style.display === 'none' ? 'block' : 'none';
}

async function syncFixerCfg() {
  const fixer = document.getElementById('fixerAgent').value;
  const repo_dir = document.getElementById('fixerRepo').value.trim();
  localStorage.setItem('qa_fixer_repo', repo_dir);
  localStorage.setItem('qa_fixer_agent', fixer);
  await api('/api/config', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ fixer, repo_dir }) });
}
function restoreFixerCfg() {
  const r = localStorage.getItem('qa_fixer_repo');
  const f = localStorage.getItem('qa_fixer_agent');
  if (r) document.getElementById('fixerRepo').value = r;
  if (f) document.getElementById('fixerAgent').value = f;
  syncFixerCfg();
}

async function copyDshDesktopPrompt() {
  const repo = document.getElementById('fixerRepo').value.trim();
  const isUnity = CURRENT_MODE === 'unity';
  const step2 = isUnity
    ? '2. 领到 Unity 缺陷工单后，先用 read_file 查看工单里的诊断截图（screenshot）和遥测轨迹（trace_path），核实是否为真缺陷（若是重复单/误报，调用 POST http://127.0.0.1:39899/api/bugs/dismiss 标为 DUPLICATE/DISMISSED 并跳过）。确认属实后按 Git 分支规范修改 ModSource 下的 C# 源码，执行 `dotnet build -c Release` 确认 0 errors，并将 DLL 部署到主目录及测试沙盒的 BepInEx\\plugins\\。'
    : '2. 领到工单后，先核实截图与复现路径，在当前仓库按规范定位并修复该缺陷，构建测试并部署到候选环境。';
  const step3Target = isUnity ? '自动拉起 Unity 游戏录屏复测验收' : '自动开浏览器验收';
  const prompt = `请你作为本仓库（${repo}）的常驻 QA 闭环修复工程师，循环执行以下流程：
1. 调用 GET http://127.0.0.1:39899/api/bugs/next?repo=${encodeURIComponent(repo)} 领取下一条待修复工单（如果返回 has_bug=false，等待 15 秒后再查，直到有新工单）。
${step2}
3. 修复部署完成后，执行回调通知 QA ${step3Target}：
   Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:39899/api/bugs/notify-fixed' -ContentType 'application/json; charset=utf-8' -Body (@{id='<工单ID>'; summary='已完成修复并部署'} | ConvertTo-Json)
4. 立刻继续第 1 步领取下一条工单（如果自动验收未通过，工单会自动重新回到 STILL_BROKEN 队列并带上打回原因，你继续修即可）。`;
  try {
    await navigator.clipboard.writeText(prompt);
    alert('已复制！粘贴进任意本地 Coding Agent 会话即可循环领单修复并触发自动复测。');
  } catch (e) {
    window.prompt('请手动复制以下接单指令：', prompt);
  }
}

async function dispatchFix(id) {
  const fixer = document.getElementById('fixerAgent').value;
  const repo_dir = document.getElementById('fixerRepo').value;
  const model = CURRENT_MODE === 'unity' ? document.getElementById('uModel').value : document.getElementById('emModel').value;
  const res = await api('/api/bugs/dispatch', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({
      id, fixer, repo_dir, model,
      exe: document.getElementById('uExe').value.trim(),
      username: document.getElementById('emUser').value,
      password: document.getElementById('emPass').value,
    })
  });
  alert(res.message);
  refreshAll();
  pollJob();
}

async function verifyBug(id) {
  const model = CURRENT_MODE === 'unity' ? document.getElementById('uModel').value : document.getElementById('emModel').value;
  const res = await api('/api/bugs/notify-fixed', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({
      id,
      summary: '人工触发自动复测',
      model,
      exe: document.getElementById('uExe').value.trim(),
      username: document.getElementById('emUser').value,
      password: document.getElementById('emPass').value,
    })
  });
  alert(res.message);
  refreshAll();
  pollJob();
}

async function rejectBug(id) {
  const reason = window.prompt('请输入人工驳回原因（将打回 STILL_BROKEN 重新排队修复）：', '验收截图未体现真实修复（模型幻觉误判）');
  if (reason === null) return;
  const res = await api('/api/bugs/verify-result?id=' + encodeURIComponent(id), {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ id, fixed: false, evidence: '人工复核截图驳回', remaining_issue: reason })
  });
  alert(res.message);
  refreshAll();
}

async function refreshAll() {
  const [cases, runs, bugs] = await Promise.all([api('/api/cases'), api('/api/runs'), api('/api/bugs')]);
  const bEl = document.getElementById('bugsList');
  if (bEl) {
    bEl.innerHTML = bugs.length ? bugs.slice(0, 15).map(b => `
      <div class="row">
        <div class="row-top">
          <div class="title">${b.target_type === 'unity' ? '🎮' : '🌐'} [${b.id}] ${b.title}</div>
          <span class="badge ${b.status==='FIXED'?'b-ok':(b.status.startsWith('FIX')||b.status.startsWith('QUEUED')||b.status==='VERIFYING'?'b-info':'b-bug')}">${b.status}${b.round?(' · R'+b.round):''}</span>
        </div>
        <div class="meta"><span>入口：${b.url || '-'}</span><span>实测：${(b.actual||'').slice(0,90)}</span></div>
        ${(b.history && b.history.length) ? `<div class="meta" style="color:#334155;">最新进展：${b.history[b.history.length-1]}</div>` : ''}
        <div class="btns">
          <button class="primary" onclick="dispatchFix('${b.id}')">🤖 一键派给 AI 修复</button>
          <button class="trace" onclick="verifyBug('${b.id}')">🔍 立即自动验收</button>
          ${b.status==='FIXED' ? `<button style="color:#dc2626;border-color:#fca5a5;" onclick="rejectBug('${b.id}')">❌ 误判打回</button>` : ''}
        </div>
      </div>
    `).join('') : '<div class="meta">暂无待闭环缺陷（运行探索后会自动入池）</div>';
  }
  const cEl = document.getElementById('casesList');
  cEl.innerHTML = cases.length ? cases.map(c => `
    <div class="row">
      <div class="row-top">
        <div class="title">${c.name}</div>
        <div class="btns">
          <span class="badge ${c.target_type==='unity'?'b-unity':'b-info'}">${c.target_type==='unity'?'🎮 Unity':'🌐 Web'}</span>
          ${c.has_teardown ? '<span class="badge b-ok">自动清理</span>' : ''}
        </div>
      </div>
      <div class="meta">
        <span>文件：${c.file}</span>
        <span>步骤：${c.steps} 步</span>
      </div>
      <div class="btns">
        <button class="primary" onclick="runCase('${c.file}', false)">▶ 实时回放（可见窗口录屏）</button>
        <button onclick="runCase('${c.file}', true)">⚡ 后台不抢焦点回归</button>
      </div>
    </div>
  `).join('') : '<div class="meta">暂无用例</div>';

  const rEl = document.getElementById('runsList');
  rEl.innerHTML = runs.length ? runs.map(r => `
    <div class="row">
      <div class="row-top">
        <div class="title">${r.case}</div>
        <div>
          <span class="badge ${r.target_type==='unity'?'b-unity':'b-info'}">${r.target_type==='unity'?'Unity':'Web'}</span>
          ${r.bugs_hit ? `<span class="badge b-bug">复现缺陷 ${r.bugs_hit}</span>` : ''}
          ${r.fails ? `<span class="badge b-bug">失败 ${r.fails}</span>` : `<span class="badge b-ok">正常</span>`}
        </div>
      </div>
      <div class="meta">
        <span>批次：${r.id}</span>
        <span>截图：${r.shots.length} 张</span>
      </div>
      <div class="btns">
        ${r.video ? `<button class="primary" onclick="openVideo('/runs/${r.id}/${r.video}', '${r.case.replace(/'/g, '')}', '${r.id}', '${r.video_ext || 'mp4'}')">📹 播放带批注游戏/网页录屏</button><a href="/runs/${r.id}/${r.video}" download="${r.id}.${r.video_ext || 'mp4'}"><button>⬇ 下载视频</button></a>` : ''}
        ${r.has_unity_trace ? `<a href="/unity-trace?run=${encodeURIComponent(r.id)}" target="_blank"><button class="trace">🎯 打开 2D 战术雷达回放</button></a>` : ''}
        ${r.has_trace ? `<button class="trace" onclick="openTrace('${r.id}')">🎬 打开 Playwright 时间轴</button>` : ''}
        ${r.shots.length ? `<button onclick="togglePreview('${r.id}','gal')">🖼 查看诊断截图 (${r.shots.length})</button>` : ''}
        ${r.bug_id ? `<button style="color:#dc2626;border-color:#fca5a5;" onclick="rejectBug('${r.bug_id}')">❌ 误判打回 (${r.bug_id})</button>` : ''}
      </div>
      ${r.shots.length ? `<div id="gal_${r.id}" style="display:none;"><div class="gallery">${r.shots.map(s => `
        <a href="/runs/${r.id}/${s}" target="_blank">
          <img src="/runs/${r.id}/${s}" loading="lazy" />
          <span>${s}</span>
        </a>`).join('')}</div></div>` : ''}
    </div>
  `).join('') : '<div class="meta">暂无历史记录</div>';
}

async function updateSlotCount() {
  const n = Number(document.getElementById('uMaxSlots').value || 3);
  await api('/api/unity/slots', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ max_slots: n }) });
  pollSlots();
}
async function syncUnitySlots() {
  const exe = document.getElementById('uExe').value.trim();
  const res = await api('/api/unity/slots', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ action: 'sync', exe }) });
  alert(res.message || '已同步');
  pollSlots();
}
async function pollSlots() {
  try {
    const data = await api('/api/unity/slots');
    const sel = document.getElementById('uMaxSlots');
    if (sel && data.max_slots) sel.value = String(data.max_slots);
    const bar = document.getElementById('slotsBar');
    if (!bar) return;
    bar.innerHTML = (data.slots || []).map(s => {
      const cls = s.busy ? 'b-info' : 'b-ok';
      const txt = s.busy ? `槽位#${s.id} 运行中 :${s.emergent_port} (${(s.label||'').slice(0,18)})` : `槽位#${s.id} 空闲 :${s.emergent_port}`;
      return `<span class="badge ${cls}" title="${s.slot_dir || '按需自动创建'}">${txt}</span>`;
    }).join('');
  } catch {}
}

let prevRunning = 0;
async function pollJob() {
  const data = await api('/api/job');
  pollSlots();
  const jobs = data.jobs || [];
  const runningJobs = jobs.filter(j => j.running);
  const b = document.getElementById('jobBadge');
  b.textContent = runningJobs.length ? `运行中 ${runningJobs.length} 个任务` : '空闲';
  b.className = 'badge ' + (runningJobs.length ? 'b-info' : 'b-ok');
  const jl = document.getElementById('jobsList');
  if (jl) {
    jl.innerHTML = runningJobs.map(j => `
      <div style="display:flex;justify-content:space-between;align-items:center;padding:6px 10px;border:1px solid var(--border);border-radius:7px;margin-bottom:6px;font-size:12.5px;">
        <span>${j.kind === 'cli' ? '🤖 命令行' : (j.kind === 'unity' ? '🎮 Unity' : '🌐 浏览器')} <b>${j.id}</b> · ${j.case}</span>
        <button style="color:#dc2626;border-color:#fca5a5;padding:3px 8px;" onclick="stopJob('${j.id}')">⏹ 停止</button>
      </div>
    `).join('');
  }
  const latest = jobs[jobs.length - 1];
  if (latest && latest.logs && latest.logs.length) {
    const pre = document.getElementById('liveLog');
    pre.textContent = latest.logs.join('\n');
    pre.scrollTop = pre.scrollHeight;
  }
  if (prevRunning > runningJobs.length) refreshAll();
  prevRunning = runningJobs.length;
}

renderUnityPresets();
renderPresets();
restoreFixerCfg();
switchMode(CURRENT_MODE);
refreshAll();
setInterval(pollJob, 1500);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _json(self, obj, code=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _serve_file_with_range(self, target: Path):
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix.lower() == ".mp4":
            ctype = "video/mp4"
        elif target.suffix.lower() == ".webm":
            ctype = "video/webm"
        elif target.suffix.lower() == ".jsonl":
            ctype = "text/plain; charset=utf-8"

        total_size = target.stat().st_size
        range_hdr = self.headers.get("Range")
        if range_hdr:
            m = re.match(r"bytes=(\d*)-(\d*)", range_hdr.strip())
            if m:
                start = int(m.group(1)) if m.group(1) else 0
                end = int(m.group(2)) if m.group(2) else total_size - 1
                end = min(end, total_size - 1)
                if start <= end < total_size:
                    length = end - start + 1
                    self.send_response(206)
                    self.send_header("Content-Type", ctype or "application/octet-stream")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
                    self.send_header("Content-Length", str(length))
                    self.end_headers()
                    with target.open("rb") as f:
                        f.seek(start)
                        remaining = length
                        while remaining > 0:
                            chunk = f.read(min(65536, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
                    return

        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(total_size))
        self.end_headers()
        with target.open("rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path
        if p == "/":
            raw = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif p == "/unity-trace":
            if UNITY_TRACE_HTML.exists():
                raw = UNITY_TRACE_HTML.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                self.send_error(404)
        elif p == "/api/cases":
            self._json(list_cases())
        elif p == "/api/runs":
            self._json(list_runs())
        elif p == "/api/bugs":
            self._json(load_bugs())
        elif p == "/api/unity/slots":
            self._json(UNITY_POOL.list_slots())
        elif p == "/api/bugs/next":
            qs = urllib.parse.parse_qs(parsed.query)
            req_repo = (qs.get("repo") or [""])[0].strip()
            worker = (qs.get("worker") or ["desktop"])[0].strip()
            picked = claim_next_bug(req_repo=req_repo, worker_name=worker)
            if not picked:
                self._json({"has_bug": False, "message": "当前暂无待修复工单"})
            else:
                self._json({
                    "has_bug": True,
                    "bug": picked,
                    "notify_fixed_url": "http://127.0.0.1:39899/api/bugs/notify-fixed",
                    "dismiss_url": "http://127.0.0.1:39899/api/bugs/dismiss",
                    "notify_body_example": {"id": picked["id"], "summary": "已完成修复并部署"},
                })
        elif p == "/api/bugs/export":
            qs = urllib.parse.parse_qs(parsed.query)
            fmt = (qs.get("fmt") or ["csv"])[0].lower()
            items = load_bugs()
            if fmt == "json":
                raw = json.dumps(items, ensure_ascii=False, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", "attachment; filename=bugs_report.json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                import csv, io
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["编号", "类型", "状态", "级别", "标题", "入口/场景", "判定依据", "预期效果", "实际现象", "改进建议", "轮次", "创建时间"])
                for b in items:
                    w.writerow([
                        b.get("id", ""), b.get("target_type", "web"), b.get("status", ""), b.get("level", ""),
                        b.get("title", ""), b.get("url", ""), b.get("source", ""), b.get("expected", ""),
                        b.get("actual", ""), b.get("fix_idea", ""), b.get("round", 0), b.get("created_at", "")
                    ])
                raw = ("\ufeff" + buf.getvalue()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", "attachment; filename=bugs_report.csv")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        elif p == "/api/job":
            with JOB_LOCK:
                self._json({"jobs": list(JOBS.values())[-10:]})
        elif p.startswith("/runs/"):
            rel = urllib.parse.unquote(p[len("/runs/"):])
            target = (RUNS_DIR / rel).resolve()
            if not str(target).startswith(str(RUNS_DIR.resolve())) or not target.is_file():
                self.send_error(404)
                return
            self._serve_file_with_range(target)
        else:
            self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        if self.path == "/api/run":
            ok, msg = start_replay(body.get("file", ""), int(body.get("slow", 600)), bool(body.get("headless", False)), body.get("exe", ""))
            self._json({"ok": ok, "message": msg})
        elif self.path == "/api/emergent":
            ok, msg = start_emergent(
                body.get("start_url", "http://localhost:3000"),
                body.get("goal", "自由探索寻找平台缺陷"),
                body.get("model", os.environ.get("QA_MODEL", "gpt-4o-mini")),
                int(body.get("max_steps", 50)),
                bool(body.get("headless", False)),
                body.get("username", ""),
                body.get("password", ""),
                float(body.get("duration_minutes", 0)),
                body.get("engine", "browser-use"),
                bool(body.get("vision", True)),
                bool(body.get("auto_fix", False)),
                body.get("fixer", "dsh"),
                body.get("repo_dir", ""),
            )
            self._json({"ok": ok, "message": msg})
        elif self.path == "/api/unity/emergent":
            ok, msg = start_unity_emergent(body)
            self._json({"ok": ok, "message": msg})
        elif self.path == "/api/unity/slots":
            if body.get("max_slots"):
                n = UNITY_POOL.set_max_slots(int(body["max_slots"]))
                self._json({"ok": True, "message": f"并发槽位数已设为 {n}", **UNITY_POOL.list_slots()})
            elif body.get("action") == "sync":
                exe = str(body.get("exe") or os.environ.get("QUESTPOOL_UNITY_EXE", ""))
                synced = UNITY_POOL.sync_all_idle_slots(exe)
                self._json({"ok": True, "message": f"已预建并同步 {len(synced)} 个空闲槽位的最新 DLL", "synced": synced, **UNITY_POOL.list_slots()})
            else:
                self._json({"ok": True, **UNITY_POOL.list_slots()})
        elif self.path == "/api/config":
            if body.get("fixer"):
                LIVE_FIXER_CFG["fixer"] = body["fixer"]
            if body.get("repo_dir"):
                LIVE_FIXER_CFG["repo_dir"] = body["repo_dir"]
            self._json({"ok": True, "config": LIVE_FIXER_CFG})
        elif self.path in ("/api/bugs/dispatch", "/api/bugs/auto-dispatch"):
            vcfg = {
                "model": body.get("model", os.environ.get("QA_MODEL", "gpt-4o-mini")),
                "username": body.get("username", ""),
                "password": body.get("password", ""),
                "exe": body.get("exe", ""),
                "width": body.get("width", 0),
                "height": body.get("height", 0),
                "timescale": body.get("timescale", 0),
            }
            use_fixer = LIVE_FIXER_CFG["fixer"] if self.path == "/api/bugs/auto-dispatch" else body.get("fixer", LIVE_FIXER_CFG["fixer"])
            use_repo = LIVE_FIXER_CFG["repo_dir"] if self.path == "/api/bugs/auto-dispatch" else body.get("repo_dir", LIVE_FIXER_CFG["repo_dir"])
            ok, msg = dispatch_bug_to_fixer(
                body.get("id", ""),
                use_fixer,
                use_repo,
                verify_cfg=vcfg,
            )
            self._json({"ok": ok, "message": msg})
        elif self.path == "/api/bugs/notify-fixed":
            ok, msg = trigger_bug_verify(
                body.get("id", ""),
                body.get("summary", ""),
                body.get("model", os.environ.get("QA_MODEL", "gpt-4o-mini")),
                body.get("username", ""),
                body.get("password", ""),
                body.get("exe", ""),
            )
            self._json({"ok": ok, "message": msg})
        elif self.path == "/api/bugs/dismiss":
            bid = body.get("id", "")
            reason = body.get("reason", "重复或误报")
            new_st = body.get("status", "DISMISSED").upper()
            if new_st not in ("DISMISSED", "DUPLICATE"):
                new_st = "DISMISSED"
            items = load_bugs()
            bug = next((b for b in items if b.get("id") == bid), None)
            if not bug:
                self._json({"ok": False, "message": f"未找到缺陷 {bid}"}, 404)
            else:
                bug["status"] = new_st
                bug.setdefault("history", []).append(f"已关闭 ({new_st})：{reason}")
                save_bugs(items)
                self._json({"ok": True, "message": f"{bid} 已标记为 {new_st}"})
        elif self.path.startswith("/api/bugs/verify-result"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            bid = (qs.get("id") or [body.get("id", "")])[0]
            ok, msg = handle_verify_result(bid, bool(body.get("fixed")), body.get("evidence", ""), body.get("remaining_issue", ""))
            self._json({"ok": ok, "message": msg})
        elif self.path == "/api/stop":
            ok, msg = stop_active_job(body.get("id", ""))
            self._json({"ok": ok, "message": msg})
        elif self.path == "/api/trace":
            ok, msg = open_trace_viewer(body.get("id", ""))
            self._json({"ok": ok, "message": msg})
        else:
            self._json({"ok": False, "message": "Not found"}, 404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=39899)
    args = ap.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"QA_DASHBOARD_READY http://127.0.0.1:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
