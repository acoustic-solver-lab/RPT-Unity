#!/usr/bin/env python3
"""
Unity Game Screen Recorder & Chinese QA HUD Compositor (unity_recorder.py)

Captures real Unity game window frames on Windows (even in background/unfocused mode!)
with automatic multi-backend fallback:
  1. Win32 PrintWindow(..., PW_RENDERFULLCONTENT=2) via ctypes (captures D3D/Unity HWND directly)
  2. PIL.ImageGrab on the window client rect (when foreground & PrintWindow returns blank)
  3. ModDevBridge HTTP /screenshot (in-engine Texture2D.ReadPixels via OnGUI, 100% real Unity render)

Composites on top of every recorded frame:
  - Top live Chinese HUD bar (badge, title, AI thought, telemetry status line)
  - 4-line Red Diagnosis Card (判定依据 / 预期效果 / 实际现象 / 改进建议) when a bug is flagged
  - Right-side Mini Unity/BepInEx C# Error Panel when runtime errors are captured
  - Bottom-right 2D Tactical Mini-Radar inset (player, villains, bystanders, fireLine)
  - Encodes continuously to browser-playable H.264 .mp4 (faststart) via imageio-ffmpeg / ffmpeg.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import io
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageGrab


# ---------------------------------------------------------------------------
# Win32 HWND Lookup & PrintWindow Capture (Windows only, graceful fallback)
# ---------------------------------------------------------------------------

if os.name == "nt":
    _user32 = ctypes.windll.user32
    _gdi32 = ctypes.windll.gdi32
    try:
        # Ensure physical pixel coordinates match GetWindowRect / PrintWindow
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            _user32.SetProcessDPIAware()
        except Exception:
            pass

    PW_CLIENTONLY = 0x00000001
    PW_RENDERFULLCONTENT = 0x00000002
    DIB_RGB_COLORS = 0
    BI_RGB = 0

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", _BITMAPINFOHEADER),
            ("bmiColors", wintypes.DWORD * 3),
        ]

    class _POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    _EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def find_hwnd_for_pid(pid: int) -> int | None:
    """Find the main visible top-level window handle (HWND) belonging to `pid`."""
    if os.name != "nt" or not pid:
        return None
    matches: list[tuple[int, int]] = []

    def _cb(hwnd, _lparam):
        if not _user32.IsWindowVisible(hwnd):
            return True
        if _user32.IsIconic(hwnd):
            return True
        wpid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
        if wpid.value != pid:
            return True
        rect = wintypes.RECT()
        if not _user32.GetClientRect(hwnd, ctypes.byref(rect)):
            return True
        area = (rect.right - rect.left) * (rect.bottom - rect.top)
        if area >= 64 * 64:
            matches.append((area, int(hwnd)))
        return True

    _user32.EnumWindows(_EnumWindowsProc(_cb), 0)
    if not matches:
        return None
    matches.sort(reverse=True)
    return matches[0][1]


def capture_hwnd_printwindow(hwnd: int) -> Image.Image | None:
    """Capture a Win32 window client area using PrintWindow(PW_RENDERFULLCONTENT)."""
    if os.name != "nt" or not hwnd:
        return None
    if not _user32.IsWindow(hwnd) or _user32.IsIconic(hwnd):
        return None

    rect = wintypes.RECT()
    if not _user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w < 32 or h < 32:
        return None

    hwnd_dc = _user32.GetDC(hwnd)
    if not hwnd_dc:
        return None
    mem_dc = _gdi32.CreateCompatibleDC(hwnd_dc)
    bmp = _gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
    old_obj = _gdi32.SelectObject(mem_dc, bmp)
    try:
        ok = _user32.PrintWindow(hwnd, mem_dc, PW_CLIENTONLY | PW_RENDERFULLCONTENT)
        if not ok:
            ok = _user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT)
        if not ok:
            return None

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        buf = ctypes.create_string_buffer(w * h * 4)
        lines = _gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
        if lines == 0:
            return None
        img = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()
        return img
    finally:
        _gdi32.SelectObject(mem_dc, old_obj)
        _gdi32.DeleteObject(bmp)
        _gdi32.DeleteDC(mem_dc)
        _user32.ReleaseDC(hwnd, hwnd_dc)


def capture_hwnd_imagegrab(hwnd: int) -> Image.Image | None:
    """Fallback capture via PIL.ImageGrab on the window's client screen rectangle."""
    if os.name != "nt" or not hwnd:
        return None
    if not _user32.IsWindow(hwnd) or _user32.IsIconic(hwnd):
        return None
    rect = wintypes.RECT()
    if not _user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w < 32 or h < 32:
        return None
    pt = _POINT(0, 0)
    if not _user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    try:
        return ImageGrab.grab(bbox=(pt.x, pt.y, pt.x + w, pt.y + h)).convert("RGB")
    except Exception:
        return None


