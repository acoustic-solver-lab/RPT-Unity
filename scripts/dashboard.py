#!/usr/bin/env python3
"""
Emergent QA Replay & Trace Web Console (dashboard.py)
Unified Zero-CLI visual control panel for BOTH Unity Games & Web Apps:
  - Web Browser Mode: Playwright + browser-use / solo recording, F12 console & HTTP error capture, Trace Viewer
    with burned-in Chinese HUD / 4-line red diagnosis cards / 2D mini-radar, run 0-token
    Unity replays, inspect 2D tactical radar trace replay, and close the auto-fix/verify loop.
  - Web Browser Mode: original browser-use 1.0 + emergent_agent + Playwright replay & trace.zip.
  - Shared Closed-Loop Ticket Pool (memory/bugs_store.json): auto-dispatch to DSH/Claude/Codex
    or desktop agent claim (/api/bugs/next), auto-verify on notify-fixed, bounce back up to 3 rounds.

Run: py -3 scripts/dashboard.py --port 39900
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

try:
    from unity_sandbox_pool import UnitySandboxPool
except ImportError:
    class UnitySandboxPool:
        def __init__(self, *a, **kw): pass
        def status(self): return {"ok": False, "slots": [], "note": "web-only mode"}
        def list_slots(self): return []
        def acquire(self, *a, **kw): raise RuntimeError("UnitySandboxPool not available in questpool-web")
        def release(self, *a, **kw): pass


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
TERM_SKILL_ROOT = Path(os.environ.get("QUESTPOOL_TERM_DIR", str(SKILL_ROOT / "_disabled_term")))
TERM_RUNTIME_DIR = TERM_SKILL_ROOT / "runtime"
TERM_CTL_PY = TERM_SKILL_ROOT / "scripts" / "term_solo_ctl.py"
TERM_REPLAY_PY = TERM_SKILL_ROOT / "scripts" / "term_replay.py"
TERM_BUGS_STORE = TERM_RUNTIME_DIR / "bugs_store.json"
TERM_SESSIONS_JSON = TERM_RUNTIME_DIR / "sessions.json"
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
    term_cases_dir = TERM_RUNTIME_DIR / "cases"
    if term_cases_dir.exists():
        for p in sorted(term_cases_dir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
                cmds = data.get("commands") or data.get("steps") or []
                items.append({
                    "file": p.name,
                    "name": f"终端回放：{data.get('case_name') or data.get('name') or p.stem}",
                    "target_type": "terminal",
                    "steps": len(cmds),
                    "has_teardown": False,
                    "bugs_count": 0,
                    "term_case_path": str(p),
                })
            except Exception as e:
                items.append({"file": p.name, "name": p.stem, "target_type": "terminal", "steps": 0, "error": str(e)})
    return items


def list_runs():
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    all_bugs = load_bugs()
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
        run_bugs_cnt = sum(
            1 for b in all_bugs
            if b.get("run_id") == d.name or (d.name and d.name in str(b.get("screenshot", "")))
        )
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
            "run_bugs_count": run_bugs_cnt,
            "fails": fails,
        })
    if TERM_SESSIONS_JSON.exists():
        try:
            term_sessions = json.loads(TERM_SESSIONS_JSON.read_text(encoding="utf-8-sig"))
            for s in term_sessions[:20]:
                sid = s.get("session_id", "")
                rec_p = s.get("recording_path", "")
                log_p = s.get("log_path", "")
                shots_raw = s.get("screenshots") or []
                rec_rel = _term_path_to_rel(rec_p)
                log_rel = _term_path_to_rel(log_p)
                shots_rel = [_term_path_to_rel(x) for x in shots_raw if _term_path_to_rel(x)]
                run_bugs_cnt = sum(
                    1 for b in all_bugs
                    if sid and (b.get("run_id") == sid or sid in str(b.get("screenshot", "")) or sid in str(b.get("log_path", "")))
                )
                items.append({
                    "id": sid,
                    "case": f"终端任务：{s.get('case_name', sid)}",
                    "target_type": "terminal",
                    "bug_id": "",
                    "fixed": None,
                    "has_trace": False,
                    "has_unity_trace": False,
                    "video": rec_rel,
                    "video_ext": Path(rec_p).suffix.lstrip(".") if rec_p else "webp",
                    "term_log": log_rel,
                    "shots": shots_rel,
                    "steps_done": s.get("commands_count", 0),
                    "bugs_hit": s.get("alerts_count", 0),
                    "run_bugs_count": run_bugs_cnt,
                    "fails": 1 if s.get("status") == "FAILED" else 0,
                })
        except Exception:
            pass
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


def _term_path_to_rel(p_str: str) -> str:
    if not p_str:
        return ""
    try:
        p = Path(p_str).resolve()
        root = TERM_RUNTIME_DIR.resolve()
        if str(p).lower().startswith(str(root).lower()):
            return p.relative_to(root).as_posix()
    except Exception:
        pass
    return ""


def start_term_run(case_name: str, shell: str, cmd_text: str, cwd: str = "", stall_seconds: int = 60):
    if not TERM_CTL_PY.exists():
        return False, f"未找到 questpool-term 技能脚本: {TERM_CTL_PY}"
    case_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", (case_name or "term-job").strip()) or "term-job"
    shell = (shell or "powershell").strip()
    cmd_text = (cmd_text or "").strip()
    if not cmd_text:
        return False, "请先填写要执行的终端命令"
    port = 39892
    runner = (
        f"import subprocess, sys, time; "
        f"ctl={str(TERM_CTL_PY)!r}; "
        f"subprocess.run([sys.executable, ctl, 'start', '--port', '{port}', '--case-name', {case_name!r}, '--stall-seconds', '{int(stall_seconds)}'] + (['--cwd', {cwd!r}] if {bool(cwd.strip())} else []), check=True); "
        f"time.sleep(1.0); "
        f"r = subprocess.run([sys.executable, ctl, 'run', '--port', '{port}', '--shell', {shell!r}, '--cmd', {cmd_text!r}]); "
        f"subprocess.run([sys.executable, ctl, 'close', '--port', '{port}']); "
        f"sys.exit(r.returncode)"
    )
    ok, msg, _ = _spawn_job(f"终端录屏 {case_name}", [sys.executable, "-c", runner], kind="cli")
    return ok, msg


def start_term_replay(case_file: str):
    if not TERM_REPLAY_PY.exists():
        return False, f"未找到 term_replay.py: {TERM_REPLAY_PY}"
    target = (TERM_RUNTIME_DIR / "cases" / Path(case_file).name).resolve()
    if not target.exists():
        return False, f"终端用例不存在: {target.name}"
    ok, msg, _ = _spawn_job(f"终端回放 {target.name}", [sys.executable, str(TERM_REPLAY_PY), str(target)], kind="cli")
    return ok, msg


def load_all_bugs_merged():
    merged = list(load_bugs())
    if TERM_BUGS_STORE.exists():
        try:
            tbugs = json.loads(TERM_BUGS_STORE.read_text(encoding="utf-8-sig"))
            for tb in tbugs:
                item = dict(tb)
                item.setdefault("target_type", "terminal")
                if not item.get("url") and item.get("cmd"):
                    item["url"] = item["cmd"]
                merged.append(item)
        except Exception:
            pass
    return merged


def delete_bug_by_id(bug_id: str) -> tuple[bool, str]:
    bid = (bug_id or "").strip()
    if not bid:
        return False, "缺少工单 ID"
    items = load_bugs()
    kept = [b for b in items if b.get("id") != bid]
    if len(kept) < len(items):
        save_bugs(kept)
        return True, f"已删除工单 {bid}"
    if TERM_BUGS_STORE.exists():
        try:
            titems = json.loads(TERM_BUGS_STORE.read_text(encoding="utf-8-sig"))
            tkept = [b for b in titems if b.get("id") != bid]
            if len(tkept) < len(titems):
                TERM_BUGS_STORE.write_text(json.dumps(tkept, ensure_ascii=False, indent=2), encoding="utf-8")
                return True, f"已删除终端工单 {bid}"
        except Exception as e:
            return False, f"删除终端工单失败: {e}"
    return False, f"未找到工单 {bid}"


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
        f"Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:39900/api/bugs/notify-fixed' "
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


def trigger_bug_verify(bug_id: str, fix_summary: str = "", model: str = "", username: str = "", password: str = "", exe: str = "", spawn_agent: bool = False):
    items = load_bugs()
    bug = next((b for b in items if b.get("id") == bug_id), None)
    if not bug:
        return False, f"未找到缺陷 {bug_id}"
    if bug.get("status") == "VERIFYING":
        return True, f"{bug_id} 正在验收中，跳过重复触发"
    vcfg = bug.get("verify_cfg") or {}
    use_model = model or vcfg.get("model") or os.environ.get("QA_MODEL", "gpt-4o-mini")
    cb_url = f"http://127.0.0.1:39900/api/bugs/verify-result?id={urllib.parse.quote(bug_id)}"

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
    if not spawn_agent:
        bug.setdefault("history", []).append(f"收到修复完成通知（{fix_summary or '研发回调'}），已进入 VERIFYING 待验队列，等待独立 QA Harness 复测")
        save_bugs(items)
        return True, f"{bug_id} 已进入 VERIFYING 待验队列，等待独立 QA 裁判复测（如需立即拉起内置 browser-use，请传 auto_verify=true）"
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


def _extract_png_from_text(text: str) -> str:
    if not text:
        return ""
    m = re.search(r'([A-Za-z]:\\[^\s"\'<>|]+?\.png|/[^\s"\'<>|]+?\.png)', text, re.IGNORECASE)
    if m and Path(m.group(1)).is_file():
        return m.group(1)
    return ""


def handle_verify_result(
    bug_id: str,
    fixed: bool,
    evidence: str,
    remaining_issue: str,
    verify_screenshot: str = "",
    verify_url: str = "",
):
    items = load_bugs()
    bug = next((b for b in items if b.get("id") == bug_id), None)
    if not bug:
        return False, "bug not found"
    if fixed:
        # === 反摆烂 5 道服务端硬门禁（任一条不过直接拒绝 FIXED）===
        orig_shot = str(bug.get("screenshot") or "").strip()
        orig_url = str(bug.get("url") or "").strip()
        v_shot = (verify_screenshot or "").strip() or _extract_png_from_text(evidence)
        v_url = (verify_url or "").strip()

        # 门禁 1: 必须有真实存在的新实拍截图（>=15KB，且不能拿缺陷原图顶包）
        if not v_shot:
            msg = "⛔ 拒绝虚假验收：未提供验收后的新实拍截图（verify_screenshot）。严禁仅凭代码提交/构建/HTTP 200 直接通过，必须真机进入目标页面截图。"
            bug.setdefault("history", []).append(msg)
            save_bugs(items)
            return False, msg
        v_path = Path(v_shot)
        if not v_path.is_file() or v_path.stat().st_size < 15360:
            msg = f"⛔ 拒绝虚假验收：验收截图不存在或文件过小（{v_shot}），疑似空白图或伪造路径。"
            bug.setdefault("history", []).append(msg)
            save_bugs(items)
            return False, msg
        if orig_shot:
            try:
                if v_path.resolve() == Path(orig_shot).resolve():
                    msg = "⛔ 拒绝虚假验收：验收截图与缺陷原图是同一个文件，严禁拿旧图顶包。"
                    bug.setdefault("history", []).append(msg)
                    save_bugs(items)
                    return False, msg
            except Exception:
                pass
        # 校验新图修改时间不能早于工单创建时间（允许 60s 缓冲）
        try:
            c_str = str(bug.get("created_at") or "").strip()
            if c_str:
                from datetime import datetime as _dt
                c_ts = _dt.strptime(c_str, "%Y-%m-%d %H:%M:%S").timestamp()
                if v_path.stat().st_mtime + 60 < c_ts:
                    msg = f"⛔ 拒绝虚假验收：验收截图时间早于工单创建时间（{c_str}），严禁拿历史旧图顶包。"
                    bug.setdefault("history", []).append(msg)
                    save_bugs(items)
                    return False, msg
        except Exception:
            pass

        # 门禁 2: 禁止停在登录页过审
        orig_path = urllib.parse.urlparse(orig_url).path.rstrip("/").lower() if orig_url else ""
        v_path_url = urllib.parse.urlparse(v_url).path.rstrip("/").lower() if v_url else ""
        if v_url and any(k in v_path_url for k in ("/login", "/signin", "/auth")) and not any(k in orig_path for k in ("/login", "/signin", "/auth")):
            msg = f"⛔ 拒绝摆烂验收：验收页面仍停留在登录页（{v_url}），未进入目标业务页面（{orig_url}）。"
            bug.setdefault("history", []).append(msg)
            save_bugs(items)
            return False, msg

        # 门禁 3: 若原缺陷在具体业务子路由，禁止只停在根首页 '/' 过审
        if orig_path and orig_path not in ("", "/", "/home", "/dashboard") and v_url and v_path_url in ("", "/"):
            msg = f"⛔ 拒绝摆烂验收：验收页面停留在根首页（{v_url}），未进入缺陷复现路由（{orig_path}）。"
            bug.setdefault("history", []).append(msg)
            save_bugs(items)
            return False, msg

        # 门禁 4: 证据描述不得过短
        if len((evidence or "").strip()) < 10:
            msg = "⛔ 拒绝虚假验收：evidence 过短，请写清在目标页面的真实操作与视觉/DOM 核验结果。"
            bug.setdefault("history", []).append(msg)
            save_bugs(items)
            return False, msg

        bug["status"] = "FIXED"
        bug["verify_screenshot"] = str(v_path)
        if v_url:
            bug["verify_url"] = v_url
        bug["verified_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        bug.setdefault("history", []).append(f"✅ 第 {bug.get('round', 1)} 轮验收通过（实拍图：{v_path.name}）：{evidence}")
        save_bugs(items)
        return True, "已通过硬门禁校验并标记为已解决"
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
        return True, "已打回为 STILL_BROKEN，工单已重新进入待修复队列（等待 Harness 领单或手动派发）"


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
        "--auto-dispatch-url", "http://127.0.0.1:39900/api/bugs/auto-dispatch",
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
    scene = str(body.get("scene") or "park").strip()
    model = str(body.get("model") or os.environ.get("QA_MODEL", "gpt-4o-mini")).strip()
    goal = str(body.get("goal") or "按真实玩法规则自主探索，排查 3D 卡模、镜头遮挡、战斗判定与 C# 异常").strip()
    max_steps = int(body.get("max_steps", 15))
    duration_minutes = float(body.get("duration_minutes", 0.0))
    width = int(body.get("width", 960))
    height = int(body.get("height", 540))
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
                "--auto-dispatch-url", "http://127.0.0.1:39900/api/bugs/auto-dispatch",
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


FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0%" stop-color="#6366f1"/><stop offset="100%" stop-color="#4338ca"/>'
    '</linearGradient></defs>'
    '<rect width="64" height="64" rx="15" fill="url(#g)"/>'
    '<path d="M46 32a14 14 0 1 1-4.1-9.9" fill="none" stroke="#ffffff" stroke-width="5" stroke-linecap="round"/>'
    '<polygon points="43,14 48,24 37,24" fill="#ffffff"/>'
    '<polygon points="27,25 40,32 27,39" fill="#ffffff"/>'
    '<circle cx="49" cy="49" r="7" fill="#22c55e" stroke="#4338ca" stroke-width="2.5"/>'
    '</svg>'
)


HTML_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>RPT Unity · 视觉实证 QA 控制台</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg" />
<link rel="shortcut icon" href="/favicon.svg" />
<style>
  :root {
    --bg: #f8fafc;
    --surface: #ffffff;
    --sidebar: #0f172a;
    --sidebar-hover: #1e293b;
    --sidebar-active: rgba(37, 99, 235, 0.22);
    --text: #0f172a;
    --text-sec: #475569;
    --muted: #64748b;
    --border: #e2e8f0;
    --border-strong: #cbd5e1;
    --primary: #2563eb;
    --primary-hover: #1d4ed8;
    --danger: #dc2626;
    --ok: #15803d;
    --warn: #b45309;
    --radius: 8px;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg);
    color: var(--text);
    font-size: 13px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  .app-shell { display: flex; min-height: 100vh; }

  /* Left Enterprise Sidebar */
  aside.sidebar {
    width: 228px;
    flex-shrink: 0;
    background: var(--sidebar);
    color: #e2e8f0;
    display: flex;
    flex-direction: column;
    border-right: 1px solid #1e293b;
    position: sticky;
    top: 0;
    height: 100vh;
  }
  .brand {
    height: 56px;
    padding: 0 18px;
    display: flex;
    align-items: center;
    gap: 10px;
    border-bottom: 1px solid rgba(148, 163, 184, 0.14);
  }
  .brand-mark {
    width: 30px;
    height: 26px;
    border-radius: 6px;
    background: #2563eb;
    color: #fff;
    display: flex;
    align-items: center;
    justify-content: center;
    font-weight: 800;
    font-size: 11px;
    letter-spacing: 0.2px;
  }
  .brand-name { font-weight: 700; font-size: 14px; color: #f8fafc; letter-spacing: 0.2px; }
  .brand-tag { font-size: 10.5px; color: #94a3b8; display: block; margin-top: -2px; }
  .nav-group { padding: 14px 10px 4px; }
  .nav-label { font-size: 11px; font-weight: 600; color: #64748b; text-transform: uppercase; letter-spacing: 0.6px; padding: 0 10px 6px; }
  .nav-item {
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 9px;
    padding: 8px 10px;
    margin-bottom: 2px;
    border: none;
    border-radius: 6px;
    background: transparent;
    color: #cbd5e1;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    text-align: left;
    transition: background .12s, color .12s;
  }
  .nav-item:hover { background: var(--sidebar-hover); color: #fff; }
  .nav-item.active { background: var(--sidebar-active); color: #fff; font-weight: 600; box-shadow: inset 2px 0 0 #3b82f6; }
  .nav-item .nav-left { display: flex; align-items: center; gap: 9px; }
  .nav-item .nav-cnt { font-size: 11px; padding: 1px 6px; border-radius: 999px; background: rgba(148,163,184,.18); color: #cbd5e1; font-weight: 600; }
  .nav-item.active .nav-cnt { background: rgba(59,130,246,.35); color: #dbeafe; }
  .sidebar-footer {
    margin-top: auto;
    padding: 12px 16px;
    border-top: 1px solid rgba(148, 163, 184, 0.14);
    font-size: 11.5px;
    color: #64748b;
  }

  /* Main Area */
  .main-wrap { flex: 1; min-width: 0; display: flex; flex-direction: column; }
  header.topbar {
    height: 56px;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    padding: 0 24px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    position: sticky;
    top: 0;
    z-index: 20;
  }
  .topbar-left { display: flex; align-items: center; gap: 12px; min-width: 0; }
  .topbar-title { margin: 0; font-size: 15px; font-weight: 700; color: var(--text); }
  .topbar-sub { font-size: 12px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .topbar-right { display: flex; align-items: center; gap: 10px; }
  .mode-tabs { display: inline-flex; background: #f1f5f9; padding: 3px; border-radius: 7px; border: 1px solid var(--border); }
  .mode-tabs button {
    background: transparent;
    color: var(--text-sec);
    border: none;
    padding: 4px 11px;
    border-radius: 5px;
    font-weight: 600;
    font-size: 12px;
    cursor: pointer;
  }
  .mode-tabs button.active, .mode-tabs button.active.web-active {
    background: #fff;
    color: var(--primary);
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
  }

  .content { padding: 20px 24px 40px; max-width: 1440px; width: 100%; }

  /* KPI Metric Strip */
  .kpi-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; margin-bottom: 20px; }
  .kpi-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 14px 16px;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
  }
  .kpi-label { font-size: 12px; color: var(--muted); font-weight: 500; }
  .kpi-val { font-size: 24px; font-weight: 700; color: var(--text); margin-top: 4px; letter-spacing: -0.5px; }
  .kpi-val.danger { color: var(--danger); }
  .kpi-val.ok { color: var(--ok); }
  .kpi-sub { font-size: 11.5px; color: var(--muted); margin-top: 2px; }

  /* Workspace Grid & Cards */
  .workspace-grid { display: grid; grid-template-columns: 1fr 1.2fr; gap: 18px; align-items: stretch; }
  .workspace-grid.single-col { grid-template-columns: 1fr; }
  #colLeft, #colRight { display: flex; flex-direction: column; min-width: 0; }
  #cardJobs { flex: 1; display: flex; flex-direction: column; margin-bottom: 0; }
  #cardJobs details.log-fold { flex: 1; display: flex; flex-direction: column; }
  #cardJobs pre.log { flex: 1; min-height: 220px; height: auto; }
  #cardBugs { flex: 1; display: flex; flex-direction: column; margin-bottom: 0; }
  #bugsList { flex: 1; display: flex; flex-direction: column; }
  #bugsList .pager { margin-top: auto; }
  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 16px 18px;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
    margin-bottom: 16px;
  }
  .card-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 10px;
    padding-bottom: 12px;
    margin-bottom: 14px;
    border-bottom: 1px solid #f1f5f9;
  }
  .card-title { margin: 0; font-size: 14px; font-weight: 700; color: var(--text); display: flex; align-items: center; gap: 8px; }
  .card-desc { font-size: 12px; color: var(--muted); margin-top: 2px; }

  /* Rows & Tables */
  .row {
    width: 100%;
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 12px 14px;
    margin-bottom: 10px;
    display: flex;
    flex-direction: column;
    gap: 8px;
    background: #fff;
    transition: border-color .12s, box-shadow .12s;
  }
  .row:hover { border-color: var(--border-strong); box-shadow: 0 2px 6px rgba(15, 23, 42, 0.04); }
  .row-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; }
  .title { font-weight: 600; font-size: 13.5px; color: var(--text); }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px; color: var(--muted); }
  .meta { font-size: 12px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 12px; }
  .btns { display: flex; flex-wrap: wrap; gap: 7px; align-items: center; }

  /* Form Controls & Buttons */
  button, select, input.inp {
    font-family: inherit;
    font-size: 12.5px;
    border-radius: 6px;
    padding: 6px 11px;
    border: 1px solid var(--border-strong);
    background: #fff;
    color: var(--text);
    transition: background .12s, border-color .12s;
  }
  input.inp:focus, select:focus { outline: none; border-color: var(--primary); box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.12); }
  button { cursor: pointer; font-weight: 500; display: inline-flex; align-items: center; gap: 5px; }
  button:hover { background: #f8fafc; border-color: #94a3b8; }
  button.primary { background: var(--primary); color: #fff; border-color: var(--primary); font-weight: 600; }
  button.primary:hover { background: var(--primary-hover); border-color: var(--primary-hover); }
  button.trace { background: #f8fafc; color: var(--text); border-color: var(--border-strong); font-weight: 600; }
  button.trace:hover { background: #f1f5f9; border-color: #94a3b8; }
  button.danger { background: #fff; color: var(--danger); border-color: #fecaca; }
  button.danger:hover { background: #fef2f2; border-color: #f87171; }
  button:disabled { opacity: .5; cursor: not-allowed; }
  a { text-decoration: none; }

  /* Status Pills */
  .badge { display: inline-flex; align-items: center; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; border: 1px solid transparent; }
  .b-bug { background: #fef2f2; color: #b91c1c; border-color: #fecaca; }
  .b-ok { background: #f0fdf4; color: #15803d; border-color: #bbf7d0; }
  .b-info { background: #eff6ff; color: #1d4ed8; border-color: #bfdbfe; }
  .b-unity { background: #f5f3ff; color: #6d28d9; border-color: #ddd6fe; }
  .b-warn { background: #fffbeb; color: #b45309; border-color: #fde68a; }

  /* Filter Pills */
  .filter-bar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 12px; }
  .pill-group { display: inline-flex; gap: 4px; background: #f1f5f9; padding: 3px; border-radius: 6px; }
  .pill-btn { border: none; background: transparent; padding: 4px 10px; border-radius: 4px; font-size: 12px; color: var(--text-sec); cursor: pointer; font-weight: 500; }
  .pill-btn.active { background: #fff; color: var(--text); font-weight: 600; box-shadow: 0 1px 2px rgba(15,23,42,.08); }

  /* Issue Card Layout */
  .issue-body { display: flex; gap: 14px; align-items: flex-start; }
  .issue-thumb {
    width: 176px;
    height: 106px;
    object-fit: cover;
    border-radius: 6px;
    border: 1px solid var(--border);
    flex-shrink: 0;
    cursor: zoom-in;
    background: #f1f5f9;
  }
  .issue-detail { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 5px; }
  .kv-line { font-size: 12px; color: var(--text-sec); word-break: break-all; }
  .kv-line b { color: var(--text); font-weight: 600; }

  /* Auto-loop Banner */
  .loop-box {
    font-size: 12px;
    display: flex;
    align-items: center;
    gap: 8px;
    background: #f8fafc;
    border: 1px solid var(--border);
    padding: 8px 11px;
    border-radius: 6px;
    color: var(--text-sec);
    font-weight: 500;
  }

  pre.log { background: #0f172a; color: #cbd5e1; padding: 12px 14px; border-radius: 6px; font-size: 11.5px; font-family: ui-monospace, Consolas, monospace; height: 220px; overflow: auto; margin: 8px 0 0; white-space: pre-wrap; border: 1px solid #1e293b; }
  .gallery { display: grid; grid-template-columns: repeat(auto-fill, minmax(168px, 1fr)); gap: 10px; margin-top: 10px; }
  .gallery a { display: block; border: 1px solid var(--border); border-radius: 6px; overflow: hidden; color: var(--text); background: #f8fafc; }
  .gallery img { width: 100%; height: 102px; object-fit: cover; display: block; }
  .gallery span { display: block; padding: 4px 7px; font-size: 11px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .toolbar { display: flex; gap: 8px; align-items: center; margin-bottom: 12px; }
  details.log-fold { margin-top: 10px; }
  details.log-fold summary { cursor: pointer; font-size: 12px; color: var(--muted); user-select: none; }

  /* Modals (Video & Image Lightbox) */
  .video-modal { position: fixed; inset: 0; background: rgba(2, 6, 23, .88); backdrop-filter: blur(4px); z-index: 9999; display: none; flex-direction: column; align-items: center; justify-content: center; padding: 20px; }
  .video-modal.open { display: flex; }
  .video-modal-bar { width: min(94vw, 1440px); display: flex; justify-content: space-between; align-items: center; color: #f8fafc; margin-bottom: 12px; font-size: 14px; font-weight: 600; }
  .video-modal video, .video-modal img.lightbox-img { width: min(94vw, 1440px); max-height: 84vh; border-radius: 8px; background: #000; object-fit: contain; box-shadow: 0 20px 50px rgba(0,0,0,.5); }
  .video-modal button { background: #1e293b; color: #f8fafc; border-color: #334155; }
  .video-modal button:hover { background: #334155; }
  .adv-fold { border: 1px solid var(--border); border-radius: 6px; padding: 7px 10px; background: #f8fafc; }
  .adv-fold summary { cursor: pointer; font-size: 12px; font-weight: 600; color: var(--text-sec); user-select: none; list-style: none; display: flex; align-items: center; justify-content: space-between; }
  .adv-fold summary::after { content: "展开"; font-size: 11px; color: var(--muted); font-weight: 500; }
  .adv-fold[open] summary::after { content: "收起"; }
  .adv-fold-body { margin-top: 10px; display: flex; flex-direction: column; gap: 8px; }
  .case-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 12px; border: 1px solid var(--border); border-radius: 6px; margin-bottom: 8px; background: #fff; }
  .case-row:hover { border-color: var(--border-strong); }
  .export-menu { position: relative; display: inline-block; }
  .export-pop { display: none; position: absolute; right: 0; top: 34px; background: #fff; border: 1px solid var(--border-strong); border-radius: 7px; box-shadow: 0 10px 24px rgba(15,23,42,.12); min-width: 152px; z-index: 50; padding: 4px; }
  .export-pop.open { display: flex; flex-direction: column; gap: 2px; }
  .export-pop a, .export-pop button { width: 100%; text-align: left; border: none; background: transparent; padding: 6px 10px; border-radius: 5px; font-size: 12px; color: var(--text); display: block; cursor: pointer; }
  .export-pop a:hover, .export-pop button:hover { background: #f1f5f9; }
  .issue-thumb { width: 132px; height: 82px; object-fit: cover; border-radius: 5px; border: 1px solid var(--border); flex-shrink: 0; cursor: zoom-in; background: #f1f5f9; }
  .kpi-bar { height: 6px; border-radius: 999px; background: #e2e8f0; overflow: hidden; margin-top: 8px; }
  .kpi-bar > i { display: block; height: 100%; background: var(--primary); border-radius: 999px; }
  .kpi-bar.ok > i { background: var(--ok); }
  .kpi-bar.warn > i { background: #d97706; }
  .kpi-bar.danger > i { background: var(--danger); }
  .ana-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 16px; }
  .bar-row { display: flex; align-items: center; gap: 10px; margin-bottom: 9px; font-size: 12.5px; }
  .bar-label { width: 128px; color: var(--text-sec); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; flex-shrink: 0; }
  .bar-track { flex: 1; height: 10px; background: #f1f5f9; border-radius: 999px; overflow: hidden; }
  .bar-fill { height: 100%; border-radius: 999px; background: var(--primary); }
  .bar-num { width: 54px; text-align: right; font-weight: 600; color: var(--text); font-variant-numeric: tabular-nums; }
  .donut-wrap { display: flex; align-items: center; gap: 22px; padding: 6px 0; }
  .legend-list { flex: 1; display: flex; flex-direction: column; gap: 8px; }
  .legend-item { display: flex; align-items: center; justify-content: space-between; font-size: 12.5px; }
  .legend-left { display: flex; align-items: center; gap: 8px; color: var(--text-sec); }
  .dot { width: 10px; height: 10px; border-radius: 3px; flex-shrink: 0; }
  table.ent-table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  table.ent-table th { text-align: left; font-weight: 600; color: var(--muted); padding: 8px 10px; border-bottom: 1px solid var(--border); background: #f8fafc; font-size: 12px; }
  table.ent-table td { padding: 9px 10px; border-bottom: 1px solid #f1f5f9; color: var(--text); }
  table.ent-table tr:hover td { background: #f8fafc; }
  .flow-strip { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin: 12px 0; padding: 12px 14px; background: #f8fafc; border: 1px solid var(--border); border-radius: 8px; }
  .flow-node { background: #fff; border: 1px solid var(--border-strong); border-radius: 6px; padding: 7px 11px; font-size: 12px; line-height: 1.4; min-width: 124px; }
  .flow-node strong { display: block; color: var(--text); font-size: 12.5px; }
  .flow-node span { color: var(--muted); font-size: 11px; }
  .flow-node.hi { border-color: #93c5fd; background: #eff6ff; }
  .flow-node.ok { border-color: #86efac; background: #f0fdf4; }
  .flow-node.warn { border-color: #fcd34d; background: #fffbeb; }
  .flow-arrow { color: #94a3b8; font-weight: 700; font-size: 14px; user-select: none; }
  .prompt-box { background: #0f172a; color: #e2e8f0; border-radius: 6px; padding: 10px 12px; font-family: ui-monospace, Consolas, monospace; font-size: 12px; display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 8px; }
  .prompt-box button { background: #1e293b; color: #f8fafc; border-color: #334155; flex-shrink: 0; }
  .prompt-box button:hover { background: #334155; }
  .run-bugs-box { margin-top: 10px; padding-top: 10px; border-top: 1px solid #f1f5f9; display: flex; flex-direction: column; gap: 8px; }
  .run-bug-item { display: flex; gap: 12px; align-items: flex-start; padding: 8px 10px; border: 1px solid var(--border); border-radius: 6px; background: #f8fafc; }
  .run-bug-item img { width: 120px; height: 74px; object-fit: cover; border-radius: 4px; border: 1px solid var(--border); flex-shrink: 0; cursor: zoom-in; background: #fff; }
  .pager { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-top: 10px; padding-top: 10px; border-top: 1px solid #f1f5f9; font-size: 12px; color: var(--muted); }
  .pager .btns { gap: 6px; }
  .pager button { padding: 4px 10px; font-size: 12px; }
  .hidden-section { display: none !important; }

  @media (max-width: 1100px) {
    .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .workspace-grid { grid-template-columns: 1fr; }
    aside.sidebar { width: 196px; }
  }
</style>
</head>
<body>
<div class="app-shell">
  <!-- Left Sidebar -->
  <aside class="sidebar">
    <div class="brand">
      <div class="brand-mark" style="background:#4f46e5;">U3D</div>
      <div>
        <div class="brand-name">RPT</div>
        <span class="brand-tag">Unity 3D TestOps</span>
      </div>
    </div>

    <div class="nav-group">
      <div class="nav-label">工作台</div>
      <button class="nav-item active" id="navAnalytics" onclick="switchView('analytics')">
        <span class="nav-left">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg>
          效能总览 (KPI)
        </span>
      </button>
      <button class="nav-item" id="navIssues" onclick="switchView('issues')">
        <span class="nav-left">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>
          缺陷工单池
        </span>
        <span class="nav-cnt" id="navCntBugs">0</span>
      </button>
      <button class="nav-item" id="navRuns" onclick="switchView('runs')">
        <span class="nav-left">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="23 7 16 12 23 17 23 7"/><rect x="1" y="5" width="15" height="14" rx="2"/></svg>
          录屏与批次
        </span>
        <span class="nav-cnt" id="navCntRuns">0</span>
      </button>
      <button class="nav-item" id="navCases" onclick="switchView('cases')">
        <span class="nav-left">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="9 11 12 14 22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/></svg>
          0-Token 用例库
        </span>
        <span class="nav-cnt" id="navCntCases">0</span>
      </button>
      <button class="nav-item" id="navGuide" onclick="switchView('guide')">
        <span class="nav-left">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"/><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"/></svg>
          快速开始
        </span>
      </button>
    </div>

    <div class="sidebar-footer">
      <div>Playwright · Trace · F12</div>
      <div style="margin-top:2px;color:#475569;">Vision-Verified Closed Loop</div>
    </div>
  </aside>

  <!-- Main Workspace -->
  <div class="main-wrap">
    <header class="topbar">
      <div class="topbar-left">
        <h1 class="topbar-title" id="viewTitle">工作台总览</h1>
        <span class="topbar-sub">实机录屏取证 · 缺陷工单闭环 · 0-Token 确定性回归</span>
      </div>
      <div class="topbar-right">
        <button class="primary" onclick="copyDshDesktopPrompt()">复制 Harness 领单指令</button>
        <button id="storageBtn" onclick="runStorageCleanup()" title="保留所有工单截图与 MP4，自动清理超大 trace.zip、重复 WebM 和冗余过程截图">存储瘦身</button>
        <a href="/api/bugs/export?fmt=xlsx" download="bugs_report.xlsx"><button>导出 Excel (含图)</button></a>
        <button onclick="refreshAll()">刷新数据</button>
      </div>
    </header>

    <div class="content">
      <!-- KPI Summary Strip -->
      <div class="kpi-grid" id="kpiStrip">
        <div class="kpi-card">
          <div class="kpi-label">待处理缺陷 (OPEN)</div>
          <div class="kpi-val danger" id="kpiOpen">0</div>
          <div class="kpi-sub">待修复或复测打回工单</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">已核销闭环 (FIXED)</div>
          <div class="kpi-val ok" id="kpiFixed">0</div>
          <div class="kpi-sub">独立盲测 + F12 零报错通过</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">录屏测试批次</div>
          <div class="kpi-val" id="kpiRuns">0</div>
          <div class="kpi-sub">支持 MP4 / MOV / Trace 溯源</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">0-Token 回放用例</div>
          <div class="kpi-val" id="kpiCases">0</div>
          <div class="kpi-sub">确定性回归脚本，零模型消耗</div>
        </div>
      </div>

      <!-- QUICK START GUIDE VIEW -->
      <div id="viewGuide" class="hidden-section">
        <div class="card">
          <div class="card-head">
            <div>
              <h2 class="card-title">方式一：单兵全自动闭环（让 Harness 直接调 rpt-unity 技能跑完整个循环）</h2>
              <div class="card-desc">适合单项目自测自修：给 Harness 发一句话，自动完成探索录屏、建单、修码、独立盲测验货，直到全部通过</div>
            </div>
            <span class="badge b-info">推荐 · 全自动</span>
          </div>
          <div class="flow-strip">
            <div class="flow-node hi"><strong>1. 发一句话</strong><span>调用 rpt 技能</span></div>
            <span class="flow-arrow">→</span>
            <div class="flow-node"><strong>2. Scout 斥候</strong><span>MP4 录屏 + F12 建单</span></div>
            <span class="flow-arrow">→</span>
            <div class="flow-node"><strong>3. Hunter 猎人</strong><span>看实拍图修码构建</span></div>
            <span class="flow-arrow">→</span>
            <div class="flow-node warn"><strong>4. Inquisitor 裁判官</strong><span>独立盲测 · 假修打回</span></div>
            <span class="flow-arrow">→</span>
            <div class="flow-node ok"><strong>5. FIXED 核销</strong><span>最多 3 轮防震荡</span></div>
          </div>
          <div class="prompt-box">
            <span id="promptMode1">用 rpt-unity 对当前 Unity 游戏构建包跑一轮实机探索与 2D 雷达录屏，发现卡模/穿墙/战斗判定/C# 报错直接建单、在当前仓库修复并独立盲测验收。</span>
            <button onclick="copyTextById('promptMode1')">复制指令</button>
          </div>
        </div>

        <div class="card">
          <div class="card-head">
            <div>
              <h2 class="card-title">方式二：分工流水线（测试入池，另一批 Harness 上看板领单修复）</h2>
              <div class="card-desc">适合测试与研发分离、或多编码 Agent 并发修 Bug：测试先扫完入池，研发 Agent 循环抢单并触发自动复测</div>
            </div>
            <span class="badge b-ok">并发领单</span>
          </div>
          <div class="flow-strip">
            <div class="flow-node hi"><strong>1. 测试侧跑 rpt</strong><span>录屏取证并写入工单池</span></div>
            <span class="flow-arrow">→</span>
            <div class="flow-node"><strong>2. 原子领单</strong><span>GET /api/bugs/next</span></div>
            <span class="flow-arrow">→</span>
            <div class="flow-node"><strong>3. 改码部署</strong><span>DSH / Claude / Codex</span></div>
            <span class="flow-arrow">→</span>
            <div class="flow-node warn"><strong>4. 回调复测</strong><span>POST /notify-fixed</span></div>
            <span class="flow-arrow">→</span>
            <div class="flow-node ok"><strong>5. 核销 / 打回</strong><span>未过自动退回队列</span></div>
          </div>
          <div class="btns" style="margin-top:10px;">
            <button class="primary" onclick="copyDshDesktopPrompt()">一键复制 Harness 领单指令</button>
            <button onclick="switchView('issues')">前往缺陷工单池</button>
          </div>
        </div>

        <div class="card">
          <div class="card-head">
            <div>
              <h2 class="card-title">方式三：QA 轮询值守（只测不改 · 斥候探查 + 裁判验收 · 一键导出验收包）</h2>
              <div class="card-desc">不改被测平台源码，专门开一个 QA 侧 Harness：一边按文档/探索录屏建单，一边轮询待验工单（VERIFYING）独立盲测验货或打回，随时一键导出带实图 Excel 与 MP4</div>
            </div>
            <span class="badge b-warn">斥候 + 裁判 · 只测不改</span>
          </div>
          <div class="flow-strip">
            <div class="flow-node hi"><strong>1. 启动 QA Harness</strong><span>复制下方值守指令</span></div>
            <span class="flow-arrow">→</span>
            <div class="flow-node"><strong>2. Scout 斥候探查</strong><span>1920×1080 录屏 + 建单入池</span></div>
            <span class="flow-arrow">→</span>
            <div class="flow-node"><strong>3. 轮询待验工单</strong><span>GET /api/bugs 盯 VERIFYING</span></div>
            <span class="flow-arrow">→</span>
            <div class="flow-node warn"><strong>4. Inquisitor 裁判</strong><span>目标页新图过门禁 / 打回</span></div>
            <span class="flow-arrow">→</span>
            <div class="flow-node ok"><strong>5. 一键导出交差</strong><span>Excel(嵌图) + MP4 + 0-Token</span></div>
          </div>
          <div class="prompt-box">
            <span id="promptMode3">使用 rpt-unity 技能进入「只测不改」QA 轮询值守模式（严禁修改 C# 业务源码）：1) 对当前 Unity 游戏构建包做 1920×1080 实机录屏与 2D 雷达探索，发现卡模/穿墙/战斗判定/报错带实拍截图写入 http://127.0.0.1:39900 工单池；2) 同时轮询 GET http://127.0.0.1:39900/api/bugs（每 2 分钟一次），一旦发现 VERIFYING 工单，立即作为独立裁判在独立沙盒槽位复测，凭新实拍截图调 solo_ctl.py verify 裁决（通过或打回 STILL_BROKEN）。结束条件（满足任一条即收尾停机并汇报）：① 全部清单测完且本次工单全部进入终态（FIXED/DISMISSED/达 3 轮上限）；② 探索已扫完且连续 15 分钟无新 VERIFYING 回调（防空转）；③ 达到 60 分钟总时长上限或我手动喊停。</span>
            <button onclick="copyTextById('promptMode3')">复制 QA 值守指令</button>
          </div>
          <div class="btns" style="margin-top:10px;">
            <button class="primary" onclick="switchView('runs')">前往录屏与批次导出</button>
            <a href="/api/bugs/export?fmt=xlsx" download="bugs_report.xlsx"><button>直接下载全部工单 Excel(含图)</button></a>
          </div>
        </div>

        <div class="ana-grid">
          <div class="card" style="margin-bottom:0;">
            <div class="card-head"><h2 class="card-title">多槽位沙箱池与 2D 战术雷达</h2></div>
            <div class="kv-line">内置 <b>NTFS 零拷贝并发沙箱池</b>（<code>/api/unity/slots</code>），多槽位独立运行客户端，避免单实例文件锁冲突；每次探索同步产出 1920×1080 MP4 与 2D 战术雷达回放。</div>
          </div>
          <div class="card" style="margin-bottom:0;">
            <div class="card-head"><h2 class="card-title">防爆盘与人工兜底机制</h2></div>
            <div class="kv-line">默认关闭超大 <code>trace.zip</code>、结束自动转 H.264 MP4 并删原始 WebM；顶部 <b>「存储瘦身」</b> 可随时一键清理冗余文件（自动保护所有工单截图与 MP4）。若发现 AI 假修，工单卡片支持一键 <b>「打回」</b>。</div>
          </div>
        </div>
      </div>

      <!-- ANALYTICS / KPI VIEW -->
      <div id="viewAnalytics" class="hidden-section">
        <div class="kpi-grid" id="anaKpiStrip"></div>
        <div class="ana-grid">
          <div class="card" style="margin-bottom:0;">
            <div class="card-head">
              <h2 class="card-title">缺陷严重级别分布</h2>
              <span class="mono" id="anaLevelTotal">0 条</span>
            </div>
            <div id="anaLevelBars"></div>
          </div>
          <div class="card" style="margin-bottom:0;">
            <div class="card-head">
              <h2 class="card-title">端侧覆盖分布（Unity 3D / 其他）</h2>
              <span class="mono" id="anaPlatTotal">0 批次</span>
            </div>
            <div id="anaPlatDonut"></div>
          </div>
        </div>
        <div class="card">
          <div class="card-head">
            <h2 class="card-title">近 7 天缺陷发现与闭环趋势</h2>
            <span class="meta"><span>蓝柱：新发现</span><span>绿柱：已核销</span></span>
          </div>
          <div id="anaTrendChart"></div>
        </div>
        <div class="card">
          <div class="card-head">
            <h2 class="card-title">近期测试批次质量明细</h2>
            <span class="mono" id="anaRunsSub">最近 10 批</span>
          </div>
          <div id="anaRunsTable"></div>
        </div>
      </div>

      <div class="workspace-grid" id="workspaceGrid">
        <!-- Left Column: Cases + Jobs -->
        <section id="colLeft">
          <!-- 0-TOKEN REPLAY CASES (COMPACT) -->
          <div class="card" id="cardCases">
            <div class="card-head">
              <h2 class="card-title">0-Token 回放用例</h2>
              <div class="btns">
                <select id="slowMs" style="padding:4px 8px;font-size:12px;">
                  <option value="1100">慢速 (1.1s)</option>
                  <option value="600" selected>标准 (0.6s)</option>
                  <option value="200">极速 (0.2s)</option>
                </select>
                <button onclick="refreshAll()" style="padding:4px 9px;font-size:12px;">刷新</button>
              </div>
            </div>
            <div id="casesList">加载中...</div>
          </div>

          <!-- BACKGROUND JOBS & CONSOLE LOG -->
          <div class="card" id="cardJobs">
            <div class="card-head">
              <h2 class="card-title">运行日志</h2>
              <span id="jobBadge" class="badge b-info">空闲</span>
            </div>
            <div id="jobsList" style="margin-bottom:6px;"></div>
            <details class="log-fold" open>
              <summary>展开 / 折叠实时日志输出</summary>
              <pre id="liveLog" class="log">等待任务启动...</pre>
            </details>
          </div>
        </section>

        <!-- Right Column: Issues Pool + Runs -->
        <section id="colRight">
          <!-- BUGS / ISSUES POOL (MINIMALIST) -->
          <div class="card" id="cardBugs">
            <div class="card-head">
              <h2 class="card-title">缺陷工单</h2>
              <div class="btns">
                <div class="export-menu">
                  <button onclick="toggleExportMenu(event)">导出工单 ▾</button>
                  <div class="export-pop" id="globalExportPop">
                    <a href="/api/bugs/export?fmt=xlsx" download="bugs_report.xlsx">Excel（内嵌实图）</a>
                    <a href="/api/bugs/export?fmt=csv" download="bugs_report.csv">CSV（含图链接）</a>
                    <a href="/api/bugs/export?fmt=json" download="bugs_report.json">JSON 原始数据</a>
                  </div>
                </div>
                <button onclick="document.getElementById('fixerPanel').open = !document.getElementById('fixerPanel').open">派单设置</button>
              </div>
            </div>

            <details class="adv-fold" id="fixerPanel" style="margin-bottom:10px;">
              <summary>AI 自动修复派单配置</summary>
              <div class="adv-fold-body">
                <div class="btns">
                  <select id="fixerAgent" onchange="syncFixerCfg()">
                    <option value="desktop" selected>桌面端 Agent 领单</option>
                    <option value="claude">Claude Code</option>
                    <option value="codex">Codex</option>
                    <option value="dsh">DSH</option>
                  </select>
                  <input id="fixerRepo" class="inp" onchange="syncFixerCfg()" value="" style="flex:1;" placeholder="关联代码仓库路径（可选）" />
                  <button onclick="copyDshDesktopPrompt()">复制领单指令</button>
                </div>
              </div>
            </details>

            <div class="filter-bar">
              <div class="pill-group" id="bugFilterPills">
                <button class="pill-btn active" onclick="setBugFilter('ALL', this)">全部</button>
                <button class="pill-btn" onclick="setBugFilter('OPEN', this)">待处理</button>
                <button class="pill-btn" onclick="setBugFilter('FIXED', this)">已核销</button>
                <button class="pill-btn" onclick="setBugFilter('STILL_BROKEN', this)">已打回</button>
              </div>
              <input id="bugSearch" class="inp" oninput="BUG_PAGE=1;renderBugs()" style="width:190px;padding:4px 9px;" placeholder="搜索工单..." />
            </div>

            <div id="bugsList">暂无缺陷工单</div>
          </div>

          <!-- TEST RUNS & RECORDINGS -->
          <div class="card" id="cardRuns">
            <div class="card-head">
              <h2 class="card-title">录屏与测试批次</h2>
              <button onclick="refreshAll()" style="padding:4px 9px;font-size:12px;">刷新</button>
            </div>
            <div id="runsList">加载中...</div>
          </div>
        </section>
      </div>
    </div>
  </div>
</div>

<!-- Video Player Modal -->
<div id="videoModal" class="video-modal" onclick="if(event.target===this)closeVideo()">
  <div class="video-modal-bar">
    <span id="videoTitle">录像播放</span>
    <div class="btns">
      <a id="videoDownloadBtn" href="#" download="qa-replay.mp4"><button>下载 MP4</button></a>
      <a id="videoDownloadWebmBtn" href="#" download="qa-replay.webm"><button>原版 WebM</button></a>
      <button onclick="enterFullScreen()">全屏</button>
      <button onclick="closeVideo()">关闭 (ESC)</button>
    </div>
  </div>
  <video id="modalVideo" controls autoplay playsinline></video>
</div>

<!-- Screenshot Lightbox Modal -->
<div id="imgModal" class="video-modal" onclick="if(event.target===this)closeImgModal()">
  <div class="video-modal-bar">
    <span id="imgModalTitle">实拍取证截图</span>
    <div class="btns">
      <a id="imgModalOpenRaw" href="#" target="_blank"><button>新窗口打开原图</button></a>
      <button onclick="closeImgModal()">关闭 (ESC)</button>
    </div>
  </div>
  <img id="imgModalEl" class="lightbox-img" src="" alt="evidence" />
</div>

<script>
let CURRENT_MODE = localStorage.getItem('qa_mode_web') || 'web';
let CURRENT_VIEW = 'overview';
let ALL_BUGS_CACHE = [];
let ALL_RUNS_CACHE = [];
let ALL_CASES_CACHE = [];
let BUG_FILTER = 'ALL';
let BUG_PAGE = 1;
let BUG_PAGE_SIZE = 4;
let RUN_PAGE = 1;
let RUN_PAGE_SIZE = 5;
let CASE_PAGE = 1;
let CASE_PAGE_SIZE = 5;

function escHtml(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function setBugPage(p) { BUG_PAGE = Math.max(1, p); renderBugs(); }
function setBugPageSize(sz) { BUG_PAGE_SIZE = Number(sz) || 4; BUG_PAGE = 1; renderBugs(); }
function setRunPage(p) { RUN_PAGE = Math.max(1, p); renderRuns(); }
function setCasePage(p) { CASE_PAGE = Math.max(1, p); renderCases(); }

function copyTextById(id) {
  const txt = (document.getElementById(id)?.textContent || '').trim();
  if (!txt) return;
  navigator.clipboard.writeText(txt).then(() => alert('已复制，直接粘贴给 Harness 即可开跑！')).catch(() => window.prompt('请手动复制：', txt));
}

function switchView(view) {
  CURRENT_VIEW = view;
  ['navAnalytics','navIssues','navRuns','navCases','navGuide'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.remove('active');
  });
  const map = { analytics: 'navAnalytics', issues: 'navIssues', runs: 'navRuns', cases: 'navCases', guide: 'navGuide' };
  const titles = { analytics: 'QA 效能总览 (KPI)', issues: '缺陷工单池', runs: '录屏与测试批次', cases: '0-Token 回放用例库', guide: '快速开始与使用流程' };
  const activeNav = document.getElementById(map[view]);
  if (activeNav) activeNav.classList.add('active');
  document.getElementById('viewTitle').textContent = titles[view] || 'QA 效能总览 (KPI)';

  const grid = document.getElementById('workspaceGrid');
  const anaView = document.getElementById('viewAnalytics');
  const guideView = document.getElementById('viewGuide');
  const kpiStrip = document.getElementById('kpiStrip');
  const colL = document.getElementById('colLeft');
  const colR = document.getElementById('colRight');
  const cardCases = document.getElementById('cardCases');
  const cardJobs = document.getElementById('cardJobs');
  const cardBugs = document.getElementById('cardBugs');
  const cardRuns = document.getElementById('cardRuns');

  [colL, colR, cardCases, cardJobs, cardBugs, cardRuns, grid, kpiStrip].forEach(el => el && el.classList.remove('hidden-section'));
  if (anaView) anaView.classList.add('hidden-section');
  if (guideView) guideView.classList.add('hidden-section');
  grid.classList.add('single-col');

  if (view === 'analytics') {
    grid.classList.add('hidden-section');
    kpiStrip.classList.add('hidden-section');
    if (anaView) anaView.classList.remove('hidden-section');
    renderAnalytics();
    return;
  } else if (view === 'guide') {
    grid.classList.add('hidden-section');
    kpiStrip.classList.add('hidden-section');
    if (guideView) guideView.classList.remove('hidden-section');
    return;
  } else if (view === 'issues') {
    colL.classList.add('hidden-section');
    cardRuns.classList.add('hidden-section');
  } else if (view === 'runs') {
    colL.classList.add('hidden-section');
    cardBugs.classList.add('hidden-section');
  } else if (view === 'cases') {
    colR.classList.add('hidden-section');
  }
}

function setBugFilter(f, btn) {
  BUG_FILTER = f;
  BUG_PAGE = 1;
  document.querySelectorAll('#bugFilterPills .pill-btn').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  renderBugs();
}

function openImgModal(src, title) {
  document.getElementById('imgModalTitle').textContent = title || '实拍取证截图';
  document.getElementById('imgModalEl').src = src;
  document.getElementById('imgModalOpenRaw').href = src;
  document.getElementById('imgModal').classList.add('open');
}
function closeImgModal() {
  document.getElementById('imgModal').classList.remove('open');
  document.getElementById('imgModalEl').removeAttribute('src');
}
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeImgModal(); });

const DEFAULT_UNITY_PRESETS = [];

function switchMode(mode) {
  if (mode !== 'web' && mode !== 'term') mode = 'web';
  CURRENT_MODE = mode;
  localStorage.setItem('qa_mode_web', mode);
  document.getElementById('panelWeb').style.display = mode === 'web' ? 'block' : 'none';
  if (document.getElementById('panelTerm')) document.getElementById('panelTerm').style.display = mode === 'term' ? 'block' : 'none';
  const tw = document.getElementById('tabWeb');
  const tt = document.getElementById('tabTerm');
  if (tw) tw.className = mode === 'web' ? 'active web-active' : '';
  if (tt) tt.className = mode === 'term' ? 'active web-active' : '';
  if (CURRENT_VIEW !== 'overview') switchView('overview');
}

async function runTermJob() {
  const case_name = document.getElementById('tCaseName').value.trim() || 'term-job';
  const shell = document.getElementById('tShell').value;
  const cmd = document.getElementById('tCmd').value.trim();
  const cwd = document.getElementById('tCwd').value.trim();
  const stall_seconds = Number(document.getElementById('tStall').value || 60);
  if (!cmd) { alert('请先输入终端命令'); return; }
  const res = await api('/api/term/run', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ case_name, shell, cmd, cwd, stall_seconds })
  });
  if (!res.ok) alert(res.message);
  pollJob();
}

async function runTermCase(file) {
  const res = await api('/api/term/replay', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ file })
  });
  if (!res.ok) alert(res.message);
  pollJob();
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
  const [w, h] = (document.getElementById('uRes').value || '960x540').split('x').map(Number);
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
      width: w || 960,
      height: h || 540,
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
  const dlw = document.getElementById('videoDownloadWebmBtn');
  document.getElementById('videoTitle').textContent = title;
  if (dl) {
    dl.href = '/api/runs/download-video?run=' + encodeURIComponent(fname || '') + '&fmt=mp4';
    dl.download = (fname || 'qa-replay') + '.mp4';
  }
  if (dlw) {
    dlw.href = '/api/runs/download-video?run=' + encodeURIComponent(fname || '') + '&fmt=webm';
    dlw.download = (fname || 'qa-replay') + '.webm';
  }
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
  const prompt = `请你作为本仓库（${repo}）的常驻 QA 闭环修复工程师，循环执行以下流程：
1. 调用 GET http://127.0.0.1:39900/api/bugs/next?repo=${encodeURIComponent(repo)} 领取下一条待修复工单（如果返回 has_bug=false，等待 15 秒后再查，直到有新工单）。
2. 领到工单后，先核实截图与复现路径，在当前仓库按规范定位并修复该缺陷，构建测试并部署到候选环境。
3. 修复部署完成后，仅调用 notify-fixed 回调把工单置为 VERIFYING，交接给独立的 QA 轮询值守（方式三）复测：
   Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:39900/api/bugs/notify-fixed' -ContentType 'application/json; charset=utf-8' -Body (@{id='<工单ID>'; summary='已完成修复并部署'} | ConvertTo-Json)
   （硬约定：严禁研发侧自己调用 /api/bugs/verify-result 或 verify 自批通过，也严禁传 auto_verify=true 触发内置 browser-use 抢验，验收权完全留给独立 QA 值守会话。）
4. 回调后立刻继续第 1 步领取下一条工单（若独立 QA 复测未通过，工单会回到 STILL_BROKEN 并附带打回原因重新入队，继续修即可；连续 15 分钟无新工单即收尾结束）。`;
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
  const res = await api('/api/bugs/dispatch', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ id, fixer, repo_dir })
  });
  alert(res.message);
  refreshAll();
  pollJob();
}

async function verifyBug(id) {
  const res = await api('/api/bugs/notify-fixed', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ id, summary: '人工触发自动复测' })
  });
  alert(res.message);
  refreshAll();
  pollJob();
}

async function deleteBug(id) {
  if (!confirm(`确定要永久删除工单 ${id} 吗？`)) return;
  const res = await api('/api/bugs/delete', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ id })
  });
  if (!res.ok) alert(res.message);
  refreshAll();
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

function toggleExportMenu(e) {
  e.stopPropagation();
  const pop = document.getElementById('globalExportPop');
  if (pop) pop.classList.toggle('open');
}
document.addEventListener('click', () => {
  document.querySelectorAll('.export-pop.open').forEach(p => p.classList.remove('open'));
});

function filterIssuesByRun(runId) {
  switchView('issues');
  const inp = document.getElementById('bugSearch');
  if (inp) inp.value = runId || '';
  BUG_FILTER = 'ALL';
  BUG_PAGE = 1;
  document.querySelectorAll('#bugFilterPills .pill-btn').forEach((b, i) => b.classList.toggle('active', i === 0));
  renderBugs();
}

function getRunForBug(b) {
  const runs = ALL_RUNS_CACHE || [];
  if (b.run_id) {
    const exact = runs.find(r => r.id === b.run_id);
    if (exact) return exact;
  }
  const s = String(b.screenshot || b.screenshot_url || '');
  return runs.find(r => r.id && s.includes(r.id)) || null;
}

function getBugsForRun(runId) {
  if (!runId) return [];
  return (ALL_BUGS_CACHE || []).filter(b =>
    b.run_id === runId ||
    String(b.screenshot || '').includes(runId) ||
    String(b.screenshot_url || '').includes(runId) ||
    String(b.log_path || '').includes(runId)
  );
}

function renderBugs() {
  const bEl = document.getElementById('bugsList');
  if (!bEl) return;
  const kw = (document.getElementById('bugSearch')?.value || '').trim().toLowerCase();
  const list = ALL_BUGS_CACHE.filter(b => {
    if (BUG_FILTER !== 'ALL' && b.status !== BUG_FILTER) return false;
    if (kw && !(`${b.id} ${b.title} ${b.url} ${b.run_id || ''}`).toLowerCase().includes(kw)) return false;
    return true;
  });
  const total = list.length;
  const totalPages = Math.max(1, Math.ceil(total / BUG_PAGE_SIZE));
  if (BUG_PAGE > totalPages) BUG_PAGE = totalPages;
  const start = (BUG_PAGE - 1) * BUG_PAGE_SIZE;
  const slice = list.slice(start, start + BUG_PAGE_SIZE);

  const cardsHtml = slice.length ? slice.map(b => {
    const bid = escHtml(b.id);
    const title = escHtml(b.title);
    const actual = escHtml((b.actual || '-').slice(0, 120));
    const status = escHtml(b.status);
    const shotUrl = b.screenshot_url ? escHtml(b.screenshot_url) : '';
    const vShotUrl = b.verify_screenshot_url ? escHtml(b.verify_screenshot_url) : '';
    const safeTitleJs = String(b.id + ' ' + b.title).replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/</g, '&lt;');
    const matchedRun = getRunForBug(b);
    let vidBtn = '';
    if (matchedRun && matchedRun.video) {
      const mrid = escHtml(matchedRun.id);
      const isTerm = matchedRun.target_type === 'terminal';
      const vUrl = isTerm ? `/term-runtime/${escHtml(matchedRun.video)}` : `/runs/${mrid}/${escHtml(matchedRun.video)}`;
      if ((matchedRun.video_ext || '').toLowerCase() === 'webp') {
        vidBtn = `<button style="padding:4px 10px;font-size:12px;" onclick="openImgModal('${vUrl}', '${safeTitleJs} · 终端录屏')">看本批录屏</button>`;
      } else {
        vidBtn = `<button style="padding:4px 10px;font-size:12px;" onclick="openVideo('${vUrl}', '${safeTitleJs}', '${mrid}', '${escHtml(matchedRun.video_ext || 'mp4')}')">播放本批录屏</button>`;
      }
    }
    return `
    <div class="row">
      <div class="row-top">
        <div class="title" style="flex:1;">${title}</div>
        <span class="badge ${b.status==='FIXED'?'b-ok':(b.status.startsWith('FIX')||b.status.startsWith('QUEUED')||b.status==='VERIFYING'?'b-info':'b-bug')}">${status}${b.round?(' · R'+b.round):''}</span>
      </div>
      <div class="issue-body">
        ${shotUrl ? `<img class="issue-thumb" src="${shotUrl}" loading="lazy" onclick="openImgModal('${shotUrl}', '${safeTitleJs} · 缺陷原图')" title="缺陷原图（点击放大）" />` : ''}
        ${vShotUrl ? `<img class="issue-thumb" style="border-color:#22c55e;box-shadow:0 0 0 1px #22c55e;" src="${vShotUrl}" loading="lazy" onclick="openImgModal('${vShotUrl}', '${safeTitleJs} · 验收实拍图')" title="验收后实拍图（点击放大）" />` : ''}
        <div class="issue-detail">
          <div class="kv-line">${actual}</div>
          <div class="meta">
            <span class="mono">${bid}</span>
            ${matchedRun ? `<span class="mono">${escHtml(matchedRun.id)}</span>` : ''}
            <span>${escHtml(b.created_at || '')}</span>
          </div>
          <div class="btns" style="margin-top:4px;">
            <button class="primary" style="padding:4px 10px;font-size:12px;" onclick="dispatchFix('${bid}')">派发修复</button>
            <button style="padding:4px 10px;font-size:12px;" onclick="verifyBug('${bid}')">复测</button>
            ${vidBtn}
            ${b.status==='FIXED' ? `<button class="danger" style="padding:4px 10px;font-size:12px;" onclick="rejectBug('${bid}')">打回</button>` : ''}
            <button class="danger" style="padding:4px 10px;font-size:12px;margin-left:auto;" onclick="deleteBug('${bid}')">删除</button>
          </div>
        </div>
      </div>
    </div>`;
  }).join('') : '<div class="meta" style="padding:12px 0;">暂无匹配工单</div>';

  const pagerHtml = total > 0 ? `
    <div class="pager">
      <span>共 ${total} 条 · 第 ${BUG_PAGE} / ${totalPages} 页</span>
      <div class="btns">
        <select onchange="setBugPageSize(this.value)" style="padding:3px 6px;font-size:12px;">
          <option value="4" ${BUG_PAGE_SIZE===4?'selected':''}>4 条/页</option>
          <option value="8" ${BUG_PAGE_SIZE===8?'selected':''}>8 条/页</option>
          <option value="15" ${BUG_PAGE_SIZE===15?'selected':''}>15 条/页</option>
        </select>
        <button onclick="setBugPage(${BUG_PAGE - 1})" ${BUG_PAGE <= 1 ? 'disabled' : ''}>上一页</button>
        <button onclick="setBugPage(${BUG_PAGE + 1})" ${BUG_PAGE >= totalPages ? 'disabled' : ''}>下一页</button>
      </div>
    </div>` : '';

  bEl.innerHTML = cardsHtml + pagerHtml;
}

function renderCases() {
  const cEl = document.getElementById('casesList');
  if (!cEl) return;
  const total = ALL_CASES_CACHE.length;
  const totalPages = Math.max(1, Math.ceil(total / CASE_PAGE_SIZE));
  if (CASE_PAGE > totalPages) CASE_PAGE = totalPages;
  const slice = ALL_CASES_CACHE.slice((CASE_PAGE - 1) * CASE_PAGE_SIZE, CASE_PAGE * CASE_PAGE_SIZE);
  const rows = slice.length ? slice.map(c => {
    const isTerm = c.target_type === 'terminal';
    return `
    <div class="case-row">
      <div style="min-width:0;">
        <div class="title" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escHtml(c.name)}</div>
        <div class="meta" style="margin-top:2px;"><span class="badge ${isTerm?'b-ok':(c.target_type==='unity'?'b-unity':'b-info')}">${isTerm?'Terminal':(c.target_type==='unity'?'Unity':'Web')}</span><span>${c.steps} 步</span><span class="mono">${escHtml(c.file)}</span></div>
      </div>
      <div class="btns" style="flex-shrink:0;">
        ${isTerm
          ? `<button class="primary" style="padding:4px 10px;font-size:12px;" onclick="runTermCase('${escHtml(c.file)}')">回放</button>`
          : `<button class="primary" style="padding:4px 10px;font-size:12px;" onclick="runCase('${escHtml(c.file)}', false)">回放</button><button style="padding:4px 9px;font-size:12px;" onclick="runCase('${escHtml(c.file)}', true)">静默</button>`}
      </div>
    </div>`;
  }).join('') : '<div class="meta">暂无用例</div>';
  const pager = total > CASE_PAGE_SIZE ? `
    <div class="pager">
      <span>共 ${total} 条 · 第 ${CASE_PAGE} / ${totalPages} 页</span>
      <div class="btns">
        <button onclick="setCasePage(${CASE_PAGE - 1})" ${CASE_PAGE <= 1 ? 'disabled' : ''}>上一页</button>
        <button onclick="setCasePage(${CASE_PAGE + 1})" ${CASE_PAGE >= totalPages ? 'disabled' : ''}>下一页</button>
      </div>
    </div>` : '';
  cEl.innerHTML = rows + pager;
}

function renderRuns() {
  const rEl = document.getElementById('runsList');
  if (!rEl) return;
  const total = ALL_RUNS_CACHE.length;
  const totalPages = Math.max(1, Math.ceil(total / RUN_PAGE_SIZE));
  if (RUN_PAGE > totalPages) RUN_PAGE = totalPages;
  const slice = ALL_RUNS_CACHE.slice((RUN_PAGE - 1) * RUN_PAGE_SIZE, RUN_PAGE * RUN_PAGE_SIZE);
  const rows = slice.length ? slice.map(r => {
    const rid = escHtml(r.id);
    const rcase = escHtml(r.case);
    const isTerm = r.target_type === 'terminal';
    const basePrefix = isTerm ? '/term-runtime/' : `/runs/${rid}/`;
    const vidUrl = r.video ? (isTerm ? `/term-runtime/${escHtml(r.video)}` : `/runs/${rid}/${escHtml(r.video)}`) : '';
    const isWebp = (r.video_ext || '').toLowerCase() === 'webp';
    const runBugs = getBugsForRun(r.id);
    const runBugsHtml = runBugs.length ? `<div id="bugs_${rid}" class="run-bugs-box" style="display:none;">
      ${runBugs.map(b => {
        const bshot = b.screenshot_url ? escHtml(b.screenshot_url) : '';
        const btitle = escHtml(b.title);
        const safeT = String(b.id + ' ' + b.title).replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/</g, '&lt;');
        return `<div class="run-bug-item">
          ${bshot ? `<img src="${bshot}" loading="lazy" onclick="openImgModal('${bshot}', '${safeT}')" title="点击放大查看工单实拍图" />` : ''}
          <div style="flex:1;min-width:0;">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
              <strong style="font-size:12.5px;color:var(--text);">${btitle}</strong>
              <span class="badge ${b.status==='FIXED'?'b-ok':'b-bug'}">${escHtml(b.status)}</span>
            </div>
            <div class="kv-line" style="margin-top:3px;">${escHtml((b.actual || '-').slice(0, 120))}</div>
            <div class="meta" style="margin-top:4px;"><span class="mono">${escHtml(b.id)}</span><span>${escHtml(b.created_at || '')}</span></div>
          </div>
        </div>`;
      }).join('')}
    </div>` : '';
    return `
    <div class="row">
      <div class="row-top">
        <div>
          <div class="title">${rcase}</div>
          <div class="mono" style="margin-top:2px;">${rid}</div>
        </div>
        <div class="btns">
          <span class="badge ${isTerm?'b-ok':(r.target_type==='unity'?'b-unity':'b-info')}">${isTerm?'Terminal':(r.target_type==='unity'?'Unity':'Web')}</span>
          ${runBugs.length ? `<span class="badge b-bug" style="cursor:pointer;" onclick="togglePreview('${rid}','bugs')">关联工单 ${runBugs.length}</span>` : ''}
          ${r.fails ? `<span class="badge b-bug">异常 ${r.fails}</span>` : `<span class="badge b-ok">已完成</span>`}
        </div>
      </div>
      <div class="meta">
        <span>截图取证：${r.shots.length} 张</span>
        <span>${isTerm ? ('执行命令：' + (r.steps_done || 0) + ' 条') : (r.has_trace ? '含 Playwright Trace' : '无 Trace')}</span>
      </div>
      <div class="btns">
        ${vidUrl ? (isWebp
          ? `<button class="primary" onclick="openImgModal('${vidUrl}', '${rcase} · 终端动图录屏')">播放终端录屏</button><a href="${vidUrl}" download="${rid}.webp"><button>下载 WebP</button></a>`
          : `<button class="primary" onclick="openVideo('${vidUrl}', '${rcase}', '${rid}', '${escHtml(r.video_ext || 'mp4')}')">播放录屏</button><a href="/api/runs/download-video?run=${encodeURIComponent(r.id)}&fmt=mp4" download="${rid}.mp4"><button>下载 MP4</button></a><a href="/api/runs/download-video?run=${encodeURIComponent(r.id)}&fmt=mov" download="${rid}.mov"><button>MOV</button></a>`) : ''}
        ${runBugs.length ? `<button class="trace" onclick="togglePreview('${rid}','bugs')">展开关联工单与截图 (${runBugs.length})</button><button onclick="filterIssuesByRun('${rid}')">在工单池查看</button>` : ''}
        ${r.term_log ? `<a href="/term-runtime/${escHtml(r.term_log)}" target="_blank"><button>完整日志</button></a>` : ''}
        <a href="/api/bugs/export?fmt=xlsx&run=${encodeURIComponent(r.id)}" download="bugs_${rid}.xlsx"><button>本次工单 Excel(含图)${runBugs.length ? ' (' + runBugs.length + ')' : ''}</button></a>
        <a href="/api/bugs/export?fmt=csv&run=${encodeURIComponent(r.id)}" download="bugs_${rid}.csv"><button>CSV</button></a>
        <a href="/api/bugs/export?fmt=json&run=${encodeURIComponent(r.id)}" download="bugs_${rid}.json"><button>JSON</button></a>
        ${r.has_unity_trace ? `<a href="/unity-trace?run=${encodeURIComponent(rid)}" target="_blank"><button class="primary">2D 战术雷达</button></a>` : ''}
        ${r.has_trace ? `<button class="trace" onclick="openTrace('${rid}')">Playwright 时间轴</button>` : ''}
        ${r.shots.length ? `<button onclick="togglePreview('${rid}','gal')">全部截图 (${r.shots.length})</button>` : ''}
        ${r.bug_id ? `<button class="danger" onclick="rejectBug('${escHtml(r.bug_id)}')">误判打回</button>` : ''}
      </div>
      ${runBugsHtml}
      ${r.shots.length ? `<div id="gal_${rid}" style="display:none;"><div class="gallery">${r.shots.map(s => `
        <a href="${basePrefix}${escHtml(s)}" target="_blank">
          <img src="${basePrefix}${escHtml(s)}" loading="lazy" />
          <span>${escHtml(s.split('/').pop())}</span>
        </a>`).join('')}</div></div>` : ''}
    </div>`;
  }).join('') : '<div class="meta">暂无历史记录</div>';
  const pager = total > RUN_PAGE_SIZE ? `
    <div class="pager">
      <span>共 ${total} 条 · 第 ${RUN_PAGE} / ${totalPages} 页</span>
      <div class="btns">
        <button onclick="setRunPage(${RUN_PAGE - 1})" ${RUN_PAGE <= 1 ? 'disabled' : ''}>上一页</button>
        <button onclick="setRunPage(${RUN_PAGE + 1})" ${RUN_PAGE >= totalPages ? 'disabled' : ''}>下一页</button>
      </div>
    </div>` : '';
  rEl.innerHTML = rows + pager;
}

function renderAnalytics() {
  const bugs = ALL_BUGS_CACHE || [];
  const runs = ALL_RUNS_CACHE || [];
  const totalBugs = bugs.length;
  const fixedBugs = bugs.filter(b => b.status === 'FIXED').length;
  const brokenBugs = bugs.filter(b => b.status === 'STILL_BROKEN').length;
  const openBugs = bugs.filter(b => b.status === 'OPEN' || b.status === 'STILL_BROKEN').length;
  const verifiedTotal = fixedBugs + brokenBugs;
  const closeRate = totalBugs ? Math.round((fixedBugs / totalBugs) * 100) : 0;
  const firstPass = verifiedTotal ? Math.round((bugs.filter(b => b.status === 'FIXED' && (b.round || 0) <= 1).length / verifiedTotal) * 100) : 0;
  const bounceCnt = bugs.filter(b => b.status === 'STILL_BROKEN' || (b.round || 0) >= 2).length;
  const bounceRate = verifiedTotal ? Math.round((bounceCnt / verifiedTotal) * 100) : 0;
  const totalShots = runs.reduce((s, r) => s + ((r.shots && r.shots.length) || 0), 0);

  const kpiEl = document.getElementById('anaKpiStrip');
  if (kpiEl) {
    kpiEl.innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">缺陷闭环率 (FIXED / TOTAL)</div>
        <div class="kpi-val ok">${closeRate}%</div>
        <div class="kpi-sub">已核销 ${fixedBugs} / 总计 ${totalBugs} 条</div>
        <div class="kpi-bar ok"><i style="width:${closeRate}%"></i></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">首次盲测通过率</div>
        <div class="kpi-val">${verifiedTotal ? firstPass + '%' : '—'}</div>
        <div class="kpi-sub">${verifiedTotal ? ('一轮即过，无假修回炉') : '待进入自动复测阶段'}</div>
        <div class="kpi-bar"><i style="width:${firstPass}%"></i></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">误判 / 修复打回率</div>
        <div class="kpi-val ${bounceRate > 20 ? 'danger' : ''}">${verifiedTotal ? bounceRate + '%' : '0%'}</div>
        <div class="kpi-sub">触发打回重做 ${bounceCnt} 条（上限 3 轮）</div>
        <div class="kpi-bar danger"><i style="width:${bounceRate}%"></i></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">视觉取证沉淀</div>
        <div class="kpi-val">${totalShots}</div>
        <div class="kpi-sub">${runs.length} 个录屏批次 · 待处理 ${openBugs} 条</div>
        <div class="kpi-bar"><i style="width:100%"></i></div>
      </div>`;
  }

  // 1. Severity / Level bars
  const lvMap = {};
  bugs.forEach(b => {
    const k = (b.level || '未分级').trim();
    lvMap[k] = (lvMap[k] || 0) + 1;
  });
  const lvEntries = Object.entries(lvMap).sort((a, b) => b[1] - a[1]);
  const colors = ['#dc2626', '#d97706', '#2563eb', '#0d9488', '#64748b'];
  const lvTotalEl = document.getElementById('anaLevelTotal');
  if (lvTotalEl) lvTotalEl.textContent = `${totalBugs} 条工单`;
  const lvEl = document.getElementById('anaLevelBars');
  if (lvEl) {
    lvEl.innerHTML = lvEntries.length ? lvEntries.map(([k, v], i) => {
      const pct = totalBugs ? Math.round((v / totalBugs) * 100) : 0;
      return `<div class="bar-row">
        <span class="bar-label" title="${escHtml(k)}">${escHtml(k)}</span>
        <div class="bar-track"><div class="bar-fill" style="width:${pct}%;background:${colors[i % colors.length]};"></div></div>
        <span class="bar-num">${v} (${pct}%)</span>
      </div>`;
    }).join('') : '<div class="meta">暂无分级数据</div>';
  }

  // 2. Platform coverage SVG donut
  const plat = { web: 0, terminal: 0 };
  runs.forEach(r => { const t = r.target_type === 'terminal' ? 'terminal' : 'web'; plat[t] = (plat[t] || 0) + 1; });
  const rTotal = runs.length || 1;
  const segs = [
    { name: 'Web 浏览器', count: plat.web, color: '#2563eb' },
    { name: '终端托管 (Terminal)', count: plat.terminal, color: '#16a34a' },
  ];
  const C = 2 * Math.PI * 44;
  let offset = 0;
  const circles = segs.map(s => {
    const len = (s.count / rTotal) * C;
    const html = s.count > 0 ? `<circle cx="60" cy="60" r="44" fill="none" stroke="${s.color}" stroke-width="14" stroke-dasharray="${len.toFixed(1)} ${(C - len).toFixed(1)}" stroke-dashoffset="${(-offset).toFixed(1)}" transform="rotate(-90 60 60)"/>` : '';
    offset += len;
    return html;
  }).join('');
  const ptEl = document.getElementById('anaPlatTotal');
  if (ptEl) ptEl.textContent = `${runs.length} 批次`;
  const donutEl = document.getElementById('anaPlatDonut');
  if (donutEl) {
    donutEl.innerHTML = `<div class="donut-wrap">
      <svg width="120" height="120" viewBox="0 0 120 120">
        <circle cx="60" cy="60" r="44" fill="none" stroke="#f1f5f9" stroke-width="14"/>
        ${circles}
        <text x="60" y="57" text-anchor="middle" font-size="18" font-weight="700" fill="#0f172a">${runs.length}</text>
        <text x="60" y="73" text-anchor="middle" font-size="10.5" fill="#64748b">总批次</text>
      </svg>
      <div class="legend-list">
        ${segs.map(s => {
          const pct = runs.length ? Math.round((s.count / runs.length) * 100) : 0;
          return `<div class="legend-item">
            <span class="legend-left"><i class="dot" style="background:${s.color};"></i>${s.name}</span>
            <strong>${s.count} 批 (${pct}%)</strong>
          </div>`;
        }).join('')}
      </div>
    </div>`;
  }

  // 3. Last 7 days trend SVG bar chart
  const days = [];
  const now = new Date();
  for (let i = 6; i >= 0; i--) {
    const d = new Date(now.getTime() - i * 86400000);
    const key = d.toISOString().slice(0, 10);
    days.push({ key, label: key.slice(5), found: 0, fixed: 0 });
  }
  bugs.forEach(b => {
    const dayKey = String(b.created_at || '').slice(0, 10);
    const slot = days.find(d => d.key === dayKey);
    if (slot) {
      slot.found += 1;
      if (b.status === 'FIXED') slot.fixed += 1;
    }
  });
  const maxV = Math.max(1, ...days.map(d => Math.max(d.found, d.fixed)));
  const trendEl = document.getElementById('anaTrendChart');
  if (trendEl) {
    trendEl.innerHTML = `<div style="display:grid;grid-template-columns:repeat(7,1fr);gap:10px;align-items:end;height:176px;padding:18px 8px 6px;border-bottom:1px solid #e2e8f0;">
      ${days.map(d => {
        const h1 = d.found ? Math.max(8, Math.round((d.found / maxV) * 116)) : 0;
        const h2 = d.fixed ? Math.max(8, Math.round((d.fixed / maxV) * 116)) : 0;
        return `<div style="display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%;">
          <div style="display:flex;align-items:flex-end;gap:5px;height:126px;">
            <div style="display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%;">
              ${d.found ? `<span style="font-size:11px;font-weight:600;color:#1e293b;margin-bottom:3px;">${d.found}</span>` : ''}
              <div style="width:18px;height:${h1}px;background:#2563eb;border-radius:4px 4px 0 0;"></div>
            </div>
            <div style="display:flex;flex-direction:column;align-items:center;justify-content:flex-end;height:100%;">
              ${d.fixed ? `<span style="font-size:11px;font-weight:600;color:#15803d;margin-bottom:3px;">${d.fixed}</span>` : ''}
              <div style="width:18px;height:${h2}px;background:#16a34a;border-radius:4px 4px 0 0;"></div>
            </div>
          </div>
          <span style="font-size:11.5px;color:#64748b;margin-top:8px;">${d.label}</span>
        </div>`;
      }).join('')}
    </div>`;
  }

  // 4. Recent runs quality table
  const tblEl = document.getElementById('anaRunsTable');
  if (tblEl) {
    tblEl.innerHTML = runs.length ? `<table class="ent-table">
      <thead><tr><th>测试批次</th><th>端侧</th><th>步骤/命令</th><th>截图取证</th><th>关联工单</th><th>状态</th></tr></thead>
      <tbody>${runs.slice(0, 10).map(r => `<tr>
        <td><div style="font-weight:600;">${escHtml(r.case)}</div><div class="mono">${escHtml(r.id)}</div></td>
        <td><span class="badge ${r.target_type==='terminal'?'b-ok':(r.target_type==='unity'?'b-unity':'b-info')}">${r.target_type==='terminal'?'Terminal':(r.target_type==='unity'?'Unity':'Web')}</span></td>
        <td>${r.steps_done || 0}</td>
        <td>${(r.shots && r.shots.length) || 0} 张</td>
        <td>${r.run_bugs_count || 0} 条</td>
        <td>${r.fails ? '<span class="badge b-bug">存在异常</span>' : '<span class="badge b-ok">正常</span>'}</td>
      </tr>`).join('')}</tbody>
    </table>` : '<div class="meta">暂无测试批次</div>';
  }
}

async function refreshStorageBadge() {
  try {
    const s = await api('/api/storage');
    const btn = document.getElementById('storageBtn');
    if (btn) {
      btn.textContent = s.reclaimable_mb > 10 ? `存储 ${s.total_mb}MB (可清 ${s.reclaimable_mb}MB)` : `存储 ${s.total_mb}MB`;
      btn.style.borderColor = s.total_mb > 500 ? '#f87171' : '';
      btn.style.color = s.total_mb > 500 ? '#dc2626' : '';
    }
  } catch {}
}

async function runStorageCleanup() {
  if (!confirm('将保留所有缺陷工单截图与 MP4 录屏，自动清理超大 trace.zip、重复 WebM 与冗余过程截图。是否立即清理？')) return;
  const res = await api('/api/storage/cleanup', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' });
  alert(`已释放 ${res.freed_mb} MB（删除 ${res.removed_files} 个冗余文件），当前占用 ${res.after.total_mb} MB。`);
  refreshAll();
}

async function refreshAll() {
  const [cases, runs, bugs] = await Promise.all([api('/api/cases'), api('/api/runs'), api('/api/bugs')]);
  ALL_BUGS_CACHE = bugs || [];
  ALL_RUNS_CACHE = runs || [];
  ALL_CASES_CACHE = cases || [];
  const openCnt = ALL_BUGS_CACHE.filter(b => b.status === 'OPEN' || b.status === 'STILL_BROKEN').length;
  const fixedCnt = ALL_BUGS_CACHE.filter(b => b.status === 'FIXED').length;
  if (document.getElementById('kpiOpen')) document.getElementById('kpiOpen').textContent = openCnt;
  if (document.getElementById('kpiFixed')) document.getElementById('kpiFixed').textContent = fixedCnt;
  if (document.getElementById('kpiRuns')) document.getElementById('kpiRuns').textContent = runs.length;
  if (document.getElementById('kpiCases')) document.getElementById('kpiCases').textContent = cases.length;
  if (document.getElementById('navCntBugs')) document.getElementById('navCntBugs').textContent = ALL_BUGS_CACHE.length;
  if (document.getElementById('navCntRuns')) document.getElementById('navCntRuns').textContent = runs.length;
  if (document.getElementById('navCntCases')) document.getElementById('navCntCases').textContent = cases.length;
  renderBugs();
  renderCases();
  renderRuns();
  if (CURRENT_VIEW === 'analytics') renderAnalytics();
  refreshStorageBadge();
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

restoreFixerCfg();
switchView('analytics');
refreshAll();
setInterval(pollJob, 1500);
</script>
</body>
</html>
"""


