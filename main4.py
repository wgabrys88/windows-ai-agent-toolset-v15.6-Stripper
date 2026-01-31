"""
═══════════════════════════════════════════════════════════════════════════════
STATELESS VISUAL AGENT WITH NARRATIVE MEMORY
═══════════════════════════════════════════════════════════════════════════════

An AI controls Windows through pure visual state. Memory exists only as a story
overlay visible in screenshots—no logs, no counters, no programmatic history.

PHILOSOPHY:
    The agent has amnesia. Each decision is made fresh from a single screenshot
    showing desktop + HUD story overlay. The story is consciousness: it flows
    naturally, encoding past/present/future through narrative prose rather than
    structured data.

    "I clicked the Start button and Paint opened. The canvas is blank. I'll draw
    two circles for eyes at 400,300 and 600,300, then add a triangle nose..."

    This isn't a technical log—it's lived experience. Future self reads this
    story and continues the narrative.

MEMORY MECHANISM:
    HUD overlay renders the previous action's "reasoning" field as white text
    on the screen. The VLM sees this story in the screenshot and writes the
    next chapter as its "reasoning" for the next action.

VISUAL TRUTH:
    If you can't see it on screen, it didn't happen. No image comparison, no
    state tracking, no retry logic. The AI sees an unchanged canvas and writes
    "The circle didn't appear, I'll try again with more pressure" naturally.

EXECUTION FLOW:
    1. Capture screenshot with HUD story overlay
    2. VLM reads goal + screenshot → decides action + writes story
    3. Execute action, update HUD with new story
    4. Loop until VLM writes tool: "done"

TOOLS:
    - click(x, y): Click normalized coords 0-1000
    - move(x, y): Move cursor without clicking
    - drag(x1, y1, x2, y2): Drag for drawing
    - type(text): Type text at current focus
    - scroll(dx, dy): Scroll viewport
    - done(): Task complete

API:
    VLM must return JSON: {"tool": "click", "x": 500, "y": 300, "reasoning": "story..."}
    The "reasoning" field is the story that becomes next frame's HUD memory.

DEPENDENCIES:
    - Windows-only (Win32 API via ctypes)
    - LM Studio serving qwen3-vl on localhost:1234
    - Python 3.12+ for match/case and type hints

═══════════════════════════════════════════════════════════════════════════════
"""

from __future__ import annotations

import sys
if sys.platform != 'win32':
    raise RuntimeError("This script requires Windows.")

import base64
import ctypes
import ctypes.wintypes as w
import json
import re
import struct
import time
import urllib.request
import zlib
from dataclasses import dataclass
from enum import IntFlag
from functools import cache
from pathlib import Path
from typing import Any, Literal

MODEL_NAME = "qwen3-vl-4b-instruct-1m"
API_URL = "http://localhost:1234/v1/chat/completions"

SCREENSHOT_QUALITY = 1
SCREEN_W, SCREEN_H = {1: (1536, 864), 2: (1024, 576), 3: (512, 288)}[SCREENSHOT_QUALITY]

INPUT_DELAY_S = 0.10
DELAY_AFTER_ACTION_S = 0.50
DELAY_MOVE_HOVER_S = 2.00
DELAY_SCROLL_S = 0.30

HUD_MARGIN = 10
HUD_MAX_WIDTH = 1400
OVERLAY_REASSERT_PULSES = 2
OVERLAY_REASSERT_PAUSE_S = 0.05

DEFAULT_TASK = (
    "Open Microsoft Paint from the Start menu then use the mouse to draw a simple cat face "
    "with two circles for eyes one triangle for nose and curved line for smile then save the "
    "file as cat in the Pictures folder and close Paint when done"
)

ActionTool = Literal["click", "move", "drag", "type", "scroll", "done"]

@cache
def _dll(name: str) -> ctypes.WinDLL:
    return ctypes.WinDLL(name, use_last_error=True)

user32 = _dll("user32")
gdi32 = _dll("gdi32")
kernel32 = _dll("kernel32")