def capture_via_devbridge(dev_base: str, tmp_png: Path, timeout: float = 2.5) -> Image.Image | None:
    """Fallback capture via ModDevBridge's in-engine OnGUI Texture2D.ReadPixels /screenshot."""
    if not dev_base:
        return None
    try:
        url = f"{dev_base.rstrip('/')}/screenshot?out={urllib.parse.quote(str(tmp_png))}"
        with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as r:
            r.read()
        if tmp_png.exists() and tmp_png.stat().st_size > 200:
            with Image.open(tmp_png) as im:
                return im.convert("RGB").copy()
    except Exception:
        pass
    return None


def _is_frame_blank(img: Image.Image) -> bool:
    """Detect completely black/empty frames (e.g. D3D exclusive surface that failed PrintWindow)."""
    small = img.resize((64, 36))
    arr = np.asarray(small, dtype=np.uint8)
    return float(arr.mean()) < 1.8 and float(arr.std()) < 1.2


# ---------------------------------------------------------------------------
# Font & Text Drawing Helpers (Chinese Microsoft YaHei support)
# ---------------------------------------------------------------------------

def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = []
    if bold:
        candidates.extend([
            r"C:\Windows\Fonts\msyhbd.ttc",
            r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\simhei.ttf",
        ])
    else:
        candidates.extend([
            r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\simhei.ttf",
            r"C:\Windows\Fonts\arial.ttf",
        ])
    for fp in candidates:
        if os.path.exists(fp):
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int, max_lines: int = 2) -> list[str]:
    if not text:
        return []
    text = str(text).replace("\r", " ").replace("\n", " ").strip()
    lines: list[str] = []
    cur = ""
    for ch in text:
        cand = cur + ch
        bbox = draw.textbbox((0, 0), cand, font=font)
        if (bbox[2] - bbox[0]) <= max_width or not cur:
            cur = cand
        else:
            lines.append(cur)
            cur = ch
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    elif len(lines) == max_lines and cur:
        # Ellipsize last line if overflowed
        last = lines[-1]
        if len(last) > 3:
            lines[-1] = last[:-2] + "…"
    return lines


def _hex_to_rgba(color: str, alpha: int = 255) -> tuple[int, int, int, int]:
    c = (color or "#2563eb").lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    try:
        r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
        return (r, g, b, alpha)
    except Exception:
        return (37, 99, 235, alpha)


def _strip_emoji_for_gdi(text: str) -> str:
    """Strip Astral/Emoji codepoints that msyh.ttc renders as hollow boxes."""
    out = []
    for ch in text:
        cp = ord(ch)
        if cp >= 0x1F000 or (0x2600 <= cp <= 0x27BF) or cp in (0xFE0F, 0x200D):
            continue
        out.append(ch)
    return "".join(out).strip()


def resolve_ffmpeg_exe() -> str | None:
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.exists(exe):
            return exe
    except Exception:
        pass
    return shutil.which("ffmpeg")


# ---------------------------------------------------------------------------
# UnityScreenRecorder: Real-time HUD Compositor + Continuous MP4 Video Writer
# ---------------------------------------------------------------------------