def _ensure_video_format(run_id: str, fmt: str = "mp4") -> Path | None:
    fmt = (fmt or "mp4").lower().strip(".")
    if fmt not in ("mp4", "webm", "mov", "gif"):
        fmt = "mp4"
    vid_dir = (RUNS_DIR / run_id / "video").resolve()
    if not str(vid_dir).startswith(str(RUNS_DIR.resolve())) or not vid_dir.exists():
        return None
    existing = sorted(vid_dir.glob(f"*.{fmt}"))
    if existing:
        return existing[0]
    sources = sorted(list(vid_dir.glob("*.mp4")) + list(vid_dir.glob("*.webm")))
    if not sources:
        return None
    src = sources[0]
    if src.suffix.lower().lstrip(".") == fmt:
        return src
    import imageio_ffmpeg
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    out_path = vid_dir / f"{src.stem}.{fmt}"
    tmp_path = vid_dir / f"{src.stem}.tmp.{fmt}"
    if fmt in ("mp4", "mov"):
        cmd = [
            ffmpeg_exe, "-y", "-i", str(src),
            "-c:v", "libx264", "-preset", "fast", "-crf", "23",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-an", str(tmp_path),
        ]
    elif fmt == "gif":
        cmd = [
            ffmpeg_exe, "-y", "-i", str(src),
            "-vf", "fps=6,scale=960:-1:flags=lanczos",
            str(tmp_path),
        ]
    else:
        cmd = [ffmpeg_exe, "-y", "-i", str(src), str(tmp_path)]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0 or not tmp_path.exists():
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        return None
    tmp_path.replace(out_path)
    return out_path


