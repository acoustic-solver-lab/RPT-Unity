#!/usr/bin/env python3
"""
Unity Solo QA Daemon (unity_solo.py)

Unity counterpart to scripts/solo.py — lets ANY capable coding/multimodal Agent
(Antigravity, Claude Code, Codex, or custom scripts) directly drive a real Unity game
step-by-step while automatically keeping the FULL emergent-qa-loop pipeline intact:
  - Allocates a lightweight NTFS-junction sandbox slot (syncs latest DLLs automatically)
  - Continuously records H.264 .mp4 game video with burned-in Chinese HUD, 4-line red
    diagnosis cards, C# error panel, and 2D tactical mini-radar via UnityScreenRecorder
  - Saves clean PNG screenshots on every /state or /act so the Agent can inspect real visuals
  - Logs real verified bugs into shared memory/bugs_store.json + saves bug_XX.png
  - Supports /verify_verdict to burn PASS/FAIL banner, save verify_result.png, and POST
    verdict straight back to dashboard.py (/api/bugs/verify-result)
  - Losslessly exports executed actions to cases/unity-solo-<ts>.json for 0-token replay

HTTP API (default http://127.0.0.1:39892):
  GET  /health          -> daemon & Unity bridge status + run_dir + ports
  GET  /state           -> latest 3D telemetry + C# errors + fresh clean screenshot path
  POST /think           -> {"badge", "color", "title", "thought"} updates live video HUD + radar note
  POST /act             -> {"cmd", ...} executes Unity action, records replay step, returns outcome + shot
  POST /report_bug      -> {"title", "level", "source", "expected", "actual", "fix_idea"}
  POST /verify_verdict  -> {"bug_id", "fixed", "evidence", "remaining_issue", "callback_url"}
  POST /finish          -> finalize .mp4, export 0-token replay case, write report.json, exit cleanly
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from unity_agent import (
    BUGS_STORE,
    DEFAULT_UNITY_EXE,
    SKILL_ROOT,
    UnityBridgeClient,
    _game_key,
    execute_unity_action,
    is_duplicate_bug,
    launch_unity_game,
    load_json,
    prune_videos,
    save_json,
    stop_unity_game,
)
from unity_recorder import UnityScreenRecorder
from unity_sandbox_pool import provision_sandbox_slot


class SoloSession:
    def __init__(self, args):
        self.args = args
        self.lock = threading.Lock()
        self.ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.slot_info: dict[str, Any] | None = None

        if args.slot > 0 and not args.attach:
            self.slot_info = provision_sandbox_slot(args.exe, args.slot)
            args.exe = self.slot_info["exe_path"]
            if args.emergent_port <= 0:
                args.emergent_port = 18910 + args.slot
            if args.dev_port <= 0:
                args.dev_port = 18430 + args.slot
            if args.cli_port <= 0:
                args.cli_port = 19010 + args.slot
        else:
            if args.emergent_port <= 0:
                args.emergent_port = 18899
            if args.dev_port <= 0:
                args.dev_port = 18420
            if args.cli_port <= 0:
                args.cli_port = 18998

        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", args.name or "solo")
        slot_tag = f"-s{args.slot}" if args.slot > 0 else f"-p{os.getpid()}"
        self.out_dir = SKILL_ROOT / "runs" / f"{self.ts}{slot_tag}-unity-solo-{safe_name}"
        self.video_dir = self.out_dir / "video"
        self.shots_dir = self.out_dir / "_live_shots"
        self.video_dir.mkdir(parents=True, exist_ok=True)
        self.shots_dir.mkdir(parents=True, exist_ok=True)

        self.trace_path = self.out_dir / "emergent_trace.jsonl"
        self.video_path = self.video_dir / "unity-solo.mp4"

        self.proc = launch_unity_game(args, self.trace_path)
        self.bridge = UnityBridgeClient(args.emergent_port, args.dev_port, args.cli_port)
        self.recorder = UnityScreenRecorder(
            video_path=self.video_path,
            pid=self.proc.pid if self.proc else None,
            dev_base=self.bridge.dev_base,
            out_width=max(960, args.width),
            out_height=max(540, args.height),
            fps=args.video_fps,
            show_minimap=True,
        )

        self.gkey = _game_key(args.exe)
        self.mem_file = SKILL_ROOT / "memory" / f"unity_{self.gkey}_bugs.json"
        self.bugs_added: list[dict] = []
        self.recorded_steps: list[dict] = []
        self.captured_errors: list[dict] = []
        self.verdict_info: dict[str, Any] | None = None
        self.step_seq = 0
        self.finished = False

    def boot(self):
        self.recorder.set_hud(
            badge=f"Agent Solo" + (f" [槽位{self.args.slot}]" if self.args.slot > 0 else ""),
            badge_color="#7c3aed",
            title=self.args.name or "Unity 实机自主测试",
            thought="正在启动 Unity 内核并建立桥接...",
        )
        self.recorder.start()

        ok, msg = self.bridge.wait_ready(self.proc, timeout_sec=75.0)
        if not ok:
            raise RuntimeError(f"Unity boot failed: {msg}")
        time.sleep(1.2)

        if self.args.scene:
            self.recorder.set_hud("切换场景", "#2563eb", f"进入 {self.args.scene}", "等待场景加载与初始化...")
            self.bridge.goto_scene(self.args.scene)
            self.recorded_steps.append({"action": "goto", "scene": self.args.scene, "desc": f"进入场景 {self.args.scene}"})
            for _ in range(35):
                h, _ = self.bridge.health()
                if h and h.get("scene") and h.get("scene") != "MY_TITLE":
                    break
                time.sleep(0.8)
            time.sleep(2.4)

        self.bridge.logs(clear=True)
        if self.args.enable_duty:
            self.bridge.action("duty", on="1")
            self.recorded_steps.append({"action": "duty", "on": "1", "desc": "开启女警执勤模式"})
            time.sleep(0.5)

        tail = self.bridge.trace_tail(1)
        if tail:
            self.recorder.update_telemetry(tail[-1], self.captured_errors)
        self.recorder.set_hud("Agent 接管就绪", "#16a34a", self.args.name or "Unity Solo", "等待 Agent 实时观察与操控...")

    def _pull_errors(self) -> list[dict]:
        new_errs = []
        logs_data, _ = self.bridge.logs(clear=True)
        if logs_data and int(logs_data.get("count", 0)) > 0:
            for e in logs_data.get("logs", []):
                self.captured_errors.append(e)
                new_errs.append(e)
        return new_errs

    def _capture_live_shot(self, tag: str) -> str:
        """Save a token-friendly 960x540 JPEG in a 3-slot rolling ring (prevents disk bloat and cuts vision tokens ~65%)."""
        self.step_seq += 1
        slot = self.step_seq % 3
        p = self.shots_dir / f"live_{slot}.jpg"
        im = self.recorder.capture_clean_frame()
        if im is not None:
            try:
                from PIL import Image as _PILImage
                rgb = im.convert("RGB")
                max_w = int(os.environ.get("RPT_UNITY_PREVIEW_WIDTH", "960"))
                if rgb.width > max_w:
                    nh = max(1, int(rgb.height * (max_w / rgb.width)))
                    rgb = rgb.resize((max_w, nh), _PILImage.Resampling.BILINEAR)
                rgb.save(str(p), format="JPEG", quality=82, optimize=True)
                return str(p)
            except Exception:
                im.save(str(p.with_suffix(".png")), format="PNG")
                return str(p.with_suffix(".png"))
        return ""

    def get_state(self, pause: bool = False) -> dict[str, Any]:
        with self.lock:
            if pause:
                self.bridge.timescale(0.0)
            new_errs = self._pull_errors()
            h, _ = self.bridge.health()
            tail = self.bridge.trace_tail(2)
            latest = tail[-1] if tail else {}
            self.recorder.update_telemetry(latest, self.captured_errors)
            shot = self._capture_live_shot("state")
            return {
                "ok": True,
                "health": h,
                "latest": latest,
                "new_errors": new_errs,
                "total_errors": len(self.captured_errors),
                "screenshot": shot,
                "ports": {
                    "emergent": self.args.emergent_port,
                    "dev": self.args.dev_port,
                    "cli": self.args.cli_port,
                },
                "bridges": {
                    "emg_base": self.bridge.emg_base,
                    "dev_base": self.bridge.dev_base,
                    "cli_base": self.bridge.cli_base,
                },
                "run_dir": str(self.out_dir),
            }

    def think(self, body: dict) -> dict[str, Any]:
        with self.lock:
            badge = str(body.get("badge") or "Agent 实时观察")
            color = str(body.get("color") or "#2563eb")
            title = str(body.get("title") or self.args.name or "Unity Solo")
            thought = str(body.get("thought") or "")
            self.recorder.set_hud(badge=badge, badge_color=color, title=title, thought=thought)
            if thought:
                self.bridge.note(f"Agent: {thought[:120]}")
            return {"ok": True}

    def act(self, body: dict) -> dict[str, Any]:
        with self.lock:
            thought = str(body.get("thought") or "").strip()
            cmd_name = str(body.get("cmd") or body.get("action") or "wait").strip().lower()
            if thought:
                self.recorder.set_hud(f"Agent 操控 [{cmd_name}]", "#2563eb", self.args.name or "Unity Solo", thought)
                self.bridge.note(f"Agent: {thought[:120]}")

            dec = dict(body)
            dec["cmd"] = cmd_name
            outcome, r_step = execute_unity_action(
                self.bridge, dec, recorder=self.recorder, exec_timescale=float(body.get("timescale") or self.args.timescale)
            )
            if thought:
                r_step["thought"] = thought
            self.recorded_steps.append(r_step)

            new_errs = self._pull_errors()
            tail = self.bridge.trace_tail(2)
            latest = tail[-1] if tail else {}
            self.recorder.update_telemetry(latest, self.captured_errors)
            shot = self._capture_live_shot(cmd_name)
            return {
                "ok": True,
                "cmd": cmd_name,
                "outcome": outcome,
                "new_errors": new_errs,
                "latest": latest,
                "screenshot": shot,
            }

    def report_bug(self, body: dict) -> dict[str, Any]:
        with self.lock:
            title = str(body.get("title") or "").strip()
            if not title:
                return {"ok": False, "error": "title is required"}
            level = str(body.get("level") or "功能不一致")
            source = str(body.get("source") or "Agent 实机核验")
            expected = str(body.get("expected") or "")
            actual = str(body.get("actual") or "")
            fix_idea = str(body.get("fix_idea") or "")
            skip_dedup = bool(body.get("force", False))

            tail = self.bridge.trace_tail(1)
            latest = tail[-1] if tail else {}
            cur_scene = latest.get("scene") or self.args.scene or "unknown"
            cur_phase = latest.get("phase") or ""
            pl = latest.get("player") or {}
            coords = f"({pl.get('x', 0)}, {pl.get('y', 0)}, {pl.get('z', 0)})" if pl else ""

            bug_memory = load_json(self.mem_file)
            bugs_store = load_json(BUGS_STORE)
            if not skip_dedup:
                dup = is_duplicate_bug(title, actual, cur_scene, bug_memory + self.bugs_added)
                if dup:
                    return {"ok": False, "duplicate": True, "matched": dup}

            evidence_shot = str(body.get("evidence_shot") or "").strip()
            self.recorder.set_hud(
                badge="Unity 抓到缺陷",
                badge_color="#dc2626",
                title=title,
                source=source,
                expected=expected,
                actual=actual,
                fix_idea=fix_idea,
                bug_highlight=True,
            )
            self.bridge.note(f"BUG: {title[:60]}")
            shot_path = self.out_dir / f"bug_{len(self.bugs_added) + 1:02d}.png"
            if evidence_shot and Path(evidence_shot).exists():
                self.recorder.save_annotated_screenshot(shot_path, source_image_path=evidence_shot)
                self.recorder.hold_frozen_frame(evidence_shot, seconds=2.2)
            else:
                time.sleep(0.5)
                self.recorder.save_annotated_screenshot(shot_path)
                time.sleep(1.8)

            bug_id = f"BUG-{datetime.now().strftime('%m%d%H%M%S')}-{len(self.bugs_added) + 1}"
            entry_label = f"unity://{self.gkey}/{cur_scene}" + (f" ({cur_phase})" if cur_phase else "")
            rec = {
                "id": bug_id,
                "target_type": "unity",
                "title": title,
                "level": level,
                "url": entry_label,
                "scene": cur_scene,
                "phase": cur_phase,
                "coords": coords,
                "exe_path": str(self.args.exe),
                "trace_path": str(self.trace_path),
                "source": source,
                "expected": expected,
                "actual": actual,
                "fix_idea": fix_idea,
                "screenshot": str(shot_path),
                "status": "OPEN",
                "round": 0,
                "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "history": [f"由 Agent Solo ({self.args.name}) 实机看图核实发现"],
            }
            self.bugs_added.append(rec)
            bug_memory.append({"title": title, "actual": actual, "scene": cur_scene, "url": entry_label})
            bugs_store.insert(0, rec)
            save_json(self.mem_file, bug_memory[-200:])
            save_json(BUGS_STORE, bugs_store[:200])
            return {"ok": True, "bug": rec, "screenshot": str(shot_path)}

    def verify_verdict(self, body: dict) -> dict[str, Any]:
        with self.lock:
            bug_id = str(body.get("bug_id") or "").strip()
            fixed = bool(body.get("fixed", False))
            evidence = str(body.get("evidence") or "")
            remaining = str(body.get("remaining_issue") or "")
            cb_url = str(body.get("callback_url") or (f"http://127.0.0.1:39900/api/bugs/verify-result?id={urllib.parse.quote(bug_id)}" if bug_id else ""))
            title = str(body.get("title") or bug_id or "Unity 自动验收")

            evidence_shot = str(body.get("evidence_shot") or "").strip()
            self.recorder.set_hud(
                badge=f"{'验收通过' if fixed else '验收打回'} {bug_id}",
                badge_color="#16a34a" if fixed else "#dc2626",
                title=title,
                thought=evidence[:200],
                actual=remaining[:180] if not fixed else "",
                bug_highlight=not fixed,
            )
            shot_path = self.out_dir / "verify_result.png"
            if evidence_shot and Path(evidence_shot).exists():
                self.recorder.save_annotated_screenshot(shot_path, source_image_path=evidence_shot)
                self.recorder.hold_frozen_frame(evidence_shot, seconds=2.4)
            else:
                time.sleep(0.6)
                self.recorder.save_annotated_screenshot(shot_path)
                time.sleep(1.8)

            self.verdict_info = {
                "bug_id": bug_id,
                "title": title,
                "fixed": fixed,
                "evidence": evidence,
                "remaining_issue": remaining,
                "screenshot": str(shot_path),
            }

            cb_resp = None
            if cb_url:
                try:
                    req = urllib.request.Request(
                        cb_url,
                        data=json.dumps({"id": bug_id, "fixed": fixed, "evidence": evidence, "remaining_issue": remaining}, ensure_ascii=False).encode("utf-8"),
                        headers={"Content-Type": "application/json; charset=utf-8"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=10) as r:
                        cb_resp = r.read().decode("utf-8", errors="replace")
                except Exception as ex:
                    cb_resp = f"callback error: {ex}"
            return {"ok": True, "verdict": self.verdict_info, "callback_resp": cb_resp}

    def finish(self) -> dict[str, Any]:
        with self.lock:
            if self.finished:
                return {"ok": True, "already_finished": True}
            self.finished = True
            if self.args.attach and not self.trace_path.exists():
                tail_all = self.bridge.trace_tail(400)
                if tail_all:
                    self.trace_path.write_text(
                        "\n".join(json.dumps(x, ensure_ascii=False) for x in tail_all) + "\n",
                        encoding="utf-8",
                    )
            if self.args.attach:
                try:
                    self.bridge.timescale(1.0)
                except Exception:
                    pass
            vid_info = self.recorder.stop()
            stop_unity_game(self.proc)

            case_file_name = ""
            if self.recorded_steps and not self.verdict_info:
                slot_tag = f"-s{self.args.slot}" if self.args.slot > 0 else ""
                case_file = SKILL_ROOT / "cases" / f"unity-solo-{self.ts}{slot_tag}.json"
                save_json(case_file, {
                    "name": f"Unity Solo 录制 ({self.args.name} · {self.ts})",
                    "target_type": "unity",
                    "exe": str(self.args.exe),
                    "scene": self.args.scene,
                    "width": self.args.width,
                    "height": self.args.height,
                    "timescale": self.args.timescale,
                    "steps": self.recorded_steps,
                    "bugs_discovered": [{"id": b["id"], "title": b["title"]} for b in self.bugs_added],
                })
                case_file_name = case_file.name

            prune_videos()
            if self.verdict_info:
                v = self.verdict_info
                report = {
                    "case": f"{'✅ Agent验收通过' if v['fixed'] else '❌ Agent验收打回'} {v['bug_id']} · {v['title'][:26]}",
                    "target_type": "unity",
                    "bug_id": v["bug_id"],
                    "fixed": v["fixed"],
                    "evidence": v["evidence"],
                    "remaining_issue": v["remaining_issue"],
                    "results": [{"step": 1, "title": v["title"], "status": "PASS" if v["fixed"] else "FAIL"}],
                }
            else:
                report = {
                    "case": f"🎮 Agent Solo 实机探索 ({self.args.name})",
                    "target_type": "unity",
                    "exe": str(self.args.exe),
                    "scene": self.args.scene,
                    "bugs_added": self.bugs_added,
                    "results": [{"step": i + 1, "title": b["title"], "status": "BUG_REPRODUCED"} for i, b in enumerate(self.bugs_added)],
                    "csharp_errors_count": len(self.captured_errors),
                    "steps_executed": len(self.recorded_steps),
                }
            save_json(self.out_dir / "report.json", report)
            return {
                "ok": True,
                "run_id": self.out_dir.name,
                "run_dir": str(self.out_dir),
                "video": vid_info,
                "bugs_count": len(self.bugs_added),
                "case_file": case_file_name,
            }


def main():
    ap = argparse.ArgumentParser(description="Unity Solo QA Recording Daemon for Direct Agent Control")
    ap.add_argument("--port", type=int, default=39892)
    ap.add_argument("--name", default="questpool-solo")
    ap.add_argument("--exe", default=DEFAULT_UNITY_EXE)
    ap.add_argument("--slot", type=int, default=3, help="Sandbox slot index (1..6, 0=use --exe directly)")
    ap.add_argument("--attach", action="store_true")
    ap.add_argument("--scene", default="park")
    ap.add_argument("--enable-duty", dest="enable_duty", action="store_true", default=True)
    ap.add_argument("--no-duty", dest="enable_duty", action="store_false")
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--timescale", type=float, default=1.5)
    ap.add_argument("--video-fps", type=int, default=10)
    ap.add_argument("--emergent-port", type=int, default=0)
    ap.add_argument("--dev-port", type=int, default=0)
    ap.add_argument("--cli-port", type=int, default=0)
    ap.add_argument("--headless", action="store_true", default=True)
    args = ap.parse_args()

    session = SoloSession(args)
    session.boot()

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

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/", "/health"):
                self._json({
                    "ok": True,
                    "name": args.name,
                    "slot": args.slot,
                    "run_id": session.out_dir.name,
                    "ports": {"emergent": args.emergent_port, "dev": args.dev_port, "cli": args.cli_port},
                })
            elif parsed.path == "/state":
                qs = urllib.parse.parse_qs(parsed.query)
                pause = (qs.get("pause") or ["0"])[0] in ("1", "true")
                self._json(session.get_state(pause=pause))
            else:
                self._json({"ok": False, "error": "not found"}, 404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if self.path == "/think":
                self._json(session.think(body))
            elif self.path == "/act":
                self._json(session.act(body))
            elif self.path == "/report_bug":
                self._json(session.report_bug(body))
            elif self.path == "/verify_verdict":
                self._json(session.verify_verdict(body))
            elif self.path == "/finish":
                res = session.finish()
                self._json(res)
                threading.Thread(target=server.shutdown, daemon=True).start()
            else:
                self._json({"ok": False, "error": "not found"}, 404)

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"UNITY_SOLO_READY http://127.0.0.1:{args.port} run={session.out_dir.name} slot={args.slot}", flush=True)
    try:
        server.serve_forever()
    finally:
        session.finish()


if __name__ == "__main__":
    main()