class UnityScreenRecorder:
    """Records a live Unity game window to H.264 .mp4 with burned-in QA HUD,
    4-line red diagnosis cards, C# error panel, and optional 2D mini-radar inset."""

    def __init__(
        self,
        video_path: Path,
        pid: int | None = None,
        dev_base: str = "http://127.0.0.1:18420",
        out_width: int = 1280,
        out_height: int = 720,
        fps: int = 10,
        show_minimap: bool = True,
    ):
        self.video_path = Path(video_path)
        self.pid = pid
        self.dev_base = dev_base
        self.out_w = out_width - (out_width % 2)
        self.out_h = out_height - (out_height % 2)
        self.fps = max(4, min(24, int(fps)))
        self.show_minimap = show_minimap

        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._ffmpeg_proc: subprocess.Popen | None = None
        self._cv_writer = None

        self._hwnd: int | None = None
        self._blank_pw_streak = 0
        self._use_devbridge_only = False
        self._tmp_shot = Path(tempfile.gettempdir()) / f"unity_qa_cap_{os.getpid()}_{id(self)}.png"

        self._last_raw_frame: Image.Image | None = None
        self._frozen_raw: Image.Image | None = None
        self._last_composited: Image.Image | None = None
        self._frames_written = 0
        self._capture_backend = "init"

        # Dynamic HUD state
        self._hud: dict[str, Any] = {
            "badge": "Unity QA",
            "badge_color": "#7c3aed",
            "title": "正在连接 Unity 游戏内核...",
            "thought": "",
            "source": "",
            "expected": "",
            "actual": "",
            "fix_idea": "",
            "bug_highlight": False,
        }
        self._telemetry: dict[str, Any] = {}
        self._recent_errors: list[dict[str, Any]] = []

        # Preload fonts
        self._f_badge = _load_font(15, bold=True)
        self._f_title = _load_font(17, bold=True)
        self._f_body = _load_font(15, bold=False)
        self._f_small = _load_font(13, bold=False)
        self._f_mono = _load_font(13, bold=False)

    def set_pid(self, pid: int):
        with self._lock:
            self.pid = pid
            self._hwnd = None

    def set_hud(
        self,
        badge: str,
        badge_color: str,
        title: str,
        thought: str = "",
        source: str = "",
        expected: str = "",
        actual: str = "",
        fix_idea: str = "",
        bug_highlight: bool = False,
    ):
        with self._lock:
            self._hud = {
                "badge": badge,
                "badge_color": badge_color,
                "title": title,
                "thought": thought,
                "source": source,
                "expected": expected,
                "actual": actual,
                "fix_idea": fix_idea,
                "bug_highlight": bug_highlight,
            }

    def update_telemetry(self, sample: dict[str, Any] | None, errors: list[dict[str, Any]] | None = None):
        with self._lock:
            if sample:
                self._telemetry = sample
            if errors is not None:
                self._recent_errors = list(errors[-8:])

    def _capture_raw_frame(self) -> Image.Image | None:
        if not self._use_devbridge_only and os.name == "nt":
            if not self._hwnd or not _user32.IsWindow(self._hwnd):
                self._hwnd = find_hwnd_for_pid(self.pid or 0)
            if self._hwnd:
                im = capture_hwnd_printwindow(self._hwnd)
                if im is not None and not _is_frame_blank(im):
                    self._blank_pw_streak = 0
                    self._capture_backend = "printwindow"
                    return im
                self._blank_pw_streak += 1
                # If PrintWindow consistently returns black (e.g. D3D12 flip model), try DevBridge
                if self._blank_pw_streak >= 3:
                    im_db = capture_via_devbridge(self.dev_base, self._tmp_shot, timeout=1.8)
                    if im_db is not None and not _is_frame_blank(im_db):
                        self._use_devbridge_only = True
                        self._capture_backend = "devbridge"
                        return im_db
                    # Secondary fallback: ImageGrab (if visible on desktop)
                    im_ig = capture_hwnd_imagegrab(self._hwnd)
                    if im_ig is not None and not _is_frame_blank(im_ig):
                        self._capture_backend = "imagegrab"
                        return im_ig

        # Direct DevBridge capture (rate-limited gracefully in recording loop)
        im_db = capture_via_devbridge(self.dev_base, self._tmp_shot, timeout=2.2)
        if im_db is not None:
            self._capture_backend = "devbridge"
            return im_db

        # Final fallback: try ImageGrab if HWND exists
        if self._hwnd and os.name == "nt":
            im_ig = capture_hwnd_imagegrab(self._hwnd)
            if im_ig is not None:
                self._capture_backend = "imagegrab"
                return im_ig

        return None

    def capture_clean_frame(self) -> Image.Image | None:
        """Return the latest clean (non-HUD) Unity game frame for Vision LLM inspection."""
        im = self._capture_raw_frame()
        if im is not None:
            with self._lock:
                self._last_raw_frame = im
            return im
        with self._lock:
            return self._last_raw_frame.copy() if self._last_raw_frame is not None else None

    def _fit_canvas(self, raw: Image.Image | None) -> Image.Image:
        canvas = Image.new("RGB", (self.out_w, self.out_h), (11, 16, 24))
        if raw is None:
            draw = ImageDraw.Draw(canvas)
            draw.text((self.out_w // 2 - 150, self.out_h // 2 - 12), "等待 Unity 游戏画面...", fill=(148, 163, 184), font=self._f_title)
            return canvas
        rw, rh = raw.size
        if rw == self.out_w and rh == self.out_h:
            return raw.copy()
        scale = min(self.out_w / rw, self.out_h / rh)
        nw, nh = max(1, int(rw * scale)), max(1, int(rh * scale))
        resized = raw.resize((nw, nh), Image.Resampling.BILINEAR)
        ox = (self.out_w - nw) // 2
        oy = (self.out_h - nh) // 2
        canvas.paste(resized, (ox, oy))
        return canvas

    def _draw_minimap(self, overlay: Image.Image, telem: dict[str, Any]):
        player = telem.get("player")
        if not player:
            return
        size = 156
        margin = 14
        x0 = self.out_w - size - margin
        y0 = self.out_h - size - margin
        draw = ImageDraw.Draw(overlay, "RGBA")
        draw.rounded_rectangle([x0, y0, x0 + size, y0 + size], radius=10, fill=(11, 16, 24, 212), outline=(56, 189, 248, 140), width=2)

        px, pz = float(player.get("x", 0.0)), float(player.get("z", 0.0))
        cx, cy = x0 + size / 2.0, y0 + size / 2.0
        px_per_m = 2.4  # ~32m radius visible

        # Crosshair grid
        draw.line([(x0 + 8, cy), (x0 + size - 8, cy)], fill=(56, 189, 248, 35), width=1)
        draw.line([(cx, y0 + 8), (cx, y0 + size - 8)], fill=(56, 189, 248, 35), width=1)

        def to_mini(wx: float, wz: float) -> tuple[float, float]:
            sx = cx + (wx - px) * px_per_m
            sy = cy - (wz - pz) * px_per_m
            sx = max(x0 + 6, min(x0 + size - 6, sx))
            sy = max(y0 + 6, min(y0 + size - 6, sy))
            return sx, sy

        # NPCs
        for n in (telem.get("npcs") or [])[:40]:
            nx, nz = float(n.get("x", 0.0)), float(n.get("z", 0.0))
            if math.hypot(nx - px, nz - pz) > 35.0:
                continue
            sx, sy = to_mini(nx, nz)
            if n.get("knockedDown"):
                draw.line([(sx - 3, sy - 3), (sx + 3, sy + 3)], fill=(148, 163, 184, 200), width=1)
                draw.line([(sx + 3, sy - 3), (sx - 3, sy + 3)], fill=(148, 163, 184, 200), width=1)
            elif n.get("isVillain"):
                draw.ellipse([sx - 4, sy - 4, sx + 4, sy + 4], fill=(236, 72, 153, 240))
            else:
                draw.ellipse([sx - 2.5, sy - 2.5, sx + 2.5, sy + 2.5], fill=(245, 158, 11, 210))

        # Fire line
        fl = telem.get("fireLine")
        if fl:
            fx1, fy1 = to_mini(float(fl.get("x1", px)), float(fl.get("z1", pz)))
            fx2, fy2 = to_mini(float(fl.get("x2", px)), float(fl.get("z2", pz)))
            col = (34, 211, 238, 245) if fl.get("hit") else (251, 146, 60, 235)
            draw.line([(fx1, fy1), (fx2, fy2)], fill=col, width=2)

        # Player dot + heading
        if telem.get("inHAct"):
            draw.ellipse([cx - 10, cy - 10, cx + 10, cy + 10], outline=(239, 68, 68, 255), width=2)
        draw.ellipse([cx - 4.5, cy - 4.5, cx + 4.5, cy + 4.5], fill=(34, 197, 94, 255))
        yaw = float(player.get("yaw", 0.0))
        rad = math.radians(yaw - 90.0)
        draw.line([(cx, cy), (cx + math.cos(rad) * 12, cy + math.sin(rad) * 12)], fill=(220, 252, 231, 255), width=2)

        # Label
        draw.text((x0 + 8, y0 + 5), "2D 战术雷达", fill=(125, 211, 252, 230), font=self._f_small)

    def composite_frame(self, raw: Image.Image | None) -> Image.Image:
        base = self._fit_canvas(raw).convert("RGBA")
        overlay = Image.new("RGBA", (self.out_w, self.out_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay, "RGBA")

        with self._lock:
            hud = dict(self._hud)
            telem = dict(self._telemetry)
            errs = list(self._recent_errors)

        # 1. Red highlight frame around entire Unity viewport when reporting a bug!
        if hud.get("bug_highlight"):
            draw.rectangle([3, 3, self.out_w - 4, self.out_h - 4], outline=(220, 38, 38, 255), width=6)
            draw.rectangle([9, 9, self.out_w - 10, self.out_h - 10], outline=(248, 113, 113, 160), width=2)

        # 2. Top Center Chinese HUD / 4-Line Diagnosis Card
        card_w = min(self.out_w - 40, 820)
        card_x = (self.out_w - card_w) // 2
        card_y = 12
        inner_w = card_w - 28

        rows: list[tuple[str, tuple[int, int, int, int]]] = []
        if hud.get("thought"):
            for ln in _wrap_text(draw, hud["thought"], self._f_body, inner_w, max_lines=2):
                rows.append((ln, (226, 232, 240, 255)))
        if hud.get("source"):
            for ln in _wrap_text(draw, f"[依据] {hud['source']}", self._f_body, inner_w, max_lines=2):
                rows.append((ln, (147, 197, 253, 255)))
        if hud.get("expected"):
            for ln in _wrap_text(draw, f"[预期] {hud['expected']}", self._f_body, inner_w, max_lines=2):
                rows.append((ln, (226, 232, 240, 255)))
        if hud.get("actual"):
            for ln in _wrap_text(draw, f"[实际] {hud['actual']}", self._f_body, inner_w, max_lines=2):
                rows.append((ln, (252, 165, 165, 255)))
        if hud.get("fix_idea"):
            for ln in _wrap_text(draw, f"[建议] {hud['fix_idea']}", self._f_body, inner_w, max_lines=2):
                rows.append((ln, (134, 239, 172, 255)))

        card_h = 44 + len(rows) * 22 + (10 if rows else 4)
        border_col = (220, 38, 38, 240) if hud.get("bug_highlight") else (139, 92, 246, 175)
        draw.rounded_rectangle(
            [card_x, card_y, card_x + card_w, card_y + card_h],
            radius=12,
            fill=(15, 23, 42, 228),
            outline=border_col,
            width=2,
        )

        # Badge pill + Title
        badge_txt = _strip_emoji_for_gdi(str(hud.get("badge") or "Unity QA"))
        bb = draw.textbbox((0, 0), badge_txt, font=self._f_badge)
        bw = (bb[2] - bb[0]) + 18
        bh = 24
        bx, by = card_x + 14, card_y + 10
        draw.rounded_rectangle([bx, by, bx + bw, by + bh], radius=6, fill=_hex_to_rgba(hud.get("badge_color", "#7c3aed"), 255))
        draw.text((bx + 9, by + 2), badge_txt, fill=(255, 255, 255, 255), font=self._f_badge)

        title_txt = str(hud.get("title") or "")
        title_lines = _wrap_text(draw, title_txt, self._f_title, inner_w - bw - 14, max_lines=1)
        if title_lines:
            draw.text((bx + bw + 10, by + 1), title_lines[0], fill=(255, 255, 255, 255), font=self._f_title)

        ty = card_y + 40
        for txt, col in rows:
            draw.text((card_x + 14, ty), txt, fill=col, font=self._f_body)
            ty += 22

        # 3. Right-Side Mini Unity/BepInEx C# Error Panel (equivalent to Web F12 Network Error Panel)
        if errs:
            pw = min(430, self.out_w // 3)
            px0 = self.out_w - pw - 14
            py0 = card_y + card_h + 10
            show_errs = errs[-5:]
            err_lines: list[tuple[str, str]] = []
            for e in show_errs:
                et = str(e.get("type") or "Error")[:18]
                em = str(e.get("message") or "").replace("\n", " ")[:64]
                err_lines.append((et, em))
            ph = 32 + len(err_lines) * 24 + 8
            if py0 + ph < self.out_h - 175:
                draw.rounded_rectangle([px0, py0, px0 + pw, py0 + ph], radius=10, fill=(15, 23, 42, 232), outline=(239, 68, 68, 240), width=2)
                draw.text((px0 + 10, py0 + 7), f"[C#异常] Unity/BepInEx 捕获 ({len(errs)})", fill=(248, 113, 113, 255), font=self._f_small)
                ey = py0 + 30
                for et, em in err_lines:
                    draw.rounded_rectangle([px0 + 10, ey, px0 + 108, ey + 19], radius=4, fill=(220, 38, 38, 235))
                    draw.text((px0 + 14, ey + 1), et[:13], fill=(255, 255, 255, 255), font=self._f_mono)
                    draw.text((px0 + 114, ey + 1), em[:42], fill=(252, 165, 165, 255), font=self._f_mono)
                    ey += 24

        # 4. Bottom-Left Live Telemetry Strip
        if telem:
            pl = telem.get("player") or {}
            p3 = telem.get("probe3D") or {}
            stuck_tag = " | [STUCK3D]" if p3.get("stuck3D") else ""
            hact_tag = " | [被抓H中]" if telem.get("inHAct") else ""
            line1 = (
                f"场景:{telem.get('scene','-')} | 阶段:{telem.get('phase','-')} | "
                f"帧:{telem.get('frameCount',0)} | FPS:{telem.get('fps',0)} | "
                f"坐标:({pl.get('x',0)},{pl.get('z',0)})"
            )
            line2 = (
                f"持枪:{'是' if telem.get('weaponEquipped') else '否'} 弹药:{telem.get('ammo',0)} | "
                f"击倒:{telem.get('kills',0)}/{telem.get('outdoorQuota',0)} | "
                f"状态:{telem.get('restraints','None')}{hact_tag}{stuck_tag}"
            )
            bw_bar = min(self.out_w - 200, 680)
            by0 = self.out_h - 58
            draw.rounded_rectangle([14, by0, 14 + bw_bar, self.out_h - 12], radius=8, fill=(11, 16, 24, 210), outline=(51, 65, 85, 200), width=1)
            draw.text((24, by0 + 6), line1[:85], fill=(186, 230, 253, 255), font=self._f_small)
            draw.text((24, by0 + 25), line2[:85], fill=(226, 232, 240, 255), font=self._f_small)

        # 5. Bottom-Right 2D Mini-Radar
        if self.show_minimap and telem:
            self._draw_minimap(overlay, telem)

        out = Image.alpha_composite(base, overlay).convert("RGB")
        with self._lock:
            self._last_composited = out
        return out

    def save_annotated_screenshot(self, out_path: Path, source_image_path: str | Path | None = None) -> Path | None:
        """Capture (or load an exact evidence PNG) and save the composited frame (with HUD + diagnosis/verdict card) as PNG."""
        raw = None
        if source_image_path:
            try:
                src_p = Path(source_image_path)
                if src_p.exists():
                    with Image.open(src_p) as im:
                        raw = im.convert("RGB")
            except Exception:
                raw = None
        if raw is None:
            raw = self.capture_clean_frame()
        comp = self.composite_frame(raw)
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        comp.save(str(out_path), format="PNG")
        return out_path

    def hold_frozen_frame(self, source_image_path: str | Path | None, seconds: float = 2.0):
        """Freeze a specific evidence frame (with current HUD overlay) into the live video stream so verdict/bug cards never drift to unrelated later gameplay frames."""
        if not source_image_path:
            time.sleep(max(0.1, seconds))
            return
        src_p = Path(source_image_path)
        if not src_p.exists():
            time.sleep(max(0.1, seconds))
            return
        try:
            with Image.open(src_p) as im:
                raw = im.convert("RGB")
            with self._lock:
                self._frozen_raw = raw
            time.sleep(max(0.1, seconds))
        finally:
            with self._lock:
                self._frozen_raw = None

    def _start_encoder(self):
        self.video_path.parent.mkdir(parents=True, exist_ok=True)
        ffmpeg_exe = resolve_ffmpeg_exe()
        if ffmpeg_exe:
            ext = self.video_path.suffix.lower()
            if ext == ".webm":
                vcodec = ["-c:v", "libvpx", "-b:v", "1500k", "-deadline", "realtime", "-cpu-used", "8"]
            else:
                vcodec = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
            cmd = [
                ffmpeg_exe,
                "-y",
                "-f", "rawvideo",
                "-vcodec", "rawvideo",
                "-pix_fmt", "rgb24",
                "-s", f"{self.out_w}x{self.out_h}",
                "-r", str(self.fps),
                "-i", "pipe:0",
                *vcodec,
                str(self.video_path),
            ]
            creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            self._ffmpeg_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            return

        # Fallback: OpenCV VideoWriter
        import cv2
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        self._cv_writer = cv2.VideoWriter(str(self.video_path), fourcc, float(self.fps), (self.out_w, self.out_h))

    def _write_video_frame(self, img: Image.Image):
        if self._ffmpeg_proc and self._ffmpeg_proc.stdin:
            try:
                self._ffmpeg_proc.stdin.write(img.tobytes())
                self._frames_written += 1
            except Exception:
                pass
        elif self._cv_writer is not None:
            import cv2
            bgr = cv2.cvtColor(np.asarray(img, dtype=np.uint8), cv2.COLOR_RGB2BGR)
            self._cv_writer.write(bgr)
            self._frames_written += 1

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_ev.clear()
        self._start_encoder()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="UnityScreenRecorder")
        self._thread.start()

    def _loop(self):
        interval = 1.0 / self.fps
        last_db_cap = 0.0
        while not self._stop_ev.is_set():
            t0 = time.perf_counter()
            raw = None
            with self._lock:
                frozen = self._frozen_raw
            if frozen is not None:
                raw = frozen
            elif self._use_devbridge_only:
                # Poll DevBridge screenshot at most ~3 Hz to avoid impacting Unity main thread,
                # while keeping HUD/minimap video smooth at full fps!
                if time.time() - last_db_cap >= 0.32:
                    raw = self._capture_raw_frame()
                    last_db_cap = time.time()
                    if raw is not None:
                        with self._lock:
                            self._last_raw_frame = raw
                with self._lock:
                    raw = self._last_raw_frame
            else:
                raw = self._capture_raw_frame()
                if raw is not None:
                    with self._lock:
                        self._last_raw_frame = raw
                else:
                    with self._lock:
                        raw = self._last_raw_frame

            comp = self.composite_frame(raw)
            self._write_video_frame(comp)

            elapsed = time.perf_counter() - t0
            sleep_s = interval - elapsed
            if sleep_s > 0.005:
                self._stop_ev.wait(sleep_s)

    def stop(self) -> dict[str, Any]:
        self._stop_ev.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=4.0)
        if self._ffmpeg_proc:
            try:
                if self._ffmpeg_proc.stdin:
                    self._ffmpeg_proc.stdin.flush()
                    self._ffmpeg_proc.stdin.close()
                self._ffmpeg_proc.wait(timeout=8.0)
            except Exception:
                try:
                    self._ffmpeg_proc.kill()
                except Exception:
                    pass
            self._ffmpeg_proc = None
        if self._cv_writer is not None:
            try:
                self._cv_writer.release()
            except Exception:
                pass
            self._cv_writer = None
        try:
            if self._tmp_shot.exists():
                self._tmp_shot.unlink()
        except Exception:
            pass
        return {
            "video_path": str(self.video_path),
            "exists": self.video_path.exists() and self.video_path.stat().st_size > 0,
            "size_bytes": self.video_path.stat().st_size if self.video_path.exists() else 0,
            "frames_written": self._frames_written,
            "backend": self._capture_backend,
        }