def _screenshot_to_rel_url(shot: str) -> str:
    if not shot:
        return ""
    s = str(shot).strip()
    if s.startswith("http://") or s.startswith("https://") or s.startswith("/runs/"):
        return s
    try:
        p = Path(s).resolve()
        runs_root = RUNS_DIR.resolve()
        if str(p).lower().startswith(str(runs_root).lower()):
            rel = p.relative_to(runs_root).as_posix()
            return f"/runs/{rel}"
        term_root = TERM_RUNTIME_DIR.resolve()
        if str(p).lower().startswith(str(term_root).lower()):
            rel = p.relative_to(term_root).as_posix()
            return f"/term-runtime/{rel}"
    except Exception:
        pass
    parts = Path(s.replace("\\", "/")).parts
    if "runs" in parts:
        idx = parts.index("runs")
        if idx + 1 < len(parts):
            return "/runs/" + "/".join(parts[idx + 1:])
    return ""


def _screenshot_to_http_url(shot: str, host: str = "127.0.0.1:39900") -> str:
    rel = _screenshot_to_rel_url(shot)
    if not rel:
        return ""
    if rel.startswith("http://") or rel.startswith("https://"):
        return rel
    return f"http://{host}{rel}"


def _build_bugs_xlsx(items: list, host: str) -> bytes:
    import io
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.styles import Alignment, Font, PatternFill
    from PIL import Image as PILImage

    wb = Workbook()
    ws = wb.active
    ws.title = "缺陷工单"
    headers = ["编号", "测试批次", "状态", "级别", "标题", "入口/场景", "预期效果", "实际现象", "改进建议", "截图链接", "实拍截图", "创建时间"]
    ws.append(headers)
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 24

    widths = [20, 34, 10, 14, 34, 42, 32, 36, 32, 42, 44, 18]
    for i, w in enumerate(widths, 1):
        col_letter = ws.cell(row=1, column=i).column_letter
        ws.column_dimensions[col_letter].width = w

    tmp_imgs = []
    for row_idx, b in enumerate(items, start=2):
        shot_raw = b.get("screenshot", "")
        shot_url = _screenshot_to_http_url(shot_raw, host)
        ws.append([
            b.get("id", ""),
            b.get("run_id", ""),
            b.get("status", ""),
            b.get("level", ""),
            b.get("title", ""),
            b.get("url", ""),
            b.get("expected", ""),
            b.get("actual", ""),
            b.get("fix_idea", ""),
            shot_url,
            "",
            b.get("created_at", ""),
        ])
        for c in range(1, len(headers) + 1):
            ws.cell(row=row_idx, column=c).alignment = Alignment(wrap_text=True, vertical="top")
        if shot_url:
            link_cell = ws.cell(row=row_idx, column=10)
            link_cell.hyperlink = shot_url
            link_cell.font = Font(color="2563EB", underline="single")
        shot_path = Path(shot_raw) if shot_raw else None
        if shot_path and shot_path.is_file():
            try:
                im = PILImage.open(shot_path)
                im.thumbnail((300, 190))
                bio = io.BytesIO()
                im.save(bio, format="PNG")
                bio.seek(0)
                tmp_imgs.append(bio)
                xl_img = XLImage(bio)
                ws.add_image(xl_img, f"K{row_idx}")
                ws.row_dimensions[row_idx].height = max(145, int(im.height * 0.78) + 8)
            except Exception:
                ws.row_dimensions[row_idx].height = 48
        else:
            ws.row_dimensions[row_idx].height = 48

    out_buf = io.BytesIO()
    wb.save(out_buf)
    return out_buf.getvalue()