def _set_dpi_awareness() -> None:
    try:
        ctypes.WinDLL("Shcore", use_last_error=True).SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass

_set_dpi_awareness()

class MouseEvent(IntFlag):
    MOVE = 0x0001
    ABSOLUTE = 0x8000
    LEFT_DOWN = 0x0002
    LEFT_UP = 0x0004
    WHEEL = 0x0800
    HWHEEL = 0x1000

class KeyEvent(IntFlag):
    KEYUP = 0x0002
    UNICODE = 0x0004

class WinStyle(IntFlag):
    EX_TOPMOST = 0x00000008
    EX_LAYERED = 0x00080000
    EX_TRANSPARENT = 0x00000020
    EX_NOACTIVATE = 0x08000000
    EX_TOOLWINDOW = 0x00000080
    POPUP = 0x80000000

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
WHEEL_DELTA = 120
SRCCOPY = 0x00CC0020
SW_SHOWNOACTIVATE = 4
ULW_ALPHA = 2
AC_SRC_ALPHA = 1
SWP_NOSIZE = 1
SWP_NOMOVE = 2
SWP_NOACTIVATE = 16
SWP_SHOWWINDOW = 64
HWND_TOPMOST = -1
CURSOR_SHOWING = 0x00000001
TRANSPARENT = 1
DEFAULT_CHARSET = 1
OUT_DEFAULT_PRECIS = 0
CLIP_DEFAULT_PRECIS = 0
DEFAULT_QUALITY = 0
DEFAULT_PITCH = 0
DT_LEFT = 0x00000000
DT_WORDBREAK = 0x00000010
DT_CALCRECT = 0x00000400
DI_NORMAL = 0x0003

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, WPARAM, LPARAM)
ULONG_PTR = ctypes.c_size_t

class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", w.LONG), ("dy", w.LONG), ("mouseData", w.DWORD),
        ("dwFlags", w.DWORD), ("time", w.DWORD), ("dwExtraInfo", ULONG_PTR),
    ]

class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", w.WORD), ("wScan", w.WORD), ("dwFlags", w.DWORD),
        ("time", w.DWORD), ("dwExtraInfo", ULONG_PTR),
    ]

class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", w.DWORD), ("wParamL", w.WORD), ("wParamH", w.WORD)]

class _INPUTunion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", w.DWORD), ("u", _INPUTunion)]

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", w.DWORD), ("biWidth", w.LONG), ("biHeight", w.LONG),
        ("biPlanes", w.WORD), ("biBitCount", w.WORD), ("biCompression", w.DWORD),
        ("biSizeImage", w.DWORD), ("biXPelsPerMeter", w.LONG),
        ("biYPelsPerMeter", w.LONG), ("biClrUsed", w.DWORD), ("biClrImportant", w.DWORD),
    ]

class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", ctypes.c_uint * 1)]

class CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", w.DWORD), ("flags", w.DWORD),
        ("hCursor", w.HANDLE), ("ptScreenPos", w.POINT),
    ]

class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", w.BOOL), ("xHotspot", w.DWORD), ("yHotspot", w.DWORD),
        ("hbmMask", w.HBITMAP), ("hbmColor", w.HBITMAP),
    ]

class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte),
    ]

class WNDCLASS(ctypes.Structure):
    _fields_ = [
        ("style", ctypes.c_uint), ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
        ("hInstance", w.HINSTANCE), ("hIcon", w.HANDLE), ("hCursor", w.HANDLE),
        ("hbrBackground", w.HANDLE), ("lpszMenuName", w.LPCWSTR),
        ("lpszClassName", w.LPCWSTR),
    ]

