# QuestPool Unity HTTP Bridge Protocol

To plug any Unity game (native Dev build or BepInEx/MelonLoader mod) into **QuestPool (Unity)**, expose a lightweight local HTTP bridge (or adapt `unity_agent.py` to your custom endpoints) supporting isolated per-slot ports via environment variables:

## Multi-Slot Port Isolation (`unity_sandbox_pool.py`)

When QuestPool launches sandbox slot `k` (`slot_1`, `slot_2`, `slot_3`...), it automatically injects environment variables so multiple game instances run in parallel with zero port collisions:
- `EMERGENT_BRIDGE_PORT` (default `18899`, slot `k` -> `18910 + k`)
- `MOD_DEV_BRIDGE_PORT` (default `18420`, slot `k` -> `18430 + k`)
- `GAME_CLI_BRIDGE_PORT` (default `18998`, slot `k` -> `19010 + k`)

## Recommended Endpoints

### 1. Emergent Telemetry & Control Bridge (`EMERGENT_BRIDGE_PORT`)
- `GET /health` -> `{"ok": true, "scene": "...", "fps": 60.0}`
- `GET /trace/tail?n=20` -> JSONL / JSON array of recent frames:
  ```json
  {
    "scene": "MainScene",
    "phase": "gameplay",
    "frameCount": 1200,
    "fps": 72.5,
    "player": {"x": 1.2, "y": 0.0, "z": -8.4, "yaw": 45.0},
    "player3d": {"groundY": 0.0, "isGrounded": true, "slopeAngle": 1.2, "offMeshDist": 0.0, "pathStatus": "PathComplete"},
    "cameraProbe": {"cameraOccluded": false, "occluderName": "", "camPitch": 10.0, "camYaw": 45.0},
    "npcs": [{"name": "NPC_01", "x": 5.0, "z": -4.0, "isVillain": true, "knockedDown": false}],
    "errors": []
  }
  ```
- `GET /errors?since=<n>` -> Runtime C# / Unity exception log entries
- `GET /act?cmd=<action>&...` -> Gameplay commands (`moveto`, `interact`, `wait`, `goto`, `look`, `aim_and_fire`, `flow`, etc.)
- `GET /timescale?v=1.5` -> Adjust `Time.timeScale` (use `v=0` to pause while visually inspecting screenshots)
- `GET /note?text=...` -> Optional in-game annotation note

### 2. Dev / Screenshot Fallback Bridge (`MOD_DEV_BRIDGE_PORT`)
- `GET /screenshot?path=<abs_png_path>` -> Captures a clean PNG from Unity's `ScreenCapture.CaptureScreenshot` (automatic fallback whenever Windows `PrintWindow` returns a black DirectX/Vulkan frame!)
- `GET /inspect?name=<GameObjectName>` -> Optional live Unity hierarchy & Canvas audit

### 3. Scene / UI CLI Bridge (`GAME_CLI_BRIDGE_PORT`)
- `GET /goto?scene=<name>` -> Jump between scenes (used by the **Repeat Map Re-Entry Protocol**)
- `GET /status`, `GET /npcs`, `GET /ui` -> Structured scene / NPC / Canvas dumps
- Custom test hooks (e.g. `/test-dialog`, `/test-menu?open=1`, etc.) callable via `solo_ctl.py act --cmd cli --cli-url ...`