def _protected_screenshots() -> set[str]:
    protected = set()
    for b in load_all_bugs_merged():
        s = str(b.get("screenshot", "")).strip()
        if s:
            try:
                protected.add(str(Path(s).resolve()).lower())
            except Exception:
                pass
    return protected


def get_storage_stats() -> dict:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    protected = _protected_screenshots()
    total_b = trace_b = webm_dup_b = step_png_b = video_b = 0
    runs = sorted([d for d in RUNS_DIR.iterdir() if d.is_dir()], key=lambda x: x.stat().st_mtime, reverse=True)
    for d in runs:
        has_mp4 = bool(list((d / "video").glob("*.mp4"))) if (d / "video").exists() else False
        for f in d.rglob("*"):
            if not f.is_file():
                continue
            sz = f.stat().st_size
            total_b += sz
            name_l = f.name.lower()
            if name_l == "trace.zip":
                trace_b += sz
            elif f.suffix.lower() in (".mp4", ".webm", ".mov"):
                video_b += sz
                if f.suffix.lower() == ".webm" and has_mp4:
                    webm_dup_b += sz
            elif f.suffix.lower() in (".png", ".jpg", ".jpeg") and (name_l.startswith("step_") or name_l.startswith("live_") or re.match(r"^\d{3}_", name_l)) and str(f.resolve()).lower() not in protected:
                step_png_b += sz
    reclaim_b = trace_b + webm_dup_b + step_png_b
    return {
        "total_mb": round(total_b / 1048576, 1),
        "trace_mb": round(trace_b / 1048576, 1),
        "video_mb": round(video_b / 1048576, 1),
        "reclaimable_mb": round(reclaim_b / 1048576, 1),
        "runs_count": len(runs),
    }


