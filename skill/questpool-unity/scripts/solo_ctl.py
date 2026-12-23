#!/usr/bin/env python3
"""
QuestPool (Unity) CLI helper for AI Agents (solo_ctl.py).
Avoids Windows PowerShell JSON quoting pitfalls when controlling unity_solo.py and the QuestPool Dashboard.

Usage:
  py -3 solo_ctl.py ensure-dashboard [--exe PATH]
  py -3 solo_ctl.py wait-solo --port 39892 [--timeout 90]
  py -3 solo_ctl.py state --port 39892 [--pause]
  py -3 solo_ctl.py think --port 39892 --title "..." --thought "..."
  py -3 solo_ctl.py act --port 39892 --cmd moveto --x 5 --z -12 --thought "..."
  py -3 solo_ctl.py bug --port 39892 --title "..." --expected "..." --actual "..." --fix-idea "..." --evidence-shot "..."
  py -3 solo_ctl.py verify --port 39893 --bug-id BUG-xxx --fixed true --evidence-shot "..." --evidence "..."
  py -3 solo_ctl.py finish --port 39892
  py -3 solo_ctl.py claim --repo PATH [--worker questpool-hunter]
  py -3 solo_ctl.py dismiss --bug-id BUG-xxx --status DUPLICATE --reason "..."
  py -3 solo_ctl.py reject --bug-id BUG-xxx --reason "..."
  py -3 solo_ctl.py sync-slots [--exe PATH]
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

# Auto-resolve QuestPool engine directory (env override or repo root two levels up from skill/questpool-unity/scripts)
_AUTO_ENGINE = Path(__file__).resolve().parents[3]
ENGINE_DIR = Path(os.environ.get("QUESTPOOL_ENGINE_DIR", str(_AUTO_ENGINE)))
DASHBOARD_PY = ENGINE_DIR / "scripts" / "dashboard.py"
DASHBOARD_BASE = os.environ.get("QUESTPOOL_DASHBOARD_URL", "http://127.0.0.1:39900").rstrip("/")
DEFAULT_EXE = os.environ.get("QUESTPOOL_UNITY_EXE", "")
DEFAULT_REPO = os.environ.get("QUESTPOOL_REPO_DIR", "")


def _req(url: str, payload: dict | None = None, timeout: float = 25.0) -> dict:
    data = None
    headers = {}
    method = "GET"
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except Exception:
            return {"ok": True, "raw": raw}


def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2), flush=True)


def cmd_ensure_dashboard(args):
    alive = False
    try:
        r = _req(f"{DASHBOARD_BASE}/api/unity/slots", timeout=2.5)
        alive = bool(r.get("ok", True))
    except Exception:
        alive = False
    if not alive:
        if not DASHBOARD_PY.exists():
            _print({"ok": False, "error": f"dashboard.py not found at {DASHBOARD_PY}. Set QUESTPOOL_ENGINE_DIR."})
            sys.exit(1)
        flags = 0
        if os.name == "nt":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        subprocess.Popen(
            [sys.executable, str(DASHBOARD_PY), "--port", "39900"],
            cwd=str(ENGINE_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        t0 = time.time()
        while time.time() - t0 < 15.0:
            time.sleep(0.5)
            try:
                _req(f"{DASHBOARD_BASE}/api/unity/slots", timeout=2.0)
                alive = True
                break
            except Exception:
                pass
    sync_resp = None
    if alive and args.exe:
        try:
            sync_resp = _req(f"{DASHBOARD_BASE}/api/unity/slots", {"action": "sync", "exe": args.exe}, timeout=30.0)
        except Exception as ex:
            sync_resp = {"ok": False, "error": str(ex)}
    _print({"ok": alive, "dashboard": DASHBOARD_BASE, "engine_dir": str(ENGINE_DIR), "slots": sync_resp})


def cmd_wait_solo(args):
    url = f"http://127.0.0.1:{args.port}/health"
    t0 = time.time()
    last_err = ""
    while time.time() - t0 < args.timeout:
        try:
            r = _req(url, timeout=3.0)
            if r.get("ok"):
                _print(r)
                return
        except Exception as ex:
            last_err = str(ex)
        time.sleep(1.0)
    _print({"ok": False, "error": f"Timeout waiting for unity_solo on port {args.port}: {last_err}"})
    sys.exit(1)


def cmd_state(args):
    qs = "?pause=1" if args.pause else ""
    _print(_req(f"http://127.0.0.1:{args.port}/state{qs}", timeout=20.0))


def cmd_think(args):
    _print(_req(f"http://127.0.0.1:{args.port}/think", {
        "badge": args.badge,
        "badge_color": args.color,
        "title": args.title,
        "thought": args.thought,
    }))


def cmd_act(args):
    if args.json:
        payload = json.loads(args.json)
    else:
        payload = {"cmd": args.cmd}
        if args.thought:
            payload["thought"] = args.thought
        if args.x is not None:
            payload["x"] = args.x
        if args.z is not None:
            payload["z"] = args.z
        if args.target:
            payload["target"] = args.target
        if args.scene:
            payload["scene"] = args.scene
        if args.stage:
            payload["stage"] = args.stage
        if args.step:
            payload["step"] = args.step
        if args.cli_url:
            payload["url"] = args.cli_url
        if args.pitch is not None:
            payload["pitch"] = args.pitch
        if args.yaw is not None:
            payload["yaw"] = args.yaw
        if args.spy is not None:
            payload["spy"] = args.spy
        if args.seconds is not None:
            payload["seconds"] = args.seconds
    _print(_req(f"http://127.0.0.1:{args.port}/act", payload, timeout=35.0))


def cmd_bug(args):
    _print(_req(f"http://127.0.0.1:{args.port}/report_bug", {
        "title": args.title,
        "level": args.level,
        "source": args.source,
        "expected": args.expected,
        "actual": args.actual,
        "fix_idea": args.fix_idea,
        "evidence_shot": args.evidence_shot,
        "force": args.force,
    }, timeout=20.0))


def cmd_verify(args):
    fixed_bool = str(args.fixed).strip().lower() in ("1", "true", "yes", "pass")
    _print(_req(f"http://127.0.0.1:{args.port}/verify_verdict", {
        "bug_id": args.bug_id,
        "title": args.title or args.bug_id,
        "fixed": fixed_bool,
        "evidence": args.evidence,
        "remaining_issue": args.remaining,
        "evidence_shot": args.evidence_shot,
    }, timeout=25.0))


def cmd_finish(args):
    _print(_req(f"http://127.0.0.1:{args.port}/finish", {}, timeout=30.0))


def cmd_claim(args):
    qs = urllib.parse.urlencode({"repo": args.repo, "worker": args.worker})
    _print(_req(f"{DASHBOARD_BASE}/api/bugs/next?{qs}", timeout=10.0))


def cmd_dismiss(args):
    _print(_req(f"{DASHBOARD_BASE}/api/bugs/dismiss", {
        "id": args.bug_id,
        "status": args.status,
        "reason": args.reason,
    }))


def cmd_reject(args):
    qs = urllib.parse.urlencode({"id": args.bug_id})
    _print(_req(f"{DASHBOARD_BASE}/api/bugs/verify-result?{qs}", {
        "id": args.bug_id,
        "fixed": False,
        "evidence": "人工/复核驳回虚假验收",
        "remaining_issue": args.reason,
    }))


def cmd_sync_slots(args):
    _print(_req(f"{DASHBOARD_BASE}/api/unity/slots", {"action": "sync", "exe": args.exe}, timeout=30.0))


def main():
    ap = argparse.ArgumentParser(description="QuestPool (Unity) Agent CLI Helper")
    sub = ap.add_subparsers(dest="subcmd", required=True)

    p = sub.add_parser("ensure-dashboard")
    p.add_argument("--exe", default=DEFAULT_EXE)
    p.set_defaults(func=cmd_ensure_dashboard)

    p = sub.add_parser("wait-solo")
    p.add_argument("--port", type=int, default=39892)
    p.add_argument("--timeout", type=float, default=90.0)
    p.set_defaults(func=cmd_wait_solo)

    p = sub.add_parser("state")
    p.add_argument("--port", type=int, default=39892)
    p.add_argument("--pause", action="store_true")
    p.set_defaults(func=cmd_state)

    p = sub.add_parser("think")
    p.add_argument("--port", type=int, default=39892)
    p.add_argument("--badge", default="Scout 实时观察")
    p.add_argument("--color", default="#2563eb")
    p.add_argument("--title", default="QuestPool Unity Solo")
    p.add_argument("--thought", required=True)
    p.set_defaults(func=cmd_think)

    p = sub.add_parser("act")
    p.add_argument("--port", type=int, default=39892)
    p.add_argument("--cmd", default="")
    p.add_argument("--thought", default="")
    p.add_argument("--x", type=float, default=None)
    p.add_argument("--z", type=float, default=None)
    p.add_argument("--target", default="")
    p.add_argument("--scene", default="")
    p.add_argument("--stage", default="")
    p.add_argument("--step", default="")
    p.add_argument("--cli-url", default="")
    p.add_argument("--pitch", type=float, default=None)
    p.add_argument("--yaw", type=float, default=None)
    p.add_argument("--spy", type=int, default=None)
    p.add_argument("--seconds", type=float, default=None)
    p.add_argument("--json", default="")
    p.set_defaults(func=cmd_act)

    p = sub.add_parser("bug")
    p.add_argument("--port", type=int, default=39892)
    p.add_argument("--title", required=True)
    p.add_argument("--level", default="功能不一致")
    p.add_argument("--source", default="Scout 实机看图与遥测核实")
    p.add_argument("--expected", required=True)
    p.add_argument("--actual", required=True)
    p.add_argument("--fix-idea", required=True)
    p.add_argument("--evidence-shot", default="")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_bug)

    p = sub.add_parser("verify")
    p.add_argument("--port", type=int, default=39893)
    p.add_argument("--bug-id", required=True)
    p.add_argument("--title", default="")
    p.add_argument("--fixed", required=True)
    p.add_argument("--evidence", required=True)
    p.add_argument("--remaining", default="")
    p.add_argument("--evidence-shot", default="")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("finish")
    p.add_argument("--port", type=int, default=39892)
    p.set_defaults(func=cmd_finish)

    p = sub.add_parser("claim")
    p.add_argument("--repo", default=DEFAULT_REPO)
    p.add_argument("--worker", default="questpool-hunter")
    p.set_defaults(func=cmd_claim)

    p = sub.add_parser("dismiss")
    p.add_argument("--bug-id", required=True)
    p.add_argument("--status", default="DUPLICATE", choices=["DUPLICATE", "DISMISSED"])
    p.add_argument("--reason", default="重复或误报")
    p.set_defaults(func=cmd_dismiss)

    p = sub.add_parser("reject")
    p.add_argument("--bug-id", required=True)
    p.add_argument("--reason", default="复核截图未体现真实修复，打回重做")
    p.set_defaults(func=cmd_reject)

    p = sub.add_parser("sync-slots")
    p.add_argument("--exe", default=DEFAULT_EXE)
    p.set_defaults(func=cmd_sync_slots)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
