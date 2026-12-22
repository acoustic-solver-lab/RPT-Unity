#!/usr/bin/env python3
"""
Unity 0-Token Deterministic Visual Replay Engine (unity_replay.py)

Replays cases/unity-*.json directly on the real Unity game kernel with ZERO LLM tokens:
  - Launches (or attaches to) the Unity game executable via EmergentTestBridge / ModDevBridge / CliBridge
  - Records continuous H.264 .mp4 video with burned-in Chinese step HUD, 4-line red diagnosis cards,
    C# error panel, and 2D mini-radar via UnityScreenRecorder
  - Saves emergent_trace.jsonl, step/bug screenshots, and report.json into runs/<ts>-unity-replay-<name>/
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from unity_agent import (
    DEFAULT_UNITY_EXE,
    SKILL_ROOT,
    UnityBridgeClient,
    execute_unity_action,
    find_pid_by_port,
    launch_unity_game,
    prune_videos,
    save_json,
    stop_unity_game,
)
from unity_recorder import UnityScreenRecorder


def run_replay(args):
    case_path = Path(args.case)
    if not case_path.exists():
        print(f"Case file not found: {case_path}", flush=True)
        sys.exit(2)

    case_data = json.loads(case_path.read_text(encoding="utf-8-sig"))
    case_name = case_data.get("name") or case_path.stem
    steps = case_data.get("steps") or []

    # Merge case defaults with CLI overrides (CLI explicit ports take priority for multi-slot pool!)
    args.exe = args.exe or case_data.get("exe") or DEFAULT_UNITY_EXE
    args.width = args.width or int(case_data.get("width", 1920))
    args.height = args.height or int(case_data.get("height", 1080))
    args.timescale = args.timescale if args.timescale > 0 else float(case_data.get("timescale", 1.8))
    if args.emergent_port <= 0:
        args.emergent_port = int(case_data.get("emergent_port", 18899))
    if args.dev_port <= 0:
        args.dev_port = int(case_data.get("dev_port", 18420))
    if args.cli_port <= 0:
        args.cli_port = int(case_data.get("cli_port", 18998))

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_stem = re.sub(r"[^a-zA-Z0-9._-]", "_", case_path.stem)
    slot_suffix = f"-s{args.slot_id}" if getattr(args, "slot_id", 0) else f"-p{os.getpid()}"
    out_dir = SKILL_ROOT / "runs" / f"{ts}{slot_suffix}-unity-replay-{safe_stem}"
    video_dir = out_dir / "video"
    video_dir.mkdir(parents=True, exist_ok=True)
    trace_path = out_dir / "emergent_trace.jsonl"
    video_path = video_dir / "unity-replay.mp4"

    bridge = UnityBridgeClient(args.emergent_port, args.dev_port, args.cli_port)
    recorder = UnityScreenRecorder(
        video_path=video_path,
        dev_base=bridge.dev_base,
        out_width=max(960, args.width),
        out_height=max(540, args.height),
        fps=args.video_fps,
        show_minimap=True,
    )

    results: list[dict[str, Any]] = []
    captured_errors: list[dict] = []
    proc = None
    slow_sec = max(0.0, args.slow / 1000.0)

    slot_tag = f"[槽位{args.slot_id}] " if getattr(args, "slot_id", 0) else ""
    print(f"=== {slot_tag}Unity 0-Token Replay | case={case_name} | steps={len(steps)} | exe={Path(args.exe).name} ===", flush=True)

    try:
        proc = launch_unity_game(args, trace_path)
        bridge = UnityBridgeClient(args.emergent_port, args.dev_port, args.cli_port)
        recorder.dev_base = bridge.dev_base
        if proc:
            recorder.set_pid(proc.pid)
        else:
            att_pid = find_pid_by_port(args.emergent_port) or find_pid_by_port(args.dev_port)
            if att_pid:
                recorder.set_pid(att_pid)
        recorder.set_hud("Unity 0-Token 回放", "#2563eb", case_name, "正在连接 Unity 内核与桥接服务...")
        recorder.start()

        ok, err_msg = bridge.wait_ready(proc, timeout_sec=70.0)
        if not ok:
            recorder.set_hud("启动失败", "#dc2626", case_name, actual=err_msg, bug_highlight=True)
            time.sleep(1.5)
            recorder.save_annotated_screenshot(out_dir / "boot_error.png")
            results.append({"step": 0, "action": "boot", "title": "启动 Unity 内核", "status": "FAIL", "detail": err_msg})
        else:
            time.sleep(1.2)
            bridge.logs(clear=True)

            total = len(steps)
            for idx, st in enumerate(steps, 1):
                if proc is not None and proc.poll() is not None:
                    msg = f"第 {idx} 步前游戏进程异常退出 (code={proc.returncode})"
                    results.append({"step": idx, "action": "crash", "title": "进程崩溃", "status": "FAIL", "detail": msg})
                    break

                act = str(st.get("action") or st.get("cmd") or "wait").strip().lower()
                desc = str(st.get("desc") or st.get("thought") or act)
                recorder.set_hud(f"回放 [{idx}/{total}]", "#2563eb", f"{case_name}", f"{act}: {desc}")
                bridge.note(f"Replay {idx}/{total}: {desc[:80]}")

                tail = bridge.trace_tail(2)
                latest = tail[-1] if tail else {}
                recorder.update_telemetry(latest, captured_errors)

                # Pull any newly emitted C# errors
                logs_data, _ = bridge.logs(clear=True)
                if logs_data and int(logs_data.get("count", 0)) > 0:
                    for e in logs_data.get("logs", []):
                        captured_errors.append(e)
                    recorder.update_telemetry(latest, captured_errors)

                status = "PASS"
                detail = ""

                if act == "goto":
                    sc = str(st.get("scene") or "park")
                    bridge.goto_scene(sc)
                    for _ in range(35):
                        h, _ = bridge.health()
                        if h and h.get("scene") and h.get("scene") != "MY_TITLE":
                            break
                        time.sleep(0.8)
                    time.sleep(2.2)
                    h, _ = bridge.health()
                    detail = f"scene={h.get('scene') if h else '?'}"

                elif act == "assert_no_errors":
                    bad = [
                        e for e in captured_errors
                        if any(k in ((e.get("type") or "") + " " + (e.get("message") or "")) for k in ("Exception", "NullReference", "MissingMethod", "MissingReference", "Fatal"))
                    ]
                    if bad:
                        status = "BUG_REPRODUCED"
                        detail = f"捕获 {len(bad)} 条 C# 异常: {(bad[0].get('message') or '')[:160]}"
                        recorder.set_hud(
                            badge="断言捕获 C# 异常",
                            badge_color="#dc2626",
                            title=desc,
                            source="Unity / BepInEx 异常日志监控",
                            expected="零未捕获 C# Exception / Fatal 异常",
                            actual=detail,
                            fix_idea="排查对应 C# 模块调用栈并修复",
                            bug_highlight=True,
                        )
                        time.sleep(0.5)
                        recorder.save_annotated_screenshot(out_dir / f"step_{idx:02d}_error.png")
                        time.sleep(1.5)
                    else:
                        detail = "0 C# exceptions"

                elif act == "assert_scene":
                    exp = str(st.get("expected") or "")
                    h, _ = bridge.health()
                    cur_sc = (h or {}).get("scene", "")
                    if exp and exp.lower() not in cur_sc.lower():
                        status = "FAIL"
                        detail = f"expected scene '{exp}', got '{cur_sc}'"
                    else:
                        detail = f"scene='{cur_sc}'"

                elif act == "assert_state":
                    field = str(st.get("field") or "")
                    tail_now = bridge.trace_tail(1)
                    cur = tail_now[-1] if tail_now else {}
                    val = cur.get(field)
                    if "expected" in st and val != st["expected"]:
                        status = "FAIL"
                        detail = f"{field}={val!r}, expected {st['expected']!r}"
                    elif "min" in st and (val is None or float(val) < float(st["min"])):
                        status = "FAIL"
                        detail = f"{field}={val!r} < min {st['min']!r}"
                    else:
                        detail = f"{field}={val!r}"

                elif act == "screenshot":
                    fname = str(st.get("name") or f"step_{idx:02d}.png")
                    if not fname.endswith(".png"):
                        fname += ".png"
                    recorder.save_annotated_screenshot(out_dir / fname)
                    detail = f"saved {fname}"

                elif act == "note":
                    txt = str(st.get("text") or desc)
                    bridge.note(txt)
                    detail = txt

                else:
                    # Support relative dx/dz offsets for moveto in portable smoke cases!
                    dec = dict(st)
                    dec["cmd"] = act
                    if act == "moveto" and ("dx" in st or "dz" in st) and latest.get("player"):
                        pl = latest["player"]
                        dec["x"] = float(pl.get("x", 0.0)) + float(st.get("dx", 0.0))
                        dec["z"] = float(pl.get("z", 0.0)) + float(st.get("dz", 0.0))
                    detail, _ = execute_unity_action(bridge, dec, recorder=recorder, exec_timescale=args.timescale)

                if st.get("screenshot"):
                    recorder.save_annotated_screenshot(out_dir / f"step_{idx:02d}_{act}.png")

                results.append({"step": idx, "action": act, "title": desc, "status": status, "detail": detail})
                print(f"  [{idx:02d}/{total}] {status} | {act} | {detail}", flush=True)
                if slow_sec > 0:
                    time.sleep(slow_sec)

            # In attach mode, export recent trace tail into out_dir/emergent_trace.jsonl so 2D radar works!
            if args.attach and not trace_path.exists():
                tail_all = bridge.trace_tail(400)
                if tail_all:
                    trace_path.write_text(
                        "\n".join(json.dumps(x, ensure_ascii=False) for x in tail_all) + "\n",
                        encoding="utf-8",
                    )

            # Final summary banner + screenshot
            fails = sum(1 for r in results if r["status"] in ("FAIL", "BUG_REPRODUCED"))
            recorder.set_hud(
                badge="回放通过" if fails == 0 else "回放发现异常",
                badge_color="#16a34a" if fails == 0 else "#dc2626",
                title=case_name,
                thought=f"共 {len(results)} 步，通过 {len(results) - fails} 步，异常 {fails} 步",
                bug_highlight=fails > 0,
            )
            time.sleep(0.5)
            recorder.save_annotated_screenshot(out_dir / "final_summary.png")
            time.sleep(1.0)
    finally:
        vid_info = recorder.stop()
        stop_unity_game(proc)
        print(f"[Unity Replay] Video saved: {vid_info}", flush=True)

    prune_videos()
    report = {
        "case": f"🎮 {slot_tag}{case_name}",
        "target_type": "unity",
        "exe": str(args.exe),
        "results": results,
        "csharp_errors_count": len(captured_errors),
    }
    save_json(out_dir / "report.json", report)
    fails = sum(1 for r in results if r["status"] in ("FAIL", "BUG_REPRODUCED"))
    print(f"=== Unity Replay Done | total={len(results)} | fails={fails} | out={out_dir.name} ===", flush=True)
    if fails > 0:
        sys.exit(1)


def main():
    ap = argparse.ArgumentParser(description="Unity 0-Token Deterministic Replay & Recorder")
    ap.add_argument("case", help="Path to cases/unity-*.json")
    ap.add_argument("--exe", default="", help="Override Unity executable path")
    ap.add_argument("--attach", action="store_true")
    ap.add_argument("--slow", type=int, default=400, help="Extra pause between steps (ms)")
    ap.add_argument("--width", type=int, default=0)
    ap.add_argument("--height", type=int, default=0)
    ap.add_argument("--timescale", type=float, default=0.0)
    ap.add_argument("--video-fps", type=int, default=10)
    ap.add_argument("--emergent-port", type=int, default=0)
    ap.add_argument("--dev-port", type=int, default=0)
    ap.add_argument("--cli-port", type=int, default=0)
    ap.add_argument("--slot-id", type=int, default=0)
    ap.add_argument("--headless", action="store_true", help="Run Unity without stealing focus")
    args = ap.parse_args()
    run_replay(args)


if __name__ == "__main__":
    main()