def cleanup_storage(keep_runs: int = 8) -> dict:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    protected = _protected_screenshots()
    freed = 0
    removed_files = 0
    runs = sorted([d for d in RUNS_DIR.iterdir() if d.is_dir()], key=lambda x: x.stat().st_mtime, reverse=True)
    for idx, d in enumerate(runs):
        vid_dir = d / "video"
        has_mp4 = bool(list(vid_dir.glob("*.mp4"))) if vid_dir.exists() else False
        # 1. Remove bloated trace.zip (100-500 MB each)
        tr = d / "trace.zip"
        if tr.is_file():
            freed += tr.stat().st_size
            tr.unlink(missing_ok=True)
            removed_files += 1
        # 2. Remove redundant .webm if .mp4 already exists
        if has_mp4 and vid_dir.exists():
            for wm in vid_dir.glob("*.webm"):
                freed += wm.stat().st_size
                wm.unlink(missing_ok=True)
                removed_files += 1
        # 3. Remove routine step_*.png, latest.png, and Unity rolling shots not referenced by any bug ticket
        for img_f in list(d.glob("*.png")) + list((d / "shots").glob("*") if (d / "shots").exists() else []):
            if not img_f.is_file():
                continue
            nl = img_f.name.lower()
            if (nl.startswith("step_") or nl == "latest.png" or nl.startswith("live_") or re.match(r"^\d{3}_", nl)) and str(img_f.resolve()).lower() not in protected:
                freed += img_f.stat().st_size
                img_f.unlink(missing_ok=True)
                removed_files += 1
        # 4. For old runs beyond keep_runs, remove videos too (keep protected bug screenshots)
        if idx >= keep_runs and vid_dir.exists():
            for vf in vid_dir.glob("*"):
                if vf.is_file():
                    freed += vf.stat().st_size
                    vf.unlink(missing_ok=True)
                    removed_files += 1
    stats = get_storage_stats()
    return {
        "ok": True,
        "freed_mb": round(freed / 1048576, 1),
        "removed_files": removed_files,
        "after": stats,
    }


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
        elif p in ("/favicon.svg", "/favicon.ico"):
            raw = FAVICON_SVG.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Cache-Control", "public, max-age=86400")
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
        elif p == "/api/storage":
            self._json(get_storage_stats())
        elif p == "/api/runs/download-video":
            qs = urllib.parse.parse_qs(parsed.query)
            run_id = (qs.get("run") or [""])[0].strip()
            fmt = (qs.get("fmt") or ["mp4"])[0].strip().lower()
            target = _ensure_video_format(run_id, fmt)
            if not target or not target.exists():
                self.send_error(404, "Video not found or conversion failed")
                return
            ctype_map = {"mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm", "gif": "image/gif"}
            data_size = target.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", ctype_map.get(fmt, "application/octet-stream"))
            self.send_header("Content-Disposition", f'attachment; filename="{run_id}.{fmt}"')
            self.send_header("Content-Length", str(data_size))
            self.end_headers()
            with target.open("rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        elif p == "/api/bugs":
            host = self.headers.get("Host") or "127.0.0.1:39900"
            enriched = []
            for b in load_all_bugs_merged():
                item = dict(b)
                item["screenshot_url"] = _screenshot_to_http_url(b.get("screenshot", ""), host)
                item["verify_screenshot_url"] = _screenshot_to_http_url(b.get("verify_screenshot", ""), host)
                enriched.append(item)
            self._json(enriched)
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
                    "notify_fixed_url": "http://127.0.0.1:39900/api/bugs/notify-fixed",
                    "dismiss_url": "http://127.0.0.1:39900/api/bugs/dismiss",
                    "notify_body_example": {"id": picked["id"], "summary": "已完成修复并部署"},
                })
        elif p == "/api/bugs/export":
            qs = urllib.parse.parse_qs(parsed.query)
            fmt = (qs.get("fmt") or ["csv"])[0].lower()
            run_filter = (qs.get("run") or [""])[0].strip()
            host = self.headers.get("Host") or "127.0.0.1:39900"
            items = load_bugs()
            if run_filter:
                items = [
                    b for b in items
                    if b.get("run_id") == run_filter or (run_filter in str(b.get("screenshot", "")))
                ]
            fname_base = f"bugs_{run_filter}" if run_filter else "bugs_report"
            if fmt == "xlsx":
                raw = _build_bugs_xlsx(items, host)
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                self.send_header("Content-Disposition", f'attachment; filename="{fname_base}.xlsx"')
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif fmt == "json":
                export_items = []
                for b in items:
                    row = dict(b)
                    row["screenshot"] = _screenshot_to_http_url(b.get("screenshot", ""), host) or b.get("screenshot", "")
                    export_items.append(row)
                raw = json.dumps(export_items, ensure_ascii=False, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{fname_base}.json"')
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                import csv, io
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["编号", "测试批次", "类型", "状态", "级别", "标题", "入口/场景", "判定依据", "预期效果", "实际现象", "改进建议", "证据截图链接", "轮次", "创建时间"])
                for b in items:
                    shot_url = _screenshot_to_http_url(b.get("screenshot", ""), host)
                    w.writerow([
                        b.get("id", ""), b.get("run_id", run_filter), b.get("target_type", "web"), b.get("status", ""), b.get("level", ""),
                        b.get("title", ""), b.get("url", ""), b.get("source", ""), b.get("expected", ""),
                        b.get("actual", ""), b.get("fix_idea", ""), shot_url, b.get("round", 0), b.get("created_at", "")
                    ])
                raw = ("\ufeff" + buf.getvalue()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{fname_base}.csv"')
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
        elif p.startswith("/term-runtime/"):
            rel = urllib.parse.unquote(p[len("/term-runtime/"):])
            target = (TERM_RUNTIME_DIR / rel).resolve()
            if not str(target).startswith(str(TERM_RUNTIME_DIR.resolve())) or not target.is_file():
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
        elif self.path == "/api/term/run":
            ok, msg = start_term_run(
                body.get("case_name", "deploy-check"),
                body.get("shell", "powershell"),
                body.get("cmd", ""),
                body.get("cwd", ""),
                int(body.get("stall_seconds", 60)),
            )
            self._json({"ok": ok, "message": msg})
        elif self.path == "/api/term/replay":
            ok, msg = start_term_replay(body.get("file", ""))
            self._json({"ok": ok, "message": msg})
        elif self.path == "/api/storage/cleanup":
            self._json(cleanup_storage(int(body.get("keep_runs", 8))))
        elif self.path == "/api/bugs/delete":
            ok, msg = delete_bug_by_id(body.get("id", ""))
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
                spawn_agent=bool(body.get("auto_verify", False)),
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
            ok, msg = handle_verify_result(
                bid,
                bool(body.get("fixed")),
                body.get("evidence", ""),
                body.get("remaining_issue", ""),
                verify_screenshot=str(body.get("verify_screenshot") or body.get("screenshot") or ""),
                verify_url=str(body.get("verify_url") or body.get("url") or ""),
            )
            self._json({"ok": ok, "message": msg}, code=200 if ok else 400)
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
    ap.add_argument("--port", type=int, default=39900)
    args = ap.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"QA_DASHBOARD_READY http://127.0.0.1:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
