#!/usr/bin/env python3
"""
Unity Autonomous Emergent QA & Auto-Verify Engine (unity_agent.py)

Drop-in Unity counterpart to browser_use_agent.py / emergent_agent.py inside emergent-qa-loop:
  - Launches (or attaches to) a real Unity game executable with BepInEx test bridges:
      * EmergentTestBridge (default 127.0.0.1:18899): /health, /logs, /trace/tail, /action
      * ModDevBridge       (default 127.0.0.1:18420): --dev-lite, /screenshot, /inspect, /dump/vanilla
      * GameCliBridge      (default 127.0.0.1:18998): /goto, /status, /npcs, /ui
  - Continuously records real Unity game video (.mp4) with burned-in Chinese HUD,
    4-line red diagnosis cards, C# error panel, and 2D mini-radar via UnityScreenRecorder.
  - Runs 3-layer hard defect monitors (Process Crash, Frame Freeze >4s, Unity/BepInEx C# Exception,
    3D Stuck/CamOccluded/OffMesh) + LLM-driven Observe->Think->Act->ReportBug loop
    (pausing timeScale=0 while LLM thinks; supports Vision screenshots + OpenAI/Anthropic APIs).
  - Deduplicates bugs into memory/unity_<game>_bugs.json, registers tickets into shared
    memory/bugs_store.json (target_type="unity"), and optionally triggers immediate
    auto-dispatch to DSH/Claude/Codex!
  - Losslessly exports executed actions to cases/unity-emergent-<ts>.json for 0-token replay.
  - Supports --mode verify to auto-verify fixed Unity bugs and POST verdict to --callback-url.
"""

from __future__ import annotations

import argparse
import base64
import difflib
import io
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

# Ensure sibling imports work regardless of cwd
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from unity_recorder import UnityScreenRecorder


def _load_dotenv():
    env_p = SCRIPT_DIR.parent / ".env"
    if not env_p.exists():
        return
    for raw in env_p.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

SKILL_ROOT = SCRIPT_DIR.parent
BUGS_STORE = SKILL_ROOT / "memory" / "bugs_store.json"
DEFAULT_UNITY_EXE = os.environ.get("QUESTPOOL_UNITY_EXE", "")


# ---------------------------------------------------------------------------
# Shared Persistence, Dedup & Video Retention Helpers
# ---------------------------------------------------------------------------

def load_json(path: Path) -> list:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            return []
    return []


def save_json(path: Path, data: Any):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _game_key(exe_path: str) -> str:
    stem = Path(exe_path).stem if exe_path else "unity_game"
    return re.sub(r"[^a-zA-Z0-9._-]", "_", stem.lower() or "unity_game")


def _char_bigrams(s: str) -> set[str]:
    cleaned = re.sub(r"[\s\W_]+", "", (s or "").lower())
    if len(cleaned) < 2:
        return {cleaned} if cleaned else set()
    return {cleaned[i:i + 2] for i in range(len(cleaned) - 1)}


def is_duplicate_bug(title: str, actual: str, scene: str, known: list) -> str:
    new_sig = (title + " " + actual).strip().lower()
    new_bg = _char_bigrams(title + actual)
    for old in known:
        ot = (old.get("title") or "").strip()
        oa = (old.get("actual") or "").strip()
        osig = (ot + " " + oa).strip().lower()
        osc = (old.get("scene") or old.get("url") or "").strip().lower()
        rt = difflib.SequenceMatcher(None, title.lower(), ot.lower()).ratio()
        rs = difflib.SequenceMatcher(None, new_sig, osig).ratio()
        old_bg = _char_bigrams(ot + oa)
        jacc = (len(new_bg & old_bg) / max(1, len(new_bg | old_bg))) if (new_bg and old_bg) else 0.0
        same_sc = bool(scene and scene.lower() in osc)
        if rt >= 0.55 or rs >= 0.52 or (same_sc and (rt >= 0.36 or jacc >= 0.28)):
            return ot
    return ""


def prune_videos(keep: int = 8):
    runs = SKILL_ROOT / "runs"
    if not runs.exists():
        return
    with_vid = sorted(
        [
            d for d in runs.iterdir()
            if d.is_dir() and (d / "video").exists() and (
                any((d / "video").glob("*.mp4")) or any((d / "video").glob("*.webm"))
            )
        ],
        key=lambda x: x.stat().st_mtime,
        reverse=True,
    )
    for old_d in with_vid[keep:]:
        shutil.rmtree(old_d / "video", ignore_errors=True)


# ---------------------------------------------------------------------------
# Unity HTTP Bridge Client
# ---------------------------------------------------------------------------

def try_json(url: str, timeout: float = 3.5) -> tuple[Any, str | None]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", errors="replace")), None
    except Exception as ex:
        return None, str(ex)


class UnityBridgeClient:
    def __init__(self, emg_port: int = 18899, dev_port: int = 18420, cli_port: int = 18998):
        self.emg_base = f"http://127.0.0.1:{emg_port}"
        self.dev_base = f"http://127.0.0.1:{dev_port}"
        self.cli_base = f"http://127.0.0.1:{cli_port}"

    def health(self) -> tuple[dict | None, str | None]:
        return try_json(f"{self.emg_base}/health", timeout=2.0)

    def dev_health(self) -> tuple[dict | None, str | None]:
        return try_json(f"{self.dev_base}/health", timeout=2.0)

    def logs(self, clear: bool = False) -> tuple[dict | None, str | None]:
        suffix = "?clear=1" if clear else ""
        return try_json(f"{self.emg_base}/logs{suffix}", timeout=2.0)

    def trace_tail(self, n: int = 2) -> list[dict]:
        data, _ = try_json(f"{self.emg_base}/trace/tail?n={n}", timeout=2.5)
        return data if isinstance(data, list) else []

    def note(self, text: str):
        if text:
            try_json(f"{self.emg_base}/action?cmd=note&text={urllib.parse.quote(text[:140])}", timeout=1.8)

    def timescale(self, value: float):
        try_json(f"{self.emg_base}/action?cmd=timescale&value={value:.2f}", timeout=1.8)

    def action(self, cmd: str, **params) -> tuple[dict | None, str | None]:
        qs = {"cmd": cmd}
        for k, v in params.items():
            if v is not None and v != "":
                qs[k] = str(v)
        url = f"{self.emg_base}/action?{urllib.parse.urlencode(qs)}"
        return try_json(url, timeout=4.5)

    def goto_scene(self, scene: str) -> tuple[dict | None, str | None]:
        return try_json(f"{self.cli_base}/goto?scene={urllib.parse.quote(scene)}", timeout=5.0)

    def wait_ready(self, proc: subprocess.Popen | None, timeout_sec: float = 70.0) -> tuple[bool, str]:
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if proc is not None and proc.poll() is not None:
                return False, f"游戏进程启动崩溃退出 (code={proc.returncode})"
            eh, _ = self.health()
            if eh and eh.get("status") == "ok":
                return True, "ok"
            time.sleep(0.8)
        return False, f"等待 EmergentTestBridge ({self.emg_base}/health) 超时 ({timeout_sec}s)"


# ---------------------------------------------------------------------------
# Multimodal LLM Client (OpenAI-Compatible & Anthropic Messages API)
# ---------------------------------------------------------------------------