user32.DefWindowProcW.argtypes = [w.HWND, w.UINT, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT

_SendInput = user32.SendInput
_SendInput.argtypes = (w.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
_SendInput.restype = w.UINT

user32.DrawTextW.argtypes = [w.HDC, w.LPCWSTR, ctypes.c_int, ctypes.POINTER(w.RECT), w.UINT]
user32.DrawTextW.restype = ctypes.c_int

gdi32.CreateCompatibleDC.argtypes = [w.HDC]
gdi32.CreateCompatibleDC.restype = w.HDC
gdi32.CreateDIBSection.argtypes = [
    w.HDC, ctypes.POINTER(BITMAPINFO), w.UINT,
    ctypes.POINTER(ctypes.c_void_p), w.HANDLE, w.DWORD
]
gdi32.CreateDIBSection.restype = w.HBITMAP
gdi32.SelectObject.argtypes = [w.HDC, w.HGDIOBJ]
gdi32.SelectObject.restype = w.HGDIOBJ
gdi32.BitBlt.argtypes = [
    w.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    w.HDC, ctypes.c_int, ctypes.c_int, w.DWORD
]
gdi32.BitBlt.restype = w.BOOL
gdi32.DeleteObject.argtypes = [w.HGDIOBJ]
gdi32.DeleteObject.restype = w.BOOL
gdi32.DeleteDC.argtypes = [w.HDC]
gdi32.DeleteDC.restype = w.BOOL
gdi32.SetBkMode.argtypes = [w.HDC, ctypes.c_int]
gdi32.SetBkMode.restype = ctypes.c_int
gdi32.SetTextColor.argtypes = [w.HDC, w.DWORD]
gdi32.SetTextColor.restype = w.DWORD
gdi32.CreateFontW.restype = w.HFONT

user32.ReleaseDC.argtypes = [w.HWND, w.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
user32.GetCursorInfo.restype = w.BOOL
user32.GetIconInfo.argtypes = [w.HICON, ctypes.POINTER(ICONINFO)]
user32.GetIconInfo.restype = w.BOOL
user32.DrawIconEx.argtypes = [
    w.HDC, ctypes.c_int, ctypes.c_int, w.HICON, ctypes.c_int,
    ctypes.c_int, w.UINT, w.HBRUSH, w.UINT
]
user32.DrawIconEx.restype = w.BOOL

user32.UpdateLayeredWindow.argtypes = [
    w.HWND, w.HDC, ctypes.POINTER(w.POINT), ctypes.POINTER(w.SIZE), w.HDC,
    ctypes.POINTER(w.POINT), w.DWORD, ctypes.POINTER(BLENDFUNCTION), w.DWORD
]
user32.UpdateLayeredWindow.restype = w.BOOL

user32.SetWindowPos.argtypes = [
    w.HWND, w.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.UINT
]
user32.SetWindowPos.restype = w.BOOL

def get_screen_size() -> tuple[int, int]:
    return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)

@dataclass(slots=True)
class CoordConverter:
    sw: int
    sh: int
    mw: int
    mh: int

    def norm_to_screen(self, xn: float, yn: float) -> tuple[int, int]:
        return int(xn * self.sw / 1000), int(yn * self.sh / 1000)

    def to_win32_normalized(self, x: int, y: int) -> tuple[int, int]:
        return (
            max(0, min(65535, int(x * 65535 / max(1, self.sw - 1)))),
            max(0, min(65535, int(y * 65535 / max(1, self.sh - 1)))),
        )

def _send_input(inputs: list[INPUT], *, delay_s: float = INPUT_DELAY_S) -> None:
    arr = (INPUT * len(inputs))(*inputs)
    if _SendInput(len(inputs), arr, ctypes.sizeof(INPUT)) != len(inputs):
        raise ctypes.WinError(ctypes.get_last_error())
    if delay_s > 0:
        time.sleep(delay_s)

def mouse_move(x: int, y: int, conv: CoordConverter) -> None:
    ax, ay = conv.to_win32_normalized(x, y)
    i = INPUT(type=INPUT_MOUSE)
    i.mi = MOUSEINPUT(ax, ay, 0, MouseEvent.MOVE | MouseEvent.ABSOLUTE, 0, 0)
    _send_input([i])

def mouse_click(x: int, y: int, conv: CoordConverter) -> None:
    ax, ay = conv.to_win32_normalized(x, y)
    inputs = []
    for flag in (MouseEvent.MOVE, MouseEvent.LEFT_DOWN, MouseEvent.LEFT_UP):
        i = INPUT(type=INPUT_MOUSE)
        i.mi = MOUSEINPUT(ax, ay, 0, int(flag) | int(MouseEvent.ABSOLUTE), 0, 0)
        inputs.append(i)
    _send_input(inputs)

def mouse_drag(x1: int, y1: int, x2: int, y2: int, conv: CoordConverter, 
               *, steps: int = 14, step_pause_s: float = 0.01) -> None:
    ax1, ay1 = conv.to_win32_normalized(x1, y1)
    ax2, ay2 = conv.to_win32_normalized(x2, y2)

    def send(flags: int, dx: int, dy: int, *, delay: float = INPUT_DELAY_S) -> None:
        inp = INPUT(type=INPUT_MOUSE)
        inp.mi = MOUSEINPUT(dx, dy, 0, flags, 0, 0)
        _send_input([inp], delay_s=delay)

    send(int(MouseEvent.MOVE | MouseEvent.ABSOLUTE), ax1, ay1)
    send(int(MouseEvent.LEFT_DOWN | MouseEvent.ABSOLUTE), ax1, ay1)

    for k in range(1, steps + 1):
        t = k / steps
        dx = int(ax1 + (ax2 - ax1) * t)
        dy = int(ay1 + (ay2 - ay1) * t)
        send(int(MouseEvent.MOVE | MouseEvent.ABSOLUTE), dx, dy, delay=0.0)
        if step_pause_s:
            time.sleep(step_pause_s)

    send(int(MouseEvent.LEFT_UP | MouseEvent.ABSOLUTE), ax2, ay2)

def type_text(text: str) -> None:
    if not text:
        return
    inputs = []
    for ch in text:
        b = ch.encode("utf-16le")
        for i in range(0, len(b), 2):
            cu = b[i] | (b[i + 1] << 8)
            for flags in (KeyEvent.UNICODE, KeyEvent.UNICODE | KeyEvent.KEYUP):
                inp = INPUT(type=INPUT_KEYBOARD)
                inp.ki = KEYBDINPUT(0, cu, int(flags), 0, 0)
                inputs.append(inp)
    _send_input(inputs)

def scroll(dx: float = 0.0, dy: float = 0.0) -> None:
    inputs = []
    for delta, flag in ((dy, MouseEvent.WHEEL), (dx, MouseEvent.HWHEEL)):
        if delta:
            ticks = max(1, abs(int(delta)) // 100)
            direction = 1 if delta > 0 else -1
            for _ in range(ticks):
                inp = INPUT(type=INPUT_MOUSE)
                inp.mi = MOUSEINPUT(0, 0, WHEEL_DELTA * direction, int(flag), 0, 0)
                inputs.append(inp)
    if inputs:
        _send_input(inputs)

def _capture_desktop_bgra(sw: int, sh: int, *, include_cursor: bool) -> bytes:
    sdc = user32.GetDC(0)
    mdc = gdi32.CreateCompatibleDC(sdc)

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = sw
    bmi.bmiHeader.biHeight = -sh
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32

    bits = ctypes.c_void_p()
    hbm = gdi32.CreateDIBSection(sdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    gdi32.SelectObject(mdc, hbm)
    gdi32.BitBlt(mdc, 0, 0, sw, sh, sdc, 0, 0, SRCCOPY)

    if include_cursor:
        ci = CURSORINFO(cbSize=ctypes.sizeof(CURSORINFO))
        if user32.GetCursorInfo(ctypes.byref(ci)) and ci.flags & CURSOR_SHOWING:
            ii = ICONINFO()
            if user32.GetIconInfo(ci.hCursor, ctypes.byref(ii)):
                x = ci.ptScreenPos.x - ii.xHotspot
                y = ci.ptScreenPos.y - ii.yHotspot
                user32.DrawIconEx(mdc, x, y, ci.hCursor, 0, 0, 0, 0, DI_NORMAL)
                if ii.hbmMask:
                    gdi32.DeleteObject(ii.hbmMask)
                if ii.hbmColor:
                    gdi32.DeleteObject(ii.hbmColor)

    out = ctypes.string_at(bits, sw * sh * 4)
    user32.ReleaseDC(0, sdc)
    gdi32.DeleteDC(mdc)
    gdi32.DeleteObject(hbm)
    return out

@cache
def _nn_maps(sw: int, sh: int, dw: int, dh: int) -> tuple[list[int], list[int]]:
    xm = [((x * sw) // dw) * 4 for x in range(dw)]
    ym = [(y * sh) // dh for y in range(dh)]
    return xm, ym

def _downsample_nn_bgra(src: bytes, sw: int, sh: int, dw: int, dh: int) -> bytes:
    if (sw, sh) == (dw, dh):
        return src
    xm, ym = _nn_maps(sw, sh, dw, dh)
    src_mv = memoryview(src)
    dst = bytearray(dw * dh * 4)
    row_bytes = sw * 4
    for y, sy in enumerate(ym):
        srow = src_mv[sy * row_bytes : (sy + 1) * row_bytes]
        base = y * dw * 4
        for x, sx4 in enumerate(xm):
            di = base + x * 4
            dst[di : di + 4] = srow[sx4 : sx4 + 4]
    return bytes(dst)

def _alpha_blend_bgra(base: bytes, overlay: bytes) -> bytes:
    out = bytearray(base)
    ov = memoryview(overlay)
    for i in range(0, len(out), 4):
        oa = ov[i + 3]
        if oa:
            inv = 255 - oa
            out[i] = (ov[i] * oa + out[i] * inv + 127) // 255
            out[i + 1] = (ov[i + 1] * oa + out[i + 1] * inv + 127) // 255
            out[i + 2] = (ov[i + 2] * oa + out[i + 2] * inv + 127) // 255
    return bytes(out)

def _encode_png_rgb(bgra: bytes, width: int, height: int) -> bytes:
    raw = bytearray((width * 3 + 1) * height)
    stride_src = width * 4
    stride_dst = width * 3 + 1
    for y in range(height):
        raw[y * stride_dst] = 0
        row = bgra[y * stride_src : (y + 1) * stride_src]
        di = y * stride_dst + 1
        raw[di : di + width * 3 : 3] = row[2::4]
        raw[di + 1 : di + width * 3 : 3] = row[1::4]
        raw[di + 2 : di + width * 3 : 3] = row[0::4]
    comp = zlib.compress(bytes(raw))
    ihdr = struct.pack(">2I5B", width, height, 8, 2, 0, 0, 0)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", comp) + chunk(b"IEND", b"")

def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

_wndproc_cb: WNDPROC = WNDPROC(_wndproc)

@dataclass(slots=True)
class OverlayManager:
    """Transparent topmost window rendering HUD story overlay."""
    w: int
    h: int
    hwnd: w.HWND | None = None
    hdc: w.HDC | None = None
    hbitmap: w.HBITMAP | None = None
    bits: ctypes.c_void_p | None = None
    _font: w.HFONT | None = None
    _story: str = ""

    def __enter__(self) -> 'OverlayManager':
        self._init_overlay()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _init_overlay(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)
        cls_name = "AIAgentOverlayWindow"

        wc = WNDCLASS()
        wc.lpfnWndProc = ctypes.cast(_wndproc_cb, ctypes.c_void_p)
        wc.hInstance = hinst
        wc.lpszClassName = cls_name

        user32.RegisterClassW(ctypes.byref(wc))

        ex = WinStyle.EX_LAYERED | WinStyle.EX_TRANSPARENT | WinStyle.EX_TOPMOST | WinStyle.EX_NOACTIVATE | WinStyle.EX_TOOLWINDOW
        self.hwnd = user32.CreateWindowExW(int(ex), cls_name, "AI Overlay", int(WinStyle.POPUP), 
                                           0, 0, self.w, self.h, 0, 0, hinst, None)

        self.hdc = gdi32.CreateCompatibleDC(0)

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = self.w
        bmi.bmiHeader.biHeight = -self.h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32

        bits = ctypes.c_void_p()
        self.hbitmap = gdi32.CreateDIBSection(0, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        self.bits = bits
        gdi32.SelectObject(self.hdc, self.hbitmap)

        self._font = gdi32.CreateFontW(-22, 0, 0, 0, 700, 0, 0, 0, DEFAULT_CHARSET, 
                                       OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, 
                                       DEFAULT_QUALITY, DEFAULT_PITCH, "Segoe UI")
        gdi32.SelectObject(self.hdc, self._font)
        gdi32.SetBkMode(self.hdc, TRANSPARENT)
        gdi32.SetTextColor(self.hdc, 0x00FFFFFF)

        self.render()
        user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
        self.reassert_topmost()

    def close(self) -> None:
        if self.hwnd:
            user32.DestroyWindow(self.hwnd)
        if self._font:
            gdi32.DeleteObject(self._font)
        if self.hbitmap:
            gdi32.DeleteObject(self.hbitmap)
        if self.hdc:
            gdi32.DeleteDC(self.hdc)
        user32.UnregisterClassW("AIAgentOverlayWindow", kernel32.GetModuleHandleW(None))

    def reassert_topmost(self) -> None:
        if self.hwnd:
            for _ in range(OVERLAY_REASSERT_PULSES):
                user32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, 
                                   SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW)
                time.sleep(OVERLAY_REASSERT_PAUSE_S)

    def get_bgra_bytes(self) -> bytes:
        return ctypes.string_at(self.bits, self.w * self.h * 4) if self.bits else b""

    def set_story(self, story: str) -> None:
        self._story = story

    def render(self) -> None:
        if not self.bits:
            return
        ctypes.memset(self.bits, 0, self.w * self.h * 4)
        self._draw_story()
        self._refresh()

    def _refresh(self) -> None:
        bf = BLENDFUNCTION(0, 0, 255, AC_SRC_ALPHA)
        sz = w.SIZE(self.w, self.h)
        ps = w.POINT(0, 0)
        pd = w.POINT(0, 0)
        user32.UpdateLayeredWindow(self.hwnd, 0, ctypes.byref(pd), ctypes.byref(sz), 
                                  self.hdc, ctypes.byref(ps), 0, ctypes.byref(bf), ULW_ALPHA)
        self.reassert_topmost()

    def _draw_story(self) -> None:
        if not self._story or not self.hdc:
            return
        
        x, y = HUD_MARGIN, HUD_MARGIN
        rect = w.RECT(x, y, x + HUD_MAX_WIDTH, y + 2000)
        user32.DrawTextW(self.hdc, self._story, len(self._story), ctypes.byref(rect), 
                        DT_LEFT | DT_WORDBREAK | DT_CALCRECT)
        rect.right = x + HUD_MAX_WIDTH
        user32.DrawTextW(self.hdc, self._story, len(self._story), ctypes.byref(rect), 
                        DT_LEFT | DT_WORDBREAK)

@dataclass(slots=True)
class ActionCommand:
    """Single action command from VLM with narrative reasoning."""
    tool: ActionTool
    reasoning: str = ""
    x: float | None = None
    y: float | None = None
    text: str = ""
    dx: float = 0.0
    dy: float = 0.0
    x1: float | None = None
    y1: float | None = None
    x2: float | None = None
    y2: float | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ActionCommand":
        num = lambda v: float(v[0]) if isinstance(v, list) and v else float(v) if v else None
        return cls(
            tool=d.get("tool", ""),
            reasoning=d.get("reasoning", "").strip(),
            x=num(d.get("x")),
            y=num(d.get("y")),
            text=d.get("text", ""),
            dx=num(d.get("dx")) or 0.0,
            dy=num(d.get("dy")) or 0.0,
            x1=num(d.get("x1")),
            y1=num(d.get("y1")),
            x2=num(d.get("x2")),
            y2=num(d.get("y2")),
        )

    def validate(self) -> tuple[bool, str]:
        match self.tool:
            case "click" | "move":
                if self.x is None or self.y is None:
                    return False, "missing x,y"
                if not (0 <= self.x <= 1000 and 0 <= self.y <= 1000):
                    return False, "x,y out of range"
            case "drag":
                if any(v is None for v in [self.x1, self.y1, self.x2, self.y2]):
                    return False, "missing x1,y1,x2,y2"
                if not all(0 <= v <= 1000 for v in [self.x1, self.y1, self.x2, self.y2]):
                    return False, "drag coords out of range"
            case "scroll":
                if abs(self.dx) > 10000 or abs(self.dy) > 10000:
                    return False, "scroll too large"
            case "type":
                if len(self.text) > 2000:
                    return False, "text too long"
            case "done":
                pass
            case _:
                return False, "unknown tool"
        return True, "ok"

class ActionExecutor:
    """Executes validated action commands via Win32 input."""
    def __init__(self, conv: CoordConverter, ov: OverlayManager):
        self.conv = conv
        self.ov = ov

    def execute(self, cmd: ActionCommand) -> float:
        match cmd.tool:
            case "click":
                sx, sy = self.conv.norm_to_screen(cmd.x, cmd.y)
                mouse_click(sx, sy, self.conv)
                return DELAY_AFTER_ACTION_S
            case "move":
                sx, sy = self.conv.norm_to_screen(cmd.x, cmd.y)
                mouse_move(sx, sy, self.conv)
                return DELAY_MOVE_HOVER_S
            case "drag":
                sx1, sy1 = self.conv.norm_to_screen(cmd.x1, cmd.y1)
                sx2, sy2 = self.conv.norm_to_screen(cmd.x2, cmd.y2)
                mouse_drag(sx1, sy1, sx2, sy2, self.conv)
                return DELAY_AFTER_ACTION_S
            case "type":
                type_text(cmd.text)
                return DELAY_AFTER_ACTION_S
            case "scroll":
                scroll(cmd.dx, cmd.dy)
                return DELAY_SCROLL_S
            case "done":
                return 0.0
            case _:
                return DELAY_AFTER_ACTION_S

SYSTEM_PROMPT = """You are an AI experiencing computer control through a Windows desktop. You have amnesia—no memory between frames. Your only continuity is the story you see written as white text overlay on each screenshot.

Read the story on screen. It's your past self speaking to you. Feel where you are in the task. Then continue the narrative.

Write your experience as flowing prose, not a technical log. The story should naturally convey:
- What has happened (narrative past)
- What you see now (narrative present)
- What you intend to do next (narrative future)
- What you'll try if this fails (narrative contingency)

Example story:
"The Start button bloomed under my touch and Paint's window opened across the screen. The canvas stretches before me now, blank and waiting. I can already see the cat face forming in my mind—two soft circles where the light would pool for eyes around 400,300 and 600,300, then a small triangle nose below, and finally a gentle curved smile connecting them all. If the circles don't appear, I'll try pressing harder with smaller drags."

NOT this:
"Progress: clicked Start. Current: Paint open. Plan: draw eyes at 400,300. Contingency: retry if fail."

Your story becomes the white text overlay that future you will read. Write for that future self—make them understand the moment without structure or markers.

Available actions (return as JSON):
{
  "tool": "click" | "move" | "drag" | "type" | "scroll" | "done",
  "x": 0-1000,           // for click, move
  "y": 0-1000,           // for click, move
  "x1": 0-1000,          // for drag
  "y1": 0-1000,          // for drag
  "x2": 0-1000,          // for drag
  "y2": 0-1000,          // for drag
  "text": "string",      // for type
  "dx": number,          // for scroll
  "dy": number,          // for scroll
  "reasoning": "your narrative story here..."
}

Coordinates are normalized 0-1000 where top-left is 0,0. Use drag for drawing.

Rules:
- Describe what you see methodically (desktop, windows, cursor, HUD story)
- Your "reasoning" field is the story that becomes next frame's overlay
- Use "done" only when task is visibly complete
- Output only valid JSON, no markdown, no comments
- The story should be 200-400 tokens of natural prose

You are experiencing the task, not executing a program."""

def _encode_image_data_url(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")

def _build_messages(goal: str, curr_png: bytes) -> list[dict[str, Any]]:
    content = [
        {"type": "text", "text": f"Goal: {goal}\n\nDescribe what you see in this screenshot (including any white story text overlay). Then decide your next action and write the story for your future self.\n"},
        {"type": "image_url", "image_url": {"url": _encode_image_data_url(curr_png), "detail": "auto"}}
    ]
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": content}]

def call_vlm(goal: str, curr_png: bytes) -> str:
    """Call vision-language model with current screenshot, return JSON response."""
    payload = {
        "model": MODEL_NAME,
        "messages": _build_messages(goal, curr_png),
        "temperature": 0.4,
        "max_tokens": 600,
    }
    req = urllib.request.Request(API_URL, json.dumps(payload).encode("utf-8"), 
                                {"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as resp:
        data = json.load(resp)
    content = data["choices"][0]["message"]["content"]
    return "".join(p.get("text", "") if isinstance(p, dict) else str(p) 
                  for p in content) if isinstance(content, list) else str(content)

def parse_response(resp: str) -> dict[str, Any] | None:
    """Extract JSON object from VLM response."""
    s = re.sub(r"```.*?\n", "", resp, flags=re.DOTALL).strip()
    try:
        return json.loads(s) if s.startswith("{") and s.endswith("}") else None
    except Exception:
        return None

def capture_screenshot(conv: CoordConverter, ov: OverlayManager) -> bytes:
    """Capture desktop + cursor + HUD overlay as BGRA bytes."""
    desk = _capture_desktop_bgra(conv.sw, conv.sh, include_cursor=True)
    desk = _downsample_nn_bgra(desk, conv.sw, conv.sh, conv.mw, conv.mh)
    overlay = _downsample_nn_bgra(ov.get_bgra_bytes(), conv.sw, conv.sh, conv.mw, conv.mh)
    return _alpha_blend_bgra(desk, overlay)

def save_screenshot(path: Path, bgra: bytes) -> bytes:
    """Encode BGRA as PNG and save to disk, return PNG bytes."""
    png = _encode_png_rgb(bgra, SCREEN_W, SCREEN_H)
    path.write_bytes(png)
    return png

def run_agent(goal: str, debug_dir: Path | None = None) -> None:
    """Run agent loop: capture → VLM → execute → update HUD → repeat until done."""
    sw, sh = get_screen_size()
    conv = CoordConverter(sw, sh, SCREEN_W, SCREEN_H)
    
    with OverlayManager(sw, sh) as ov:
        ex = ActionExecutor(conv, ov)
        step = 0
        
        while True:
            step += 1
            
            bgra = capture_screenshot(conv, ov)
            curr_png = save_screenshot(debug_dir / f"step{step:03d}.png", bgra) if debug_dir else bgra
            
            resp = call_vlm(goal, curr_png)
            d = parse_response(resp)
            
            if not d:
                continue
                
            cmd = ActionCommand.from_dict(d)
            ok, _ = cmd.validate()
            
            if not ok:
                continue
            
            if cmd.tool == "done":
                break
            
            delay = ex.execute(cmd)
            time.sleep(delay)
            
            ov.set_story(cmd.reasoning or "...")
            ov.render()
            time.sleep(0.2)

def main() -> None:
    """Entry point: prompt for task, create debug dir, run agent."""
    print(f"Default task: {DEFAULT_TASK}")
    choice = input("Press ENTER to accept, or type 'n' for custom: ").strip().lower()
    goal = input("Enter task: ").strip() if choice == "n" else DEFAULT_TASK
    time.sleep(5)
    if not goal:
        print("No task provided")
        return
    
    debug_dir = Path("dump") / f"run_{time.strftime('%Y%m%d_%H%M%S')}"
    debug_dir.mkdir(parents=True, exist_ok=True)
    
    run_agent(goal, debug_dir)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
