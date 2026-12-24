---
name: questpool-unity
description: >-
  QuestPool (Unity) — Vision-Verified QA Bounty Pool. Self-contained Unity game QA closed loop
  (Scout 50-step Deep Raid with H.264 .mp4 HUD recording & real screenshot inspection ->
  QuestPool atomic bounty claim -> Hunter C# fix & build -> Skeptical Inquisitor blind
  verification with --evidence-shot freeze-frame pinning & up to 3 bounce-back rounds) using
  lightweight NTFS-junction multi-slot sandboxes.
---

# QuestPool (Unity) — Vision-Verified QA Bounty Pool

> **全程录屏留证 · 原生视觉审图 · 独立盲测验货 · 假修一键驳回重做**

Runs the complete **Scout (Explore & Record) → QuestPool (Bounty Board) → Hunter (Fix C# & Build) → Inquisitor (Independent Blind Verify / Reject)** loop inside a single AI Agent session using **3 isolated roles**, native high-res vision (`read_file` on live PNG screenshots), exact `--evidence-shot` freeze-frame pinning, and lightweight NTFS-junction multi-slot sandboxes.

## Configuration (Environment Variables)

Set these in `.env` or your shell before running:
- `QUESTPOOL_ENGINE_DIR`: Path to your cloned `questpool-unity` repository (default: auto-resolved two levels above `skill/questpool-unity/`).
- `QUESTPOOL_UNITY_EXE`: Path to your target Unity game executable (e.g. `D:\MyUnityGame\MyGame.exe`).
- `QUESTPOOL_REPO_DIR`: Path to your Unity / Mod C# source Git repository.
- Dashboard URL: `http://127.0.0.1:39900`

## Ironclad Anti-Hallucination & Evidence Rules

1. **Eye-Witness Proof Required**: ALWAYS inspect actual PNG screenshots via `read_file` before filing a bounty (`solo_ctl.py bug`) or pronouncing a fix verified (`solo_ctl.py verify`).
2. **Exact Evidence-Frame Pinning (`--evidence-shot`)**: ALWAYS pass `--evidence-shot "<exact_png_path>"` when calling `solo_ctl.py bug` or `solo_ctl.py verify`. The recorder composites the red diagnosis card / green verdict card directly onto THAT verified frame and freezes it into the `.mp4` — completely eliminating timing drift!
3. **Skeptical Blind Verification (Guilty Until Visually Proven Fixed)**:
   - Default assumption for the Inquisitor is **`fixed=false`**.
   - ALWAYS launch the Inquisitor in a **fresh subagent** (never let the Hunter grade its own patch).
   - Compare the **original `bug_XX.png`** and the **new live screenshot** side-by-side pixel-by-pixel.
   - NEVER pass a visual/3D geometry/UI layout ticket just because an HTTP API returned `ok=true` or looked "slightly better" — if clipping, misalignment, overlap, or truncation remains, return `--fixed false` to bounce it back!
4. **Never Invent Bridge Endpoints or C# Filenames**: Inspect [references/bridge_protocol.md](./references/bridge_protocol.md) and your actual `Source/` tree.
5. **Mandatory RPT Ticket Board Submission (NEVER Report Only in Chat)**:
   - Whenever running RPT-Unity QA (whether discovering a bug OR verifying a user-requested feature/fix), you **MUST** submit a formal ticket onto the RPT-Unity board (`solo_ctl.py bug` or `POST http://127.0.0.1:39900/api/bugs`) and record the independent verification result via `solo_ctl.py verify --bug-id <ID> --fixed <true|false> --evidence-shot <fresh_post_ticket_png>` so the user can inspect every ticket card, before/after evidence screenshot, verdict freeze-frame, and `.mp4` directly on the RPT-Unity Dashboard (`http://127.0.0.1:39900`).
   - **NEVER** bypass the RPT board by only pasting results in chat — if it isn't on the RPT board, it doesn't count as done! Keep chat replies concise and index the exact ticket IDs (`BUG-...`) + Dashboard link.
6. **Zero-Focus-Steal In-Engine Virtual Input**:
   - NEVER call Windows OS focus/input APIs (`SetForegroundWindow`, `SendInput`, `SetCursorPos`, `mouse_event`, `keybd_event`).
   - ALWAYS drive background Unity slots via `unity_solo.py` (`--headless` default True + `WS_EX_NOACTIVATE`/`HWND_BOTTOM`) and in-engine virtual KB/mouse actions (`key`, `mouse_click`, `mouse_move`, `ui_hit`, `type_text`).

---

## 4-Stage QuestPool Closed-Loop SOP

### Stage 0: Boot QuestPool Dashboard & Sync Sandbox Slots

```powershell
py -3 "<SKILL_DIR>\scripts\solo_ctl.py" ensure-dashboard --exe "$env:QUESTPOOL_UNITY_EXE"
```

This ensures `http://127.0.0.1:39900` is alive and syncs the latest compiled game/mod binaries (`*.dll`) into all idle NTFS-junction sandbox slots (`slot_1..slot_N`).

---

### Stage 1: Role 1 — Scout (Deep Raid Explorer & Video Recorder)

Spawn an isolated subagent (`Role: "QuestPool Scout"`) assigned to Slot 1 (`--port 39892 --slot 1`):

1. Start `unity_solo.py` as a background daemon (`1920x1080` full-HD default so text & UI layout match real desktop screens):
   ```powershell
   py -3 "<ENGINE_DIR>\scripts\unity_solo.py" --port 39892 --slot 1 --name scout-r1 --exe "$env:QUESTPOOL_UNITY_EXE" --width 1920 --height 1080 --timescale 1.2
   ```
   Wait until `solo_ctl.py wait-solo --port 39892` returns `"ok": true`.

2. Choose exploration depth preset:
   - **Deep Raid (50 steps, recommended default)**: Sweep core gameplay + simultaneous multi-HUD / state overlap stress + interactive menus/dialogs + **Repeat Map Re-Entry (`SceneA -> SceneB -> SceneA`)** + failure/edge branches.
   - **Quick Smoke (10–15 steps)**: Targeted regression check after a small change.
   - **Unattended Boss Hunt (`/goal`)**: Repeat 50-step Deep Raid rounds until 2 consecutive rounds find **0 new real bugs**.

3. On every step:
   - Call `solo_ctl.py state --port 39892 --pause` or `solo_ctl.py act --port 39892 ...`
   - Open the returned PNG screenshot with `read_file` and verify both pixels and `new_errors == []`.
   - When a 100% real defect is confirmed, post a bounty into QuestPool:
     ```powershell
     py -3 "<SKILL_DIR>\scripts\solo_ctl.py" bug --port 39892 --title "..." --expected "..." --actual "..." --fix-idea "..." --evidence-shot "<exact_png_path>"
     ```
4. Always finalize cleanly with `solo_ctl.py finish --port 39892` (encodes H.264 `.mp4`, exports 0-Token replay JSON, stops Unity cleanly).

### Repeat Map Re-Entry Protocol
Inside a single continuous `.mp4` session, cycle scenes via `goto` (`SceneA -> SceneB -> SceneA`), inspect screenshots after every load, and check for duplicate Canvases, stale ghost markers, stuck overlays, or `MissingReferenceException`.

---

### Stage 2: Role 2 — Hunter (Atomic Bounty Claim & C# Fix)

Process tickets serially per repository to avoid Git/DLL collisions. Spawn a subagent (`Role: "QuestPool Hunter"`):

1. Claim the next open bounty atomically:
   ```powershell
   py -3 "<SKILL_DIR>\scripts\solo_ctl.py" claim --repo "$env:QUESTPOOL_REPO_DIR" --worker questpool-hunter
   ```
2. Inspect the ticket's `screenshot` via `read_file` and check `trace_path` (`emergent_trace.jsonl`).
   - If duplicate/invalid, dismiss via `solo_ctl.py dismiss --bug-id <ID> --status DUPLICATE --reason "..."`.
3. Create a Git fix branch, patch the C# source, build with `0 errors`, deploy binaries, commit cleanly, and sync all idle sandbox slots:
   ```powershell
   py -3 "<SKILL_DIR>\scripts\solo_ctl.py" sync-slots --exe "$env:QUESTPOOL_UNITY_EXE"
   ```

---

### Stage 3: Role 3 — Inquisitor (Independent Blind Verifier & Reject Gate)

Spawn a **brand-new** subagent (`Role: "QuestPool Inquisitor"`) on Slot 2 (`--port 39893 --slot 2`) — pass ONLY the original ticket metadata & screenshot, NOT the Hunter's internal reasoning:

1. Start `unity_solo.py --port 39893 --slot 2 --name verify-<BUG_ID> --width 1920 --height 1080 ...`.
2. Actively reproduce the exact defect scenario and inspect both the **original `bug_XX.png`** and the **new live screenshot** via `read_file`.
3. Render a strict verdict pinned to your exact inspected PNG:
   ```powershell
   py -3 "<SKILL_DIR>\scripts\solo_ctl.py" verify --port 39893 --bug-id <BUG_ID> --title "<title>" --fixed <true|false> --evidence-shot "<exact_inspected_png>" --evidence "<pixel-level proof>" --remaining "<remaining defect if false>"
   ```
   - `fixed=true`: Burns green verdict card onto the exact evidence PNG + `.mp4` and marks the bounty **`FIXED`**.
   - `fixed=false`: Burns red rejection card and bounces the bounty back to **`STILL_BROKEN`** for the next repair round!
4. Finalize cleanly with `solo_ctl.py finish --port 39893`.

---

### Stage 4: Termination Conditions

- **Per-Round Scout Stop**: Reached step budget (default **50 steps Deep Raid**) OR target test matrix completed OR hard crash/freeze caught.
- **Per-Ticket Bounce-Back Stop**: Verified `FIXED`, dismissed as `DUPLICATE`/`DISMISSED`, or reached **`MAX_FIX_ROUNDS = 3`** (stops automatic oscillation and preserves all 3 rounds of `.mp4` + screenshot evidence for human review).
- **Human Reject Override**: Any `FIXED` ticket can also be rejected in 1 click on the Dashboard (`❌ 误判打回`), immediately returning it to `STILL_BROKEN`.