def _resolve_llm_endpoint(api_base: str, api_key: str) -> tuple[str, str, bool]:
    base = (
        api_base
        or os.environ.get("QA_API_BASE")
        or os.environ.get("OPENAI_BASE_URL")
        or os.environ.get("ANTHROPIC_BASE_URL")
        or "https://api.openai.com"
    ).strip().rstrip("/")
    key = (
        api_key
        or os.environ.get("QA_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or os.environ.get("ANTHROPIC_AUTH_TOKEN")
        or ""
    ).strip()
    is_anthropic = ("/v1/messages" in base) or (
        not api_base
        and not os.environ.get("QA_API_BASE")
        and not os.environ.get("OPENAI_BASE_URL")
        and bool(os.environ.get("ANTHROPIC_BASE_URL"))
    )
    if is_anthropic:
        url = base if base.endswith("/v1/messages") else f"{base}/v1/messages"
    else:
        if base.endswith("/chat/completions"):
            url = base
        elif base.endswith("/v1"):
            url = f"{base}/chat/completions"
        else:
            url = f"{base}/v1/chat/completions"
    return url, key, is_anthropic


def _encode_pil_jpeg_b64(img, max_w: int = 576) -> str:
    w, h = img.size
    if w > max_w:
        nh = max(1, int(h * (max_w / w)))
        img = img.resize((max_w, nh))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=72)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def call_llm(
    system_prompt: str,
    user_prompt: str,
    api_base: str,
    api_key: str,
    model: str,
    image_b64: str | None = None,
    max_tokens: int = 900,
    temperature: float = 0.35,
    retries: int = 1,
    timeout: float = 28.0,
) -> str:
    url, key, is_anthropic = _resolve_llm_endpoint(api_base, api_key)
    last_ex: Exception | None = None

    for attempt in range(retries + 1):
        try:
            cur_timeout = timeout if attempt == 0 else min(22.0, timeout)
            if is_anthropic:
                content: Any
                if image_b64:
                    content = [
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": "image/jpeg", "data": image_b64},
                        },
                        {"type": "text", "text": user_prompt},
                    ]
                else:
                    content = user_prompt
                body = {
                    "model": model,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                    "system": system_prompt,
                    "messages": [{"role": "user", "content": content}],
                }
                headers = {
                    "Content-Type": "application/json",
                    "x-api-key": key,
                    "Authorization": f"Bearer {key}",
                    "anthropic-version": "2023-06-01",
                }
                req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST", headers=headers)
                with urllib.request.urlopen(req, timeout=cur_timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    blocks = data.get("content") or []
                    texts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
                    return "\n".join(texts) if texts else json.dumps(data, ensure_ascii=False)

            if image_b64:
                user_content: Any = [
                    {"type": "text", "text": user_prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
                ]
            else:
                user_content = user_prompt

            body = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Authorization"] = f"Bearer {key}"
            req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST", headers=headers)
            with urllib.request.urlopen(req, timeout=cur_timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                return data["choices"][0]["message"]["content"]
        except Exception as ex:
            last_ex = ex
            # If vision request timed out or failed, immediately fall back to text-only on retry!
            if image_b64 and attempt == 0:
                print(f"  [LLM] vision attempt failed ({ex}), retrying text-only...", flush=True)
                image_b64 = None
            if attempt < retries:
                time.sleep(0.8)
    raise last_ex or RuntimeError("LLM call failed")


def extract_json_obj(text: str) -> dict | None:
    if not text:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.IGNORECASE | re.MULTILINE)
    m = re.search(r"\{[\s\S]*\}", cleaned)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Telemetry Prompt Builder & Action Executor
# ---------------------------------------------------------------------------

def build_state_prompt(
    latest: dict,
    memory: list[str],
    step_idx: int,
    goal: str,
    known_titles: list[str],
    recent_errors: list[dict],
    mode: str = "explore",
    bug_to_verify: dict | None = None,
    fix_summary: str = "",
    bridge: UnityBridgeClient | None = None,
) -> str:
    p = latest.get("player") or {}
    px, py, pz = p.get("x", 0), p.get("y", 0), p.get("z", 0)
    npcs = latest.get("npcs") or []

    awake_villains = [n for n in npcs if n.get("isVillain") and not n.get("knockedDown")]
    awake_villains.sort(key=lambda item: math.hypot(item["x"] - px, item["z"] - pz))
    bystanders = [n for n in npcs if not n.get("isVillain") and not n.get("knockedDown")]
    bystanders.sort(key=lambda item: math.hypot(item["x"] - px, item["z"] - pz))

    vil_lines = [
        f"- id={n.get('id')} name={n.get('name')} dist={math.hypot(n['x']-px, n['z']-pz):.1f}m "
        f"pos=({n['x']},{n['z']}) yaw={n.get('yaw')} state={n.get('state')} {'onNav' if n.get('onNavMesh') else 'OFF_NAV'}"
        for n in awake_villains[:12]
    ]
    bys_lines = [
        f"- {n.get('name')} dist={math.hypot(n['x']-px, n['z']-pz):.1f}m pos=({n['x']},{n['z']}) state={n.get('state')}"
        for n in bystanders[:5]
    ]

    pickups = latest.get("pickups") or []
    pick_prio = {"dropped_gun": 0, "unhidden_body": 1, "clothes": 2, "key": 3, "ammo_box": 4}
    pickups_sorted = sorted(pickups, key=lambda pk: (pick_prio.get(pk.get("kind", ""), 9), math.hypot(pk["x"] - px, pk["z"] - pz)))
    pick_lines = [
        f"- {pk.get('kind')} dist={math.hypot(pk['x']-px, pk['z']-pz):.1f}m pos=({pk['x']},{pk['z']})"
        for pk in pickups_sorted[:10]
    ]

    p3 = latest.get("probe3D") or {}
    cp = latest.get("camProbe") or {}
    tv = latest.get("targetVis") or {}
    st3 = p3.get("stuck3D")
    stuck_line = (
        f'STUCK_3D: blockedBy="{st3.get("blockedBy")}" layer={st3.get("layer")} kneeHit={st3.get("kneeHit")} '
        f'chestHit={st3.get("chestHit")} hitDy={st3.get("hitDy")} stepOffset={st3.get("stepOffset")}'
        if st3 else "无3D卡模"
    )
    hd = latest.get("hideoutDoor")
    hd_txt = f"({hd['x']}, {hd['z']}) 距 {math.hypot(hd['x']-px, hd['z']-pz):.1f}m" if hd else "尚未生成"
    rig_txt = (
        f"是 (QTE进度={latest.get('qteHits')}/{latest.get('qteReq')}, 看守盯着={latest.get('guardWatching')})"
        if latest.get("boundOnRig") else "否"
    )
    err_txt = (
        "\n".join(f"- [{e.get('type')}] {(e.get('message') or '')[:140]}" for e in recent_errors[-5:])
        if recent_errors else "  (无 C# 报错)"
    )
    mem_txt = "\n".join(memory[-8:]) if memory else "(刚开始，尚无历史动作)"

    state_block = (
        f"第 {step_idx} 步 Unity 实时状态：\n"
        f"- 场景: {latest.get('scene')} | 阶段: {latest.get('phase')} | 帧号: {latest.get('frameCount')} | FPS: {latest.get('fps')}\n"
        f"- 主角 3D: pos=({px}, {py}, {pz}) groundY={p3.get('groundY')} grounded={p3.get('isGrounded')} slope={p3.get('slopeAngle')}° "
        f"offMeshDist={p3.get('offMeshDist')}m pathStatus={p3.get('pathStatus')} | {stuck_line}\n"
        f"- 镜头/视线: camOccluded={cp.get('cameraOccluded')} occluder={cp.get('occluderName')} pitch={cp.get('camPitch')}° yaw={cp.get('camYaw')}° | "
        f"目标入镜={tv.get('inCameraView')} deltaY={tv.get('deltaY')}m 真实视线遮挡={tv.get('losBlockedBy')}\n"
        f"- 任务与战斗: 持枪={latest.get('weaponEquipped')} 枪掉落={latest.get('gunDropped')} 弹药={latest.get('ammo')} 钥匙={latest.get('keys')} "
        f"击败={latest.get('kills')}/{latest.get('outdoorQuota')} 未处理目标={latest.get('unhiddenBodies')} 全局警报={latest.get('orgAlerted')} "
        f"事件对峙={latest.get('hostageStandoff')} 区域解锁={latest.get('hideoutUnlocked')} 室内区域={latest.get('insideHideout')} 入口={hd_txt}\n"
        f"- 角色控制态: 演出锁定={latest.get('inHAct')} 恢复期={latest.get('inAfterglow')} 绑定交互点={rig_txt} "
        f"状态标签={latest.get('restraints')} 倒计时={latest.get('bombTimer')}s 通关={latest.get('missionVictory')}\n"
        f"- 可拾取/交互物:\n" + ("\n".join(pick_lines) if pick_lines else "  (无)") + "\n"
        f"- 存活目标反派 ({len(awake_villains)} 名):\n" + ("\n".join(vil_lines) if vil_lines else "  (无)") + "\n"
        f"- 附近路人 (最近 5 名):\n" + ("\n".join(bys_lines) if bys_lines else "  (无)") + "\n"
        f"- 最近 Unity/BepInEx 报错:\n{err_txt}\n"
        f"- 最近几步记忆:\n{mem_txt}\n"
    )

    emg_b = bridge.emg_base if bridge else "http://127.0.0.1:18899"
    cli_b = bridge.cli_base if bridge else "http://127.0.0.1:18998"
    dev_b = bridge.dev_base if bridge else "http://127.0.0.1:18420"
    cli_help = (
        f"当前实例可用 `cmd='cli'` 直调接口（严禁编造不存在的 flow step 名称！）：\n"
        f"- 进场动画/演出：{emg_b}/cinematic?cmd=intro | {emg_b}/cinematic?cmd=cyberpsycho | {emg_b}/cinematic?cmd=stop\n"
        f"- 自定义 UI/场景测试端点：{cli_b}/test-phone?open=1 | {cli_b}/test-options?open=1 | {cli_b}/status | {cli_b}/npcs | {cli_b}/ui | {dev_b}/inspect?name=...\n"
    )

    if mode == "verify" and bug_to_verify:
        return (
            f"【自动复测验收任务（严禁轻信开发自称，必须盲测核实）】\n"
            f"- 缺陷编号：{bug_to_verify.get('id')}\n"
            f"- 标题：{bug_to_verify.get('title')}\n"
            f"- 原场景/坐标：{bug_to_verify.get('scene', bug_to_verify.get('url', ''))} {bug_to_verify.get('coords', '')}\n"
            f"- 判定依据：{bug_to_verify.get('source', '')}\n"
            f"- 预期效果：{bug_to_verify.get('expected', '')}\n"
            f"- 修复前实际现象：{bug_to_verify.get('actual', '')}\n"
            f"- 开发方自称（未经证实，严禁直接复述当证据！）：{(fix_summary or '已完成修复')[:120]}\n\n"
            + cli_help + "\n"
            + state_block
            + "\n请实机操作复现该缺陷所在场景并给出核验结论（必须逐字引用本轮实际返回 JSON 中的字段与画面实况，若任何关键接口返回 ok=False 或 error，绝对不得判 fixed=true）。严格只输出一个完整 JSON 对象：\n"
            "{\n"
            '  "thought": "当前复测观察与判断（30字以内中文）",\n'
            '  "cmd": "moveto | aim_and_fire | equip_gun | drop_gun | hide_body | interact | unlock_restraint | qte_struggle | look | fire | duty | interrogation | hideout | flow | goto | cli | stop | wait",\n'
            '  "x": 0.0, "z": 0.0, "target": "", "pitch": 0.0, "scene": "", "stage": "", "spy": 0, "step": "", "cli_url": "",\n'
            '  "done": false,\n'
            '  "fixed": false,\n'
            '  "evidence": "仅当 done=true 时填写现场复测观察到的具体证据",\n'
            '  "remaining_issue": "若 done=true 且 fixed=false，写明未解决的原因"\n'
            "}"
        )

    return (
        f"本次探索目标：{goal}\n"
        f"已记录过的历史缺陷（禁止重复上报）：{json.dumps(known_titles[-25:], ensure_ascii=False)}\n\n"
        + state_block
        + "\n请作为自主涌现测试总监推理下一步动作，如实证发现真实缺陷请立刻在 `bug` 字段填报（未发现填 null）。严格只输出一个完整 JSON 对象：\n"
        "{\n"
        '  "thought": "你的中文思考与下一步测试意图（30字以内）",\n'
        '  "cmd": "moveto | aim_and_fire | equip_gun | drop_gun | hide_body | interact | unlock_restraint | qte_struggle | look | fire | duty | interrogation | hideout | flow | goto | cli | stop | wait",\n'
        '  "x": 0.0, "z": 0.0, "target": "NPC的id(仅aim_and_fire)", "pitch": 0.0, "scene": "park|home|downtown|subway|school", "stage": "start|choices|accept|decline", "spy": 0, "step": "", "cli_url": "",\n'
        '  "bug": null 或 {\n'
        '    "title": "简短中文缺陷标题",\n'
        '    "level": "严重缺陷 | 功能不一致 | 界面与文案",\n'
        '    "source": "判定依据（如：3D碰撞/NavMesh/战斗机制/视角规则/C#日志）",\n'
        '    "expected": "预期效果",\n'
        '    "actual": "现场实测到的具体异常现象与坐标/帧号",\n'
        '    "fix_idea": "面向 C# Mod 源码的具体修复建议"\n'
        "  }\n"
        "}"
    )


def execute_unity_action(
    bridge: UnityBridgeClient,
    decision: dict,
    recorder: UnityScreenRecorder | None = None,
    exec_timescale: float = 1.8,
) -> tuple[str, dict]:
    """Execute one structured Unity action and return (outcome_summary, replay_step_dict)."""
    act = str(decision.get("cmd") or "wait").strip().lower()
    bridge.timescale(min(3.0, exec_timescale * 1.4) if act == "wait" else exec_timescale)

    outcome = ""
    replay_step: dict[str, Any] = {"action": act}
    move_target: tuple[float, float] | None = None

    if act == "moveto":
        tx = float(decision.get("x", 0.0))
        tz = float(decision.get("z", 0.0))
        spd = float(decision.get("speed", 6.5))
        move_target = (tx, tz)
        replay_step.update({"x": round(tx, 2), "z": round(tz, 2), "speed": spd})
        res, _ = bridge.action("moveto", x=f"{tx:.2f}", z=f"{tz:.2f}", speed=f"{spd:.1f}")
        outcome = f"moveto({tx:.1f},{tz:.1f}) -> ok={bool(res and res.get('ok'))}"
    elif act == "aim_and_fire":
        tid = str(decision.get("target") or "")
        replay_step["target"] = tid
        res, _ = bridge.action("aim_and_fire", target=tid)
        outcome = f"aim_and_fire({tid}) -> hit={res.get('hitSuccess') if res else False}, ammo={res.get('ammoAfter') if res else '?'}"
    elif act == "fire":
        res, _ = bridge.action("fire")
        outcome = f"fire -> ok={res.get('ok') if res else False}, ammo={res.get('ammoAfter') if res else '?'}"
    elif act == "equip_gun":
        res, _ = bridge.action("equip_gun")
        outcome = f"equip_gun -> ok={res.get('ok') if res else False}, ammo={res.get('ammo') if res else '?'}"
    elif act == "unlock_restraint":
        res, _ = bridge.action("unlock_restraint")
        outcome = f"unlock_restraint -> {res}"
    elif act == "interact":
        res, _ = bridge.action("interact")
        outcome = f"interact -> {res}"
    elif act == "hide_body":
        res, _ = bridge.action("hide_body")
        outcome = f"hide_body -> {res}"
    elif act == "drop_gun":
        res, _ = bridge.action("drop_gun")
        outcome = f"drop_gun -> {res}"
    elif act == "qte_struggle":
        res, _ = bridge.action("qte_struggle")
        outcome = f"qte_struggle -> {res}"
    elif act == "look":
        pitch = float(decision.get("pitch", 0.0))
        yaw = decision.get("yaw")
        params: dict[str, Any] = {"pitch": f"{pitch:.1f}"}
        replay_step["pitch"] = round(pitch, 1)
        if yaw is not None and yaw != "":
            params["yaw"] = f"{float(yaw):.1f}"
            replay_step["yaw"] = round(float(yaw), 1)
        res, _ = bridge.action("look", **params)
        outcome = f"look({params}) -> ok={bool(res and res.get('ok'))}"
    elif act == "duty":
        on_v = str(decision.get("on", "1"))
        replay_step["on"] = on_v
        res, _ = bridge.action("duty", on=on_v)
        outcome = f"duty(on={on_v}) -> {res}"
    elif act == "interrogation":
        stage = str(decision.get("stage") or "start")
        replay_step["stage"] = stage
        res, _ = bridge.action("interrogation", stage=stage)
        outcome = f"interrogation({stage}) -> {res}"
    elif act == "hideout":
        spy = int(decision.get("spy", 0))
        replay_step["spy"] = spy
        res, _ = bridge.action("hideout", spy=spy)
        outcome = f"hideout(spy={spy}) -> {res}"
    elif act == "flow":
        st = str(decision.get("step") or "")
        replay_step["step"] = st
        res, _ = bridge.action("flow", step=st)
        outcome = f"flow({st}) -> {str(res)[:160]}"
    elif act == "select_dialogue":
        ch = str(decision.get("choice") or "accept")
        replay_step["choice"] = ch
        res, _ = bridge.action("select_dialogue", choice=ch)
        outcome = f"select_dialogue({ch}) -> {res}"
    elif act == "goto":
        sc = str(decision.get("scene") or "park")
        replay_step["scene"] = sc
        res, _ = bridge.goto_scene(sc)
        outcome = f"goto({sc}) -> {res}"
        time.sleep(2.0)
    elif act == "cli":
        cli_url = str(decision.get("cli_url") or "").strip()
        replay_step["cli_url"] = cli_url
        allowed = (bridge.emg_base + "/", bridge.cli_base + "/", bridge.dev_base + "/")
        if cli_url.startswith(allowed):
            res, err = try_json(cli_url, timeout=5.0)
            outcome = f"cli({cli_url}) -> {str(res or err)[:180]}"
        else:
            outcome = f"cli blocked (must target local bridge): {cli_url}"
    elif act in ("key", "key_press"):
        kname = str(decision.get("key") or "")
        mode = str(decision.get("mode") or "tap")
        hold = decision.get("hold")
        params: dict[str, Any] = {"key": kname, "mode": mode}
        if hold is not None and hold != "":
            params["hold"] = f"{float(hold):.2f}"
        replay_step.update(params)
        res, _ = bridge.action("key", **params)
        outcome = f"key({kname}, mode={mode}) -> {str(res)[:160]}"
    elif act in ("mouse_click", "click", "mouse_move", "ui_hit"):
        params = {}
        for k in ("x", "y", "px", "py", "origin", "button"):
            if decision.get(k) is not None and decision.get(k) != "":
                params[k] = str(decision[k])
        replay_step.update(params)
        res, _ = bridge.action(act, **params)
        outcome = f"{act}({params}) -> {str(res)[:200]}"
    elif act in ("type_text", "type"):
        params = {"text": str(decision.get("text") or "")}
        if decision.get("clear"):
            params["clear"] = "1"
        if decision.get("submit"):
            params["submit"] = "1"
        replay_step.update(params)
        res, _ = bridge.action("type_text", **params)
        outcome = f"type_text({params.get('text','')[:24]}) -> {str(res)[:180]}"
    elif act == "stop":
        bridge.action("stop")
        outcome = "stop"
    else:
        replay_step["action"] = "wait"
        replay_step["seconds"] = float(decision.get("seconds", 2.0))
        outcome = "wait"

    # Event-driven wait so movements travel realistically and telemetry updates on video
    if act == "moveto" and move_target is not None:
        t0 = time.time()
        tx, tz = move_target
        arrived = False
        rem_dist = -1.0
        while time.time() - t0 < 4.5:
            time.sleep(0.25)
            snap = bridge.trace_tail(1)
            cur = snap[-1] if snap else None
            if cur:
                if recorder:
                    recorder.update_telemetry(cur)
                cp = cur.get("player")
                if cp:
                    rem_dist = math.hypot(cp["x"] - tx, cp["z"] - tz)
                    if rem_dist <= 2.2:
                        arrived = True
                        break
                    if cur.get("inHAct"):
                        break
                    if (cur.get("probe3D") or {}).get("stuck3D"):
                        break
                    if time.time() - t0 >= 0.6:
                        near_v = [
                            math.hypot(n["x"] - cp["x"], n["z"] - cp["z"])
                            for n in (cur.get("npcs") or [])
                            if n.get("isVillain") and not n.get("knockedDown")
                        ]
                        if near_v and min(near_v) <= 4.8:
                            break
        bridge.action("stop")
        if rem_dist >= 0:
            outcome = (
                f"moveto({tx:.1f},{tz:.1f}) -> arrived={arrived}, remaining={rem_dist:.1f}m"
                + ("" if arrived else " (单步4.5s行进分段暂停，如需继续请再次moveto，非到达异常)")
            )
    elif act == "wait":
        wait_s = min(5.0, float(decision.get("seconds", 2.5)))
        t0 = time.time()
        while time.time() - t0 < wait_s:
            time.sleep(0.30)
            snap = bridge.trace_tail(1)
            cur = snap[-1] if snap else None
            if cur:
                if recorder:
                    recorder.update_telemetry(cur)
                if not cur.get("inHAct") and time.time() - t0 >= 1.2:
                    break
    else:
        time.sleep(0.65)
        snap = bridge.trace_tail(1)
        if snap and recorder:
            recorder.update_telemetry(snap[-1])

    return outcome, replay_step


# ---------------------------------------------------------------------------
# Game Launch Helper
# ---------------------------------------------------------------------------

def _is_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _pick_free_port(preferred: int) -> int:
    if not _is_port_in_use(preferred):
        return preferred
    for p in range(preferred + 1, preferred + 50):
        if not _is_port_in_use(p):
            return p
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def find_pid_by_port(port: int) -> int | None:
    """Find PID listening on 127.0.0.1:<port> on Windows so --attach can capture its HWND."""
    if os.name != "nt":
        return None
    try:
        out = subprocess.check_output(
            ["netstat", "-ano", "-p", "TCP"],
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ).decode("utf-8", errors="ignore")
        needle = f"127.0.0.1:{port}"
        for ln in out.splitlines():
            if needle in ln and "LISTENING" in ln.upper():
                parts = ln.split()
                if parts and parts[-1].isdigit():
                    return int(parts[-1])
    except Exception:
        pass
    return None


def launch_unity_game(args, trace_path: Path) -> subprocess.Popen | None:
    if args.attach:
        print(f"[Unity] Attach mode enabled: connecting to existing game on ports {args.emergent_port}/{args.dev_port}/{args.cli_port}", flush=True)
        return None
    exe = Path(args.exe)
    if not exe.exists():
        raise FileNotFoundError(f"Unity 可执行文件不存在: {exe}")

    # Avoid colliding with any already-running Unity bridge instance
    args.emergent_port = _pick_free_port(args.emergent_port)
    args.dev_port = _pick_free_port(args.dev_port)
    args.cli_port = _pick_free_port(args.cli_port)

    cmd = [
        str(exe),
        "--dev-lite",
        "--dev-mute",
        f"--dev-timescale={args.timescale}",
        f"--dev-port={args.dev_port}",
        f"--emergent-port={args.emergent_port}",
        f"--cli-port={args.cli_port}",
        f"--emergent-trace-out={trace_path}",
        "-screen-width", str(args.width),
        "-screen-height", str(args.height),
        "-screen-fullscreen", "0",
    ]
    si = None
    prev_hwnd = 0
    if os.name == "nt" and args.headless:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 4  # SW_SHOWNOACTIVATE: renders in background without stealing focus
        try:
            prev_hwnd = ctypes.windll.user32.GetForegroundWindow()
        except Exception:
            prev_hwnd = 0
    print(f"[Unity] Launching {exe.name} ({args.width}x{args.height}, {args.timescale}x, ports={args.emergent_port}/{args.dev_port}/{args.cli_port}, bg={args.headless})...", flush=True)
    proc = subprocess.Popen(cmd, cwd=str(exe.parent), startupinfo=si)
    if os.name == "nt" and args.headless:
        def _demote_no_focus(pid: int, restore_hwnd: int):
            import time as _t
            u32 = ctypes.windll.user32
            GWL_EXSTYLE = -20
            WS_EX_NOACTIVATE = 0x08000000
            HWND_BOTTOM = 1
            SWP_NOSIZE = 0x0001
            SWP_NOMOVE = 0x0002
            SWP_NOACTIVATE = 0x0010
            WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            deadline = _t.time() + 18.0
            applied = False
            while _t.time() < deadline:
                found = []
                def _cb(hwnd, _lp):
                    p = ctypes.c_ulong(0)
                    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
                    if p.value == pid and u32.IsWindowVisible(hwnd):
                        found.append(hwnd)
                    return True
                try:
                    u32.EnumWindows(WNDENUMPROC(_cb), 0)
                    for hw in found:
                        ex = u32.GetWindowLongW(hw, GWL_EXSTYLE)
                        if not (ex & WS_EX_NOACTIVATE):
                            u32.SetWindowLongW(hw, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE)
                        u32.SetWindowPos(hw, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
                        if restore_hwnd and u32.GetForegroundWindow() == hw:
                            u32.SetForegroundWindow(restore_hwnd)
                        applied = True
                except Exception:
                    pass
                _t.sleep(0.15 if not applied else 0.5)
        import threading as _threading
        _threading.Thread(target=_demote_no_focus, args=(proc.pid, prev_hwnd), daemon=True).start()
    return proc


def stop_unity_game(proc: subprocess.Popen | None):
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Explore Mode
# ---------------------------------------------------------------------------

UNITY_EXPLORE_SYSTEM_PROMPT = """你是一个正在真机试玩 Unity 3D 游戏并主动挑刺的「自主涌现测试总监」。
你每一步都会看到真实的 3D 游戏引擎遥测（坐标/地形坡度/NavMesh/3D卡模探测/相机遮挡/目标视线/NPC状态/任务进度/C#运行报错）以及实时游戏画面（若开启视觉）。
你的任务不是机械走过场，而是真实游玩同时积极挖掘真实缺陷：
1. 玩法与规则：按游戏真实规则推进（移动/战斗/潜行/交互/切换场景/菜单测试等），严禁只发 wait 或原地打转。
   - 若处于剧情/演出锁定态（inHAct=True），等待其自然结束再继续交互。
   - 若处于 QTE 交互态（boundOnRig=True），在安全时机调用 qte_struggle 推进。
   - 靠近可交互物或道具（3.5m 内）时使用 interact；靠近待处理目标（3m 内）时执行对应上下文动作。
2. 真实缺陷挖掘重点：
   - 3D 物理卡模（stuck3D）、角色掉出地面/脱离 NavMesh、镜头被墙壁/建筑遮挡（cameraOccluded）
   - 战斗命中异常（近距离无遮挡连续打不中）、穿墙攻击、AI 发呆卡死
   - 状态机不同步（如计数达标但区域未解锁、状态残留、任务目标与实景不符）
   - 视觉/UI 缺陷（截图核验：文字重叠截断、黑屏/紫屏缺失材质、穿模、UI 弹窗错位、重复 Canvas）
   - 任何 Unity / BepInEx C# 异常报错
3. 严禁编造缺陷！只有当遥测、日志或截图确实印证了异常时，才在 `bug` 字段填报，并给出面向 C# 源码的明确修复建议。
严格只输出一个合法 JSON 对象，不要输出任何额外说明文字。"""


def run_explore(args):
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    gkey = _game_key(args.exe)
    mem_file = SKILL_ROOT / "memory" / f"unity_{gkey}_bugs.json"
    bug_memory = load_json(mem_file)
    bugs_store = load_json(BUGS_STORE)

    safe_model = re.sub(r"[^a-zA-Z0-9._-]", "_", args.model or "llm")
    slot_suffix = f"-s{args.slot_id}" if getattr(args, "slot_id", 0) else f"-p{os.getpid()}"
    out_dir = SKILL_ROOT / "runs" / f"{ts}{slot_suffix}-unity-{safe_model}"
    video_dir = out_dir / "video"
    video_dir.mkdir(parents=True, exist_ok=True)
    trace_path = out_dir / "emergent_trace.jsonl"
    video_path = video_dir / "unity-explore.mp4"

    bridge = UnityBridgeClient(args.emergent_port, args.dev_port, args.cli_port)
    recorder = UnityScreenRecorder(
        video_path=video_path,
        dev_base=bridge.dev_base,
        out_width=max(960, args.width),
        out_height=max(540, args.height),
        fps=args.video_fps,
        show_minimap=True,
    )

    bugs_added: list[dict] = []
    captured_errors: list[dict] = []
    recorded_steps: list[dict] = []
    memory_lines: list[str] = []
    crashed = False
    proc: subprocess.Popen | None = None

    slot_tag = f"[槽位{args.slot_id}] " if getattr(args, "slot_id", 0) else ""
    print(f"=== {slot_tag}Unity Emergent QA Explore | model={args.model} | exe={Path(args.exe).name} | duration={args.duration_minutes}m ===", flush=True)

    def record_bug(
        title: str,
        level: str,
        source: str,
        expected: str,
        actual: str,
        fix_idea: str,
        latest_sample: dict | None = None,
    ) -> dict | None:
        cur_scene = (latest_sample or {}).get("scene") or args.scene or "unknown"
        cur_phase = (latest_sample or {}).get("phase") or ""
        pl = (latest_sample or {}).get("player") or {}
        coords = f"({pl.get('x', 0)}, {pl.get('y', 0)}, {pl.get('z', 0)})" if pl else ""
        dup = is_duplicate_bug(title, actual, cur_scene, bug_memory + bugs_added)
        if dup:
            print(f"  [dedup] Skipped duplicate '{title}' (matches '{dup}')", flush=True)
            return None

        recorder.set_hud(
            badge="🚨 Unity 抓到缺陷",
            badge_color="#dc2626",
            title=title,
            thought="",
            source=source,
            expected=expected,
            actual=actual,
            fix_idea=fix_idea,
            bug_highlight=True,
        )
        bridge.note(f"BUG: {title[:60]}")
        # Hold diagnosis card visibly in the video for 2.4s and capture annotated PNG
        time.sleep(0.5)
        shot_path = out_dir / f"bug_{len(bugs_added)+1:02d}.png"
        try:
            recorder.save_annotated_screenshot(shot_path)
        except Exception:
            shot_path = None
        time.sleep(1.9)

        bug_id = f"BUG-{datetime.now().strftime('%m%d%H%M%S')}-{len(bugs_added)+1}"
        entry_label = f"unity://{gkey}/{cur_scene}" + (f" ({cur_phase})" if cur_phase else "")
        rec = {
            "id": bug_id,
            "target_type": "unity",
            "title": title,
            "level": level or "功能不一致",
            "url": entry_label,
            "scene": cur_scene,
            "phase": cur_phase,
            "coords": coords,
            "exe_path": str(args.exe),
            "trace_path": str(trace_path),
            "source": source or "Unity 运行时与玩法规范",
            "expected": expected,
            "actual": actual,
            "fix_idea": fix_idea,
            "screenshot": str(shot_path) if shot_path else "",
            "status": "OPEN",
            "round": 0,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "history": [f"由 Unity 自主涌现引擎 ({args.model}) 真机探索发现"],
        }
        bugs_added.append(rec)
        bug_memory.append({"title": title, "actual": actual, "scene": cur_scene, "url": entry_label})
        bugs_store.insert(0, rec)
        save_json(mem_file, bug_memory[-200:])
        save_json(BUGS_STORE, bugs_store[:200])
        print(f"  [BUG RECORDED] {bug_id}: {title}", flush=True)

        if args.auto_dispatch_url:
            try:
                dreq = urllib.request.Request(
                    args.auto_dispatch_url,
                    data=json.dumps({
                        "id": bug_id,
                        "fixer": args.fixer,
                        "repo_dir": args.repo_dir,
                        "model": args.model,
                        "exe": str(args.exe),
                        "scene": cur_scene,
                        "width": args.width,
                        "height": args.height,
                        "timescale": args.timescale,
                    }, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    method="POST",
                )
                with urllib.request.urlopen(dreq, timeout=8) as dr:
                    print(f"  [AutoLoop] Dispatched {bug_id} -> {args.fixer}: {dr.read().decode('utf-8', errors='replace')}", flush=True)
            except Exception as de:
                print(f"  [AutoLoop] Dispatch warning: {de}", flush=True)
        return rec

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
        recorder.set_hud("Unity 启动中", "#7c3aed", f"正在启动 {Path(args.exe).name}", f"目标：{args.goal}")
        recorder.start()

        ok, err_msg = bridge.wait_ready(proc, timeout_sec=70.0)
        if not ok:
            crashed = True
            record_bug(
                title="Unity 游戏启动失败或桥接超时",
                level="严重缺陷",
                source="进程启动与 EmergentTestBridge /health 探测",
                expected="游戏在 70 秒内成功启动并就绪 18899 遥测接口",
                actual=err_msg,
                fix_idea="检查 BepInEx/LogOutput.log 确认插件加载或初始化异常",
            )
            return

        time.sleep(1.2)
        if args.scene:
            recorder.set_hud("🗺 切换测试场景", "#2563eb", f"正在进入场景：{args.scene}", "等待场景加载与角色初始化...")
            bridge.goto_scene(args.scene)
            recorded_steps.append({"action": "goto", "scene": args.scene, "desc": f"进入测试场景 {args.scene}"})
            for _ in range(35):
                h, _ = bridge.health()
                if h and h.get("scene") and h.get("scene") != "MY_TITLE":
                    break
                time.sleep(0.8)
            time.sleep(2.5)

        bridge.logs(clear=True)
        if args.enable_duty:
            bridge.action("duty", on="1")
            recorded_steps.append({"action": "duty", "on": "1", "desc": "开启女警执勤模式"})
            time.sleep(0.5)

        deadline = (time.time() + args.duration_minutes * 60.0) if args.duration_minutes > 0 else None
        max_steps = 999 if args.duration_minutes > 0 else max(1, args.max_steps)

        last_frame = -1
        last_frame_t = time.time()
        stuck_streak = 0
        cam_occ_streak = 0

        for step in range(1, max_steps + 1):
            if deadline is not None and time.time() >= deadline:
                print(f"[Unity] Time budget ({args.duration_minutes:g}m) reached.", flush=True)
                break

            # Layer 1A: Process Crash
            if proc is not None and proc.poll() is not None:
                crashed = True
                record_bug(
                    title=f"Unity 进程运行中异常崩溃退出 (code={proc.returncode})",
                    level="严重缺陷",
                    source="Layer 1 进程存活监控",
                    expected="游戏在自主探索过程中保持稳定不闪退",
                    actual=f"第 {step} 步检测到目标 Unity 游戏进程异常退出，返回码 {proc.returncode}",
                    fix_idea="排查 UnityPlayer / BepInEx 崩溃日志与近期修改的 IL2CPP 补丁逻辑",
                )
                break

            # Layer 2: Frame Freeze Monitor
            h, _ = bridge.health()
            if h:
                fc = int(h.get("frameCount", -1))
                if fc != last_frame:
                    last_frame = fc
                    last_frame_t = time.time()
                elif float(h.get("timeScale", 1.0)) > 0.01 and (time.time() - last_frame_t) > 4.5:
                    record_bug(
                        title=f"Unity 主线程卡死停帧 (frame={fc})",
                        level="严重缺陷",
                        source="Layer 2 主线程帧率心跳监控",
                        expected="Time.frameCount 持续递增无死锁",
                        actual=f"在场景 {h.get('scene')} 帧号停滞在 {fc} 超过 4.5 秒",
                        fix_idea="检查主线程死循环、同步锁阻塞或 NavMesh/Raycast 无限迭代",
                        latest_sample={"scene": h.get("scene"), "phase": h.get("phase")},
                    )
                    break

            # Layer 1B: Real Unity / BepInEx C# Exception Catcher
            logs_data, _ = bridge.logs(clear=True)
            if logs_data and int(logs_data.get("count", 0)) > 0:
                for e in logs_data.get("logs", []):
                    captured_errors.append(e)
                    msg = (e.get("message") or "").strip()
                    etype = e.get("type") or "Error"
                    if any(k in (etype + " " + msg) for k in ("Exception", "NullReference", "MissingMethod", "MissingReference", "Fatal")):
                        recorder.update_telemetry(None, captured_errors)
                        short_msg = msg.splitlines()[0][:72]
                        record_bug(
                            title=f"Unity C# 运行时异常：{short_msg[:36]}",
                            level="严重缺陷",
                            source="Layer 1 Unity/BepInEx 异常日志捕获",
                            expected="游戏运行期间无未捕获的 C# Exception / Fatal 报错",
                            actual=f"[{etype}] {msg[:240]}",
                            fix_idea="根据报错栈定位对应 ModSource C# 模块并补充空值/生命周期校验",
                            latest_sample={"scene": (h or {}).get("scene", args.scene), "phase": (h or {}).get("phase", "")},
                        )

            tail = bridge.trace_tail(2)
            latest = tail[-1] if tail else None
            if not latest or not latest.get("player"):
                time.sleep(0.8)
                continue
            recorder.update_telemetry(latest, captured_errors)

            # Layer 3: Automatic 3D Physics / Camera Anomaly Promotion
            p3 = latest.get("probe3D") or {}
            cp = latest.get("camProbe") or {}
            if p3.get("stuck3D"):
                stuck_streak += 1
                if stuck_streak >= 3:
                    st3 = p3["stuck3D"]
                    record_bug(
                        title=f"主角 3D 寻路/碰撞卡模：{st3.get('blockedBy')}",
                        level="功能不一致",
                        source="Layer 3 3D 八向碰撞雷达探针 (probe3D.stuck3D)",
                        expected="主角沿 NavMesh 移动时应绕过或平滑跨过地形障碍",
                        actual=f"在坐标 ({latest['player']['x']}, {latest['player']['z']}) 连续 3 步被 {st3.get('blockedBy')} (layer={st3.get('layer')}, hitDy={st3.get('hitDy')}) 卡死",
                        fix_idea="检查该碰撞体是否缺少 NavMeshObstacle 雕刻或需调优 CharacterController.stepOffset / 绕障策略",
                        latest_sample=latest,
                    )
                    stuck_streak = 0
            else:
                stuck_streak = 0

            if cp.get("cameraOccluded"):
                cam_occ_streak += 1
                if cam_occ_streak >= 4:
                    record_bug(
                        title=f"主镜头穿模被物体遮挡：{cp.get('occluderName')}",
                        level="界面与文案",
                        source="Layer 3 相机视线遮挡探针 (camProbe.cameraOccluded)",
                        expected="第三人称/第一人称镜头与主角头部之间无遮挡",
                        actual=f"镜头连续被 {cp.get('occluderName')} 遮挡 (camDist={cp.get('camDist')}, pitch={cp.get('camPitch')}°)",
                        fix_idea="检查相机防穿墙碰撞层掩码或室内/狭窄区域镜头拉近逻辑",
                        latest_sample=latest,
                    )
                    cam_occ_streak = 0
            else:
                cam_occ_streak = 0

            # Pause Unity timeScale=0 while LLM thinks
            bridge.timescale(0.0)
            rem_txt = ""
            if deadline is not None:
                rem = max(0, int(deadline - time.time()))
                rem_txt = f" · 剩 {rem // 60:02d}:{rem % 60:02d}"
            recorder.set_hud(f"🧠 AI 实时思考 #{step}{rem_txt}", "#7c3aed", "正在观察 3D 状态与画面并规划下一步...", "")

            img_b64 = None
            if args.vision:
                raw_im = recorder.capture_clean_frame()
                if raw_im is not None:
                    img_b64 = _encode_pil_jpeg_b64(raw_im, max_w=768)

            known_titles = [b.get("title", "") for b in (bug_memory + bugs_added)]
            user_prompt = build_state_prompt(
                latest=latest,
                memory=memory_lines,
                step_idx=step,
                goal=args.goal,
                known_titles=known_titles,
                recent_errors=captured_errors,
                mode="explore",
                bridge=bridge,
            )

            decision = None
            try:
                print(f"  [Step {step:02d}] Querying {args.model} (vision={bool(img_b64)})...", flush=True)
                raw_resp = call_llm(
                    UNITY_EXPLORE_SYSTEM_PROMPT,
                    user_prompt,
                    args.api_base,
                    args.api_key,
                    args.model,
                    image_b64=img_b64,
                    max_tokens=900,
                )
                decision = extract_json_obj(raw_resp)
            except Exception as ex:
                print(f"  [Step {step:02d}] LLM call error: {ex}", flush=True)
                bridge.timescale(args.timescale)
                time.sleep(1.2)
                continue

            if not decision:
                print(f"  [Step {step}] LLM returned unparseable JSON, retrying next step.", flush=True)
                bridge.timescale(args.timescale)
                time.sleep(0.6)
                continue

            thought = str(decision.get("thought") or "").strip()
            if thought:
                bridge.note(f"AI: {thought}")
                recorder.set_hud(f"🎸 AI 自主探索 #{step}{rem_txt}", "#2563eb", f"动作：{decision.get('cmd', 'wait')}", thought)

            # Handle LLM-reported bug!
            bug_obj = decision.get("bug")
            if isinstance(bug_obj, dict) and bug_obj.get("title"):
                record_bug(
                    title=str(bug_obj.get("title")),
                    level=str(bug_obj.get("level") or "功能不一致"),
                    source=str(bug_obj.get("source") or "LLM 真机探索核实"),
                    expected=str(bug_obj.get("expected") or ""),
                    actual=str(bug_obj.get("actual") or ""),
                    fix_idea=str(bug_obj.get("fix_idea") or ""),
                    latest_sample=latest,
                )
            elif decision.get("anomaly") and str(decision.get("anomaly")).lower() not in ("null", "none", "无", ""):
                anom_s = str(decision["anomaly"]).strip()
                record_bug(
                    title=anom_s[:42],
                    level="功能不一致",
                    source="LLM 自主试玩异常观测",
                    expected="符合玩法与 3D 物理交互预期",
                    actual=anom_s,
                    fix_idea="请结合对应帧的 emergent_trace.jsonl 与 C# 模块排查",
                    latest_sample=latest,
                )

            outcome, r_step = execute_unity_action(bridge, decision, recorder=recorder, exec_timescale=args.timescale)
            r_step["thought"] = thought
            recorded_steps.append(r_step)
            memory_lines.append(f"Step {step}: thought='{thought}' | {outcome}")
            print(f"  [{step:02d}] {thought} -> {outcome}", flush=True)

            # Refresh last frame clock after unpausing
            h_after, _ = bridge.health()
            if h_after:
                last_frame = int(h_after.get("frameCount", last_frame))
                last_frame_t = time.time()

    except Exception as exc:
        crashed = True
        print(f"Unity explore error: {type(exc).__name__}: {exc}", flush=True)
    finally:
        if args.attach and not trace_path.exists():
            try:
                tail_all = bridge.trace_tail(400)
                if tail_all:
                    trace_path.write_text(
                        "\n".join(json.dumps(x, ensure_ascii=False) for x in tail_all) + "\n",
                        encoding="utf-8",
                    )
            except Exception:
                pass
        # Restore normal timescale when detaching from an existing running game
        if args.attach:
            try:
                bridge.timescale(1.0)
            except Exception:
                pass
        vid_info = recorder.stop()
        stop_unity_game(proc)
        print(f"[Unity] Video saved: {vid_info}", flush=True)

    # Export 0-token replay case!
    if recorded_steps:
        case_file = SKILL_ROOT / "cases" / f"unity-emergent-{ts}{slot_suffix}.json"
        case_data = {
            "name": f"Unity 自主探索录制 ({Path(args.exe).stem} · {ts})",
            "target_type": "unity",
            "exe": str(args.exe),
            "scene": args.scene,
            "width": args.width,
            "height": args.height,
            "timescale": args.timescale,
            "emergent_port": args.emergent_port,
            "dev_port": args.dev_port,
            "cli_port": args.cli_port,
            "steps": recorded_steps,
            "bugs_discovered": [{"id": b["id"], "title": b["title"]} for b in bugs_added],
        }
        save_json(case_file, case_data)
        print(f"[Unity] Exported 0-token replay case -> {case_file.name}", flush=True)

    if crashed and not bugs_added and not vid_info.get("exists"):
        shutil.rmtree(video_dir, ignore_errors=True)
    else:
        prune_videos()

    report = {
        "case": f"🎮 {slot_tag}Unity 自主涌现 ({Path(args.exe).stem} · {args.model})",
        "target_type": "unity",
        "exe": str(args.exe),
        "scene": args.scene,
        "bugs_added": bugs_added,
        "results": [{"step": i + 1, "title": b["title"], "status": "BUG_REPRODUCED"} for i, b in enumerate(bugs_added)],
        "csharp_errors_count": len(captured_errors),
        "steps_executed": len(recorded_steps),
    }
    save_json(out_dir / "report.json", report)
    print(f"=== Unity Explore Done | bugs={len(bugs_added)} | steps={len(recorded_steps)} | out={out_dir.name} ===", flush=True)


# ---------------------------------------------------------------------------
# Auto-Verify Mode (--mode verify)
# ---------------------------------------------------------------------------

UNITY_VERIFY_SYSTEM_PROMPT = """你是一位严谨的 Unity 游戏缺陷自动验收测试官。
你的唯一任务是进入缺陷所在场景，实机复现并验证该缺陷是否已经彻底修复：
1. 必须执行真实游戏操作（优先使用提示词中列出的当前槽位真实 `cli` 接口或游戏动作）去触发原缺陷路径，不得未操作就直接判通过。
2. **严禁幻觉与编造**：如果上一步操作返回 `ok=False` 或 `error`，绝对禁止宣称「已成功执行/已修复」！必须换用正确的 `cli` 接口重测，或诚实输出 `done=true, fixed=false`。
3. 若出现任何新的 C# 异常报错、崩溃、或原异常再次复现，必须立刻设置 `done=true, fixed=false` 并写明现场证据。
4. 若经过实机操作且接口/遥测/画面确实印证缺陷已彻底消失且无副作用，设置 `done=true, fixed=true` 并引用具体实测数据。
严格只输出一个合法 JSON 对象。"""


def run_verify(args):
    items = load_json(BUGS_STORE)
    bug = next((x for x in items if x.get("id") == args.bug_id), None)
    if not bug:
        print(f"Bug not found: {args.bug_id}", flush=True)
        sys.exit(2)

    if bug.get("exe_path") and not args.exe_override:
        args.exe = bug["exe_path"]
    target_scene = args.scene or bug.get("scene") or "park"
    # Map Unity scene names (e.g. MY_PARK) back to cli /goto shortcut if needed
    scene_shortcut_map = {
        "my_park": "park",
        "my_home": "home",
        "my_downtown": "downtown",
        "my_subway": "subway",
        "my_school": "school",
        "my_cinema": "cinema",
        "my_lovehotel": "lovehotel",
    }
    goto_key = scene_shortcut_map.get(target_scene.lower(), target_scene.lower())

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    slot_suffix = f"-s{args.slot_id}" if getattr(args, "slot_id", 0) else f"-p{os.getpid()}"
    out_dir = SKILL_ROOT / "runs" / f"{ts}{slot_suffix}-unity-verify-{args.bug_id}"
    video_dir = out_dir / "video"
    video_dir.mkdir(parents=True, exist_ok=True)
    trace_path = out_dir / "emergent_trace.jsonl"
    video_path = video_dir / "unity-verify.mp4"

    bridge = UnityBridgeClient(args.emergent_port, args.dev_port, args.cli_port)
    recorder = UnityScreenRecorder(
        video_path=video_path,
        dev_base=bridge.dev_base,
        out_width=max(960, args.width),
        out_height=max(540, args.height),
        fps=args.video_fps,
        show_minimap=True,
    )

    fixed, evidence, remaining = False, "未完成复测", ""
    captured_errors: list[dict] = []
    memory_lines: list[str] = []
    proc: subprocess.Popen | None = None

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
        recorder.set_hud(
            badge=f"Unity 自动验收 {bug['id']}",
            badge_color="#2563eb",
            title=bug.get("title", ""),
            thought=f"修复说明：{args.fix_summary or '已完成修复'}（正在启动实机复测）",
            expected=bug.get("expected", ""),
        )
        recorder.start()

        ok, err_msg = bridge.wait_ready(proc, timeout_sec=70.0)
        if not ok:
            fixed, evidence, remaining = False, f"复测启动失败：{err_msg}", "游戏未能正常启动或加载修复后的 DLL"
        else:
            time.sleep(1.2)
            if goto_key and goto_key != "my_title":
                bridge.goto_scene(goto_key)
                for _ in range(35):
                    h, _ = bridge.health()
                    if h and h.get("scene") and h.get("scene") != "MY_TITLE":
                        break
                    time.sleep(0.8)
                time.sleep(2.5)
            bridge.logs(clear=True)
            if args.enable_duty:
                bridge.action("duty", on="1")
                time.sleep(0.5)

            verify_steps = min(10, max(4, args.max_steps))
            verify_deadline = time.time() + 140.0
            decided = False
            action_outcomes: list[dict[str, Any]] = []
            for step in range(1, verify_steps + 1):
                if time.time() >= verify_deadline:
                    print(f"  [Verify] Reached 140s verify timeout at step {step}.", flush=True)
                    break
                if proc is not None and proc.poll() is not None:
                    fixed, evidence, remaining = False, f"复测第 {step} 步游戏闪退 (code={proc.returncode})", "修复后仍导致进程崩溃"
                    decided = True
                    break

                logs_data, _ = bridge.logs(clear=True)
                if logs_data and int(logs_data.get("count", 0)) > 0:
                    for e in logs_data.get("logs", []):
                        captured_errors.append(e)
                        msg = (e.get("message") or "")
                        if any(k in ((e.get("type") or "") + " " + msg) for k in ("Exception", "NullReference", "MissingMethod", "Fatal")):
                            recorder.update_telemetry(None, captured_errors)
                            fixed = False
                            evidence = f"复测期间再次捕获 C# 异常：{msg[:200]}"
                            remaining = msg[:200]
                            decided = True
                            break
                if decided:
                    break

                tail = bridge.trace_tail(2)
                latest = tail[-1] if tail else None
                if not latest or not latest.get("player"):
                    time.sleep(0.8)
                    continue
                recorder.update_telemetry(latest, captured_errors)

                bridge.timescale(0.0)
                img_b64 = None
                if args.vision:
                    raw_im = recorder.capture_clean_frame()
                    if raw_im is not None:
                        img_b64 = _encode_pil_jpeg_b64(raw_im, max_w=768)

                user_prompt = build_state_prompt(
                    latest=latest,
                    memory=memory_lines,
                    step_idx=step,
                    goal=f"复测验证缺陷 {bug['id']}",
                    known_titles=[],
                    recent_errors=captured_errors,
                    mode="verify",
                    bug_to_verify=bug,
                    fix_summary=args.fix_summary,
                    bridge=bridge,
                )
                try:
                    print(f"  [Verify {step:02d}] Querying {args.model} (vision={bool(img_b64)})...", flush=True)
                    raw_resp = call_llm(
                        UNITY_VERIFY_SYSTEM_PROMPT,
                        user_prompt,
                        args.api_base,
                        args.api_key,
                        args.model,
                        image_b64=img_b64,
                        max_tokens=700,
                        temperature=0.15,
                    )
                    decision = extract_json_obj(raw_resp)
                except Exception as ex:
                    print(f"  [Verify {step:02d}] LLM error: {ex}", flush=True)
                    bridge.timescale(args.timescale)
                    time.sleep(1.0)
                    continue

                if not decision:
                    bridge.timescale(args.timescale)
                    time.sleep(0.6)
                    continue

                thought = str(decision.get("thought") or "").strip()
                if thought:
                    bridge.note(f"Verify: {thought}")
                    recorder.set_hud(
                        badge=f"🔍 自动验收 {bug['id']} #{step}",
                        badge_color="#2563eb",
                        title=bug.get("title", ""),
                        thought=thought,
                        expected=bug.get("expected", ""),
                    )

                if decision.get("done"):
                    cand_fixed = bool(decision.get("fixed"))
                    cand_ev = str(decision.get("evidence") or thought or "已完成复测")
                    cand_rem = str(decision.get("remaining_issue") or "")

                    # Programmatic Anti-Hallucination Hard Gate!
                    if cand_fixed:
                        if not action_outcomes:
                            print(f"  [HardGate] Blocked premature FIXED on step {step} with 0 executed actions!", flush=True)
                            memory_lines.append(f"Verify Step {step} [HARD_GATE_REJECT]: 尚未执行任何实机验证动作，禁止直接判 fixed=true！请先调用真实动作/cli 接口实测。")
                            bridge.timescale(args.timescale)
                            continue
                        ok_actions = [a for a in action_outcomes if a["ok"]]
                        last_act = action_outcomes[-1]
                        if not ok_actions or (last_act["cmd"] in ("flow", "cli", "interrogation", "hideout", "interact", "equip_gun", "aim_and_fire") and not last_act["ok"]):
                            err_trace = last_act["outcome"][:160]
                            print(f"  [HardGate] Overrode hallucinated FIXED -> STILL_BROKEN! Last action failed: {err_trace}", flush=True)
                            fixed = False
                            evidence = f"程序硬校验拦截幻觉：模型试图宣称通过，但实机关键动作返回失败 ({err_trace})。"
                            remaining = f"实机验证未通过：{err_trace}（模型原幻觉理由已丢弃）"
                            decided = True
                            break

                    fixed = cand_fixed
                    evidence = cand_ev
                    remaining = cand_rem
                    decided = True
                    break

                outcome, _ = execute_unity_action(bridge, decision, recorder=recorder, exec_timescale=args.timescale)
                out_low = outcome.lower()
                act_ok = ("'ok': true" in out_low) or ("ok=true" in out_low) or ("arrived=true" in out_low) or ("hit=true" in out_low) or ("\"ok\": true" in out_low)
                if ("'ok': false" in out_low) or ("ok=false" in out_low) or ("\"ok\": false" in out_low) or ("error" in out_low) or ("cli blocked" in out_low):
                    act_ok = False
                action_outcomes.append({"step": step, "cmd": str(decision.get("cmd") or "").lower(), "ok": act_ok, "outcome": outcome})
                memory_lines.append(f"Verify Step {step}: thought='{thought}' | {outcome}")
                print(f"  [Verify {step:02d}] {thought} -> {outcome} [ok={act_ok}]", flush=True)

            if not decided:
                any_ok = any(a["ok"] for a in action_outcomes)
                any_fail = any(not a["ok"] for a in action_outcomes)
                fixed = (len(captured_errors) == 0) and any_ok and not any_fail
                evidence = (
                    f"完成 {len(memory_lines)} 步实机复测，所有实测动作返回成功且无 C# 异常。"
                    if fixed
                    else f"复测达到步数/时间上限且存在失败动作或未完成实证（失败动作数={sum(1 for a in action_outcomes if not a['ok'])}，C#报错={len(captured_errors)}）。"
                )
                if not fixed:
                    remaining = "未能通过实机硬校验，自动打回重查"

        # Burn final verdict banner & capture verify_result.png
        recorder.set_hud(
            badge=f"{'✅ 验收通过' if fixed else '❌ 验收打回'} {bug['id']}",
            badge_color="#16a34a" if fixed else "#dc2626",
            title=bug.get("title", ""),
            thought=evidence[:200],
            actual=remaining[:180] if not fixed else "",
            bug_highlight=not fixed,
        )
        time.sleep(0.6)
        recorder.save_annotated_screenshot(out_dir / "verify_result.png")
        time.sleep(2.0)

        print(f"VERDICT={'FIXED' if fixed else 'STILL_BROKEN'} | EVIDENCE={evidence}", flush=True)
        if args.callback_url:
            req = urllib.request.Request(
                args.callback_url,
                data=json.dumps({"fixed": fixed, "evidence": evidence, "remaining_issue": remaining}, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                print("CALLBACK_RESP:", r.read().decode("utf-8", errors="replace"), flush=True)
    finally:
        recorder.stop()
        stop_unity_game(proc)

    prune_videos()
    report = {
        "case": f"{'✅ Unity验收通过' if fixed else '❌ Unity验收打回'} {bug['id']} · {bug.get('title', '')[:26]}",
        "target_type": "unity",
        "bug_id": bug["id"],
        "fixed": fixed,
        "evidence": evidence,
        "remaining_issue": remaining,
        "results": [{"step": 1, "title": bug.get("title", ""), "status": "PASS" if fixed else "FAIL"}],
    }
    save_json(out_dir / "report.json", report)


def main():
    ap = argparse.ArgumentParser(description="Unity Autonomous Emergent QA Explorer & Verifier")
    ap.add_argument("--mode", choices=["explore", "verify"], default="explore")
    ap.add_argument("--exe", default=os.environ.get("UNITY_QA_EXE", DEFAULT_UNITY_EXE))
    ap.add_argument("--exe-override", action="store_true", help="Force --exe instead of bug's recorded exe_path in verify mode")
    ap.add_argument("--attach", action="store_true", help="Attach to an already running Unity instance")
    ap.add_argument("--scene", default="")
    ap.add_argument("--enable-duty", dest="enable_duty", action="store_true", default=False)
    ap.add_argument("--no-duty", dest="enable_duty", action="store_false")
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--timescale", type=float, default=1.5)
    ap.add_argument("--video-fps", type=int, default=10)
    ap.add_argument("--emergent-port", type=int, default=18899)
    ap.add_argument("--dev-port", type=int, default=18420)
    ap.add_argument("--cli-port", type=int, default=18998)
    ap.add_argument("--slot-id", type=int, default=0, help="Sandbox slot index for multi-window runs")

    ap.add_argument("--api-base", default=os.environ.get("QA_API_BASE") or os.environ.get("OPENAI_BASE_URL") or "")
    ap.add_argument("--api-key", default=os.environ.get("QA_API_KEY") or os.environ.get("OPENAI_API_KEY") or "")
    ap.add_argument("--model", default=os.environ.get("QA_MODEL") or os.environ.get("EMERGENT_LLM_MODEL") or "gpt-4o-mini")
    ap.add_argument("--goal", default="按游戏真实玩法规则深度探索，排查 3D 卡模、镜头遮挡、UI 重叠截断、状态机同步与 C# 运行异常")
    ap.add_argument("--max-steps", type=int, default=50)
    ap.add_argument("--duration-minutes", type=float, default=0.0)
    ap.add_argument("--headless", action="store_true", help="Launch Unity window without stealing OS focus (SW_SHOWNOACTIVATE)")
    ap.add_argument("--vision", action="store_true", help="Attach live game screenshots to LLM vision input")

    ap.add_argument("--bug-id", default="")
    ap.add_argument("--fix-summary", default="")
    ap.add_argument("--callback-url", default="")
    ap.add_argument("--auto-dispatch-url", default="")
    ap.add_argument("--fixer", default="dsh")
    ap.add_argument("--repo-dir", default="")
    args = ap.parse_args()

    if args.mode == "explore":
        run_explore(args)
    else:
        run_verify(args)


if __name__ == "__main__":
    main()
