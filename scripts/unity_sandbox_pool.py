#!/usr/bin/env python3
"""
Lightweight Multi-Window Unity Sandbox Slot Pool (unity_sandbox_pool.py)

Enables running multiple concurrent Unity game windows simultaneously on one machine
without duplicating multi-GB game data or colliding on BepInEx logs/cache/ports:
  - Uses NTFS Directory Junctions (mklink /J) to share heavy read-only dirs
    (*_Data, dotnet, BepInEx/core, interop, unity-libs, config, voice/asset packs).
  - Uses NTFS Hardlinks (os.link) for top-level executables/DLLs (~0 MB extra disk!).
  - Gives each slot (slot_1, slot_2, slot_3, ...) its OWN isolated:
      * BepInEx/LogOutput.log & ErrorLog.log
      * BepInEx/cache/ (prevents concurrent IL2CPP chainloader cache lock races)
      * BepInEx/plugins/*.dll (auto-synced from master game dir before every launch!)
      * Non-overlapping HTTP bridge ports:
          slot_k -> emergent=18910+k, dev=18430+k, cli=19010+k
  - Thread-safe acquire/release pool with live slot telemetry for dashboard.py.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any


def _is_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.25)
        return s.connect_ex(("127.0.0.1", port)) != 0


def _pick_free_port(preferred: int, reserved: set[int]) -> int:
    for p in range(preferred, preferred + 80):
        if p not in reserved and _is_port_free(p):
            return p
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_junction(link_path: Path, target_path: Path):
    if link_path.exists() or link_path.is_symlink():
        return
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if res.returncode != 0:
            raise RuntimeError(f"mklink /J failed for {link_path} -> {target_path}: {res.stderr.decode(errors='ignore')}")
    else:
        os.symlink(target_path, link_path, target_is_directory=True)


def _hardlink_or_copy(src: Path, dst: Path):
    if dst.exists():
        try:
            if dst.stat().st_size == src.stat().st_size and int(dst.stat().st_mtime) == int(src.stat().st_mtime):
                return
        except OSError:
            pass
        try:
            dst.unlink()
        except OSError:
            # Hot-swap rename if locked
            dst.rename(dst.with_name(f"{dst.name}.old_{datetime.now().strftime('%H%M%S')}"))
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _copy_if_newer(src: Path, dst: Path) -> bool:
    """Copy a plugin DLL if missing or newer/different size; hot-swap rename if locked."""
    if dst.exists():
        try:
            s_st, d_st = src.stat(), dst.stat()
            if s_st.st_size == d_st.st_size and abs(s_st.st_mtime - d_st.st_mtime) < 1.0:
                return False
        except OSError:
            pass
        try:
            dst.unlink()
        except OSError:
            try:
                dst.rename(dst.with_name(f"{dst.name}.old_{datetime.now().strftime('%H%M%S')}"))
            except OSError:
                return False
    shutil.copy2(src, dst)
    return True


def resolve_master_game_dir(exe_path: str | Path) -> tuple[Path, str]:
    """Given either master exe or an existing junctioned sandbox exe, resolve the true master game dir."""
    exe = Path(exe_path)
    game_dir = exe.parent
    exe_name = exe.name
    stem = exe.stem
    data_dir = game_dir / f"{stem}_Data"
    try:
        if data_dir.exists():
            resolved_data = data_dir.resolve()
            if resolved_data.parent != game_dir and (resolved_data.parent / exe_name).exists():
                return resolved_data.parent, exe_name
    except OSError:
        pass
    return game_dir, exe_name


def provision_sandbox_slot(source_exe: str | Path, slot_index: int, slots_root: Path | None = None) -> dict[str, Any]:
    """Create or sync a lightweight junctioned Unity sandbox slot and return slot metadata."""
    source_exe_p = Path(source_exe)
    master_dir, exe_name = resolve_master_game_dir(source_exe_p)
    source_dir = source_exe_p.parent

    if slots_root is None:
        slots_root = master_dir.parent / f"{source_exe_p.stem.lower()}_qa_slots"
    slot_dir = slots_root / f"slot_{slot_index}"
    slot_dir.mkdir(parents=True, exist_ok=True)

    # 1. Junction heavy top-level read-only folders (*_Data, dotnet, D3D12, MonoBleedingEdge)
    heavy_dirs = [f"{source_exe_p.stem}_Data", "dotnet", "D3D12", "MonoBleedingEdge"]
    for dname in heavy_dirs:
        src_d = master_dir / dname
        if src_d.exists() and src_d.is_dir():
            _make_junction(slot_dir / dname, src_d)

    # 2. Hardlink (or copy) top-level runtime binaries & doorstop configs
    top_exts = {".exe", ".dll", ".ini", ".txt"}
    for item in master_dir.iterdir():
        if not item.is_file():
            continue
        if item.name == ".doorstop_version" or item.suffix.lower() in top_exts:
            if item.name.endswith(".old") or ".old_" in item.name:
                continue
            _hardlink_or_copy(item, slot_dir / item.name)

    # 3. Provision BepInEx with isolated logs/cache/plugins and junctioned shared read-only folders
    src_bep = master_dir / "BepInEx"
    dst_bep = slot_dir / "BepInEx"
    synced_dlls = 0
    if src_bep.exists() and src_bep.is_dir():
        dst_bep.mkdir(parents=True, exist_ok=True)
        for shared_sub in ("core", "interop", "unity-libs", "config"):
            sd = src_bep / shared_sub
            if sd.exists() and sd.is_dir():
                _make_junction(dst_bep / shared_sub, sd)

        # Isolated cache per slot so concurrent BepInEx boots never race on cache file locks
        dst_cache = dst_bep / "cache"
        src_cache = src_bep / "cache"
        if not dst_cache.exists():
            if src_cache.exists() and src_cache.is_dir():
                try:
                    shutil.copytree(src_cache, dst_cache)
                except Exception:
                    dst_cache.mkdir(parents=True, exist_ok=True)
            else:
                dst_cache.mkdir(parents=True, exist_ok=True)

        # Isolated patchers
        dst_patchers = dst_bep / "patchers"
        src_patchers = src_bep / "patchers"
        if not dst_patchers.exists():
            if src_patchers.exists() and src_patchers.is_dir():
                try:
                    shutil.copytree(src_patchers, dst_patchers)
                except Exception:
                    dst_patchers.mkdir(parents=True, exist_ok=True)
            else:
                dst_patchers.mkdir(parents=True, exist_ok=True)

        # Isolated plugins: junction asset subdirectories, sync latest *.dll from BOTH master & source_dir
        dst_plugins = dst_bep / "plugins"
        dst_plugins.mkdir(parents=True, exist_ok=True)
        src_plugins = src_bep / "plugins"
        alt_plugins = source_dir / "BepInEx" / "plugins" if source_dir != master_dir else None

        if src_plugins.exists():
            for p in src_plugins.iterdir():
                if p.is_dir():
                    _make_junction(dst_plugins / p.name, p)

        # Gather freshest version of each *.dll across master and source sandbox
        dll_map: dict[str, Path] = {}
        for plg_dir in [src_plugins, alt_plugins]:
            if not plg_dir or not plg_dir.exists():
                continue
            for f in plg_dir.glob("*.dll"):
                if ".old" in f.name.lower():
                    continue
                prev = dll_map.get(f.name.lower())
                if prev is None or f.stat().st_mtime > prev.stat().st_mtime:
                    dll_map[f.name.lower()] = f

        for _, dll_src in dll_map.items():
            if _copy_if_newer(dll_src, dst_plugins / dll_src.name):
                synced_dlls += 1

    return {
        "slot_index": slot_index,
        "slot_dir": str(slot_dir),
        "exe_path": str(slot_dir / exe_name),
        "master_dir": str(master_dir),
        "synced_dlls": synced_dlls,
        "synced_at": datetime.now().strftime("%H:%M:%S"),
    }


class UnitySandboxPool:
    """Thread-safe pool of N concurrent Unity game sandbox slots with dedicated port triplets."""

    def __init__(self, max_slots: int = 3):
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._max_slots = max(1, min(6, int(max_slots)))
        self._slots: dict[int, dict[str, Any]] = {}
        self._init_slots(self._max_slots)

    def _init_slots(self, count: int):
        for i in range(1, count + 1):
            if i not in self._slots:
                self._slots[i] = {
                    "id": i,
                    "busy": False,
                    "job_id": "",
                    "label": "",
                    "exe_path": "",
                    "slot_dir": "",
                    "emergent_port": 18910 + i,
                    "dev_port": 18430 + i,
                    "cli_port": 19010 + i,
                    "synced_at": "",
                    "acquired_at": "",
                }

    def set_max_slots(self, count: int) -> int:
        count = max(1, min(6, int(count)))
        with self._cond:
            self._max_slots = count
            self._init_slots(count)
            self._cond.notify_all()
            return self._max_slots

    def list_slots(self) -> dict[str, Any]:
        with self._lock:
            out = [dict(self._slots[i]) for i in range(1, self._max_slots + 1)]
            return {
                "max_slots": self._max_slots,
                "busy_count": sum(1 for s in out if s["busy"]),
                "free_count": sum(1 for s in out if not s["busy"]),
                "slots": out,
            }

    def sync_all_idle_slots(self, source_exe: str) -> list[dict[str, Any]]:
        """Pre-provision and sync latest DLLs into all currently idle slots."""
        res = []
        with self._lock:
            idle_ids = [i for i in range(1, self._max_slots + 1) if not self._slots[i]["busy"]]
        for sid in idle_ids:
            info = provision_sandbox_slot(source_exe, sid)
            with self._lock:
                if sid in self._slots and not self._slots[sid]["busy"]:
                    self._slots[sid]["exe_path"] = info["exe_path"]
                    self._slots[sid]["slot_dir"] = info["slot_dir"]
                    self._slots[sid]["synced_at"] = info["synced_at"]
            res.append(info)
        return res

    def acquire(self, source_exe: str, label: str = "", job_id: str = "", timeout: float = 600.0) -> dict[str, Any] | None:
        """Acquire a free sandbox slot (blocking until one frees up), sync DLLs, and assign free ports."""
        deadline = time.time() + timeout
        chosen_id: int | None = None
        reserved_ports: set[int] = set()

        with self._cond:
            while chosen_id is None:
                for i in range(1, self._max_slots + 1):
                    if not self._slots[i]["busy"]:
                        chosen_id = i
                        break
                if chosen_id is None:
                    rem = deadline - time.time()
                    if rem <= 0:
                        return None
                    self._cond.wait(timeout=min(2.0, rem))

            # Collect ports currently held by other busy slots
            for sid, s in self._slots.items():
                if s["busy"]:
                    reserved_ports.update([s["emergent_port"], s["dev_port"], s["cli_port"]])

            emg_p = _pick_free_port(18910 + chosen_id, reserved_ports)
            reserved_ports.add(emg_p)
            dev_p = _pick_free_port(18430 + chosen_id, reserved_ports)
            reserved_ports.add(dev_p)
            cli_p = _pick_free_port(19010 + chosen_id, reserved_ports)

            slot = self._slots[chosen_id]
            slot["busy"] = True
            slot["label"] = label
            slot["job_id"] = job_id
            slot["emergent_port"] = emg_p
            slot["dev_port"] = dev_p
            slot["cli_port"] = cli_p
            slot["acquired_at"] = datetime.now().strftime("%H:%M:%S")

        # Provision / sync DLLs outside lock so other threads don't stall
        try:
            info = provision_sandbox_slot(source_exe, chosen_id)
            with self._lock:
                slot = self._slots[chosen_id]
                slot["exe_path"] = info["exe_path"]
                slot["slot_dir"] = info["slot_dir"]
                slot["synced_at"] = info["synced_at"]
                return dict(slot)
        except Exception:
            self.release(chosen_id)
            raise

    def release(self, slot_id: int):
        with self._cond:
            if slot_id in self._slots:
                self._slots[slot_id]["busy"] = False
                self._slots[slot_id]["job_id"] = ""
                self._slots[slot_id]["label"] = ""
                self._slots[slot_id]["acquired_at"] = ""
            self._cond.notify_all()


if __name__ == "__main__":
    import argparse, json
    ap = argparse.ArgumentParser(description="Provision lightweight Unity sandbox slots")
    ap.add_argument("--exe", default=os.environ.get("QUESTPOOL_UNITY_EXE", ""))
    ap.add_argument("--slots", type=int, default=2)
    args = ap.parse_args()
    out = [provision_sandbox_slot(args.exe, i) for i in range(1, args.slots + 1)]
    print(json.dumps(out, ensure_ascii=False, indent=2))
