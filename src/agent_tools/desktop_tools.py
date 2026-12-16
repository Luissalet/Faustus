"""Desktop control tools (FAUSTUS): the agent sees the screen and drives it.

Seven builtin tools that act on the machine the server runs on — the owner's
Windows desktop, where Faustus runs as an interactive user process:

    desktop_screenshot     capture a monitor or a region   (READ, feeds the model an image)
    desktop_list_windows   visible top-level windows        (READ)
    desktop_focus_window   bring a window to the front      (CONTROL)
    desktop_click          mouse click at a point           (CONTROL)
    desktop_type           type text (unicode)              (CONTROL)
    desktop_key            key combo like "ctrl+s"          (CONTROL)
    desktop_scroll         mouse wheel at a point           (CONTROL)

Every handler has the ``ask_user`` shape — ``async execute(content, ctx) ->
(desc, result)`` — and NEVER raises: an unsupported platform, a headless or
locked session (black capture), a bad argument, all come back as
``{"error": ..., "exit_code": 1}`` so the model gets a sentence instead of a
traceback.

Coordinates.  A screenshot is downscaled to ``agent_tool_image_max_px`` before
it reaches the model, so the pixels the model reasons about are NOT screen
pixels.  The capture remembers its geometry (origin + scale) in
``_last_capture``; ``desktop_click`` / ``desktop_scroll`` take coordinates in
*screenshot pixels of the last capture* by default and map them back
(``screen = origin + shot / scale``).  ``coords: "screen"`` bypasses the
mapping and ``coords: "relative"`` reads a 0-999 grid over the last capture,
the frame models trained for computer use also write
(`src/desktop_semantics/model_profile.py`).  Every screenshot result states the
screen size, the returned image size and the scale so the model can reason
about either frame.

Background first.  With ``desktop_background_first`` on (the default) a window
is captured from its own drawing, so one that is covered by others is still
read, and a left click is delivered to the control under the point through UI
Automation, leaving the person's pointer and focused window alone.  The mouse
is the fallback, and it never clicks a captured window that is covered.

Platforms.  Windows through ``ctypes`` (user32 / shcore) + Pillow's
``ImageGrab``; Linux/X11 through ``xdotool`` / ``wmctrl`` when installed (with
``mss`` or ``ImageGrab`` for capture); macOS captures through ``ImageGrab``
and drives input only when ``pyautogui`` is importable.  No new hard
dependency — ``mss`` and ``pyautogui`` are optional accelerators.

Gate.  The five CONTROL tools are ``ALWAYS_APPROVE_TOOLS``
(``src/tool_capabilities.py``): an approval card on every call unless
``desktop_control_mode`` is ``ask_task`` (normal scoped gate) or ``off``
(pruned from the offer, and refused here as well, belt and braces).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.tool_capabilities import (
    ALWAYS_APPROVE_TOOLS,
    desktop_control_mode,
)
from src.desktop_semantics import model_profile
from src.tool_images import encode_image, image_is_blank, image_max_px
from src.process_hidden import run_hidden

logger = logging.getLogger(__name__)


DESKTOP_CONTROL_TOOLS = frozenset(ALWAYS_APPROVE_TOOLS)
DESKTOP_READ_TOOLS = frozenset({"desktop_screenshot", "desktop_list_windows"})
DESKTOP_TOOLS = DESKTOP_READ_TOOLS | DESKTOP_CONTROL_TOOLS

_BUTTONS = ("left", "right", "double", "middle")
_MAX_TYPE_CHARS = 5000
_MAX_SCROLL_NOTCHES = 100
_focused_targets: Dict[str, Dict[str, Any]] = {}



#: Processes whose windows only MENTION a title (a browser tab or this very chat showing the app's name): when a title
#: matches several windows, these give way to the one window of the app itself.
_MENTION_PROCESSES = frozenset({"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe",
                                "arc.exe", "faustus.exe", "electron.exe"})


def _process_name(pid: Any) -> str:
    try:
        import psutil
        return str(psutil.Process(int(pid)).name() or "").lower()
    except Exception:  # noqa: BLE001 - unknown process: keep the window
        return ""


def prefer_app_windows(matches: List[Dict[str, Any]], process_name=_process_name) -> List[Dict[str, Any]]:
    """Several windows match a title (\"Quinn\" is the game and also the browser tab where Faustus talks about it): keep the
    windows that are not a browser, Faustus itself or this process. Returns ``matches`` unchanged when that would leave none."""
    import os
    own = os.getpid()
    kept = [w for w in matches
            if w.get("pid") != own and "faustus" not in str(w.get("title", "")).lower()
            and process_name(w.get("pid")) not in _MENTION_PROCESSES]
    return kept or matches


class DesktopError(Exception):
    """A user-facing failure: the message is what the model reads."""


# ── Key names ─────────────────────────────────────────────────────────────

_KEY_ALIASES = {
    "control": "ctrl", "ctl": "ctrl",
    "return": "enter",
    "esc": "escape",
    "del": "delete",
    "super": "win", "meta": "win", "windows": "win", "cmd": "win", "command": "win",
    "option": "alt",
    "pgup": "pageup", "page_up": "pageup", "pgdn": "pagedown", "page_down": "pagedown",
    "spacebar": "space",
    "bksp": "backspace", "back": "backspace",
    "ins": "insert",
    "arrowup": "up", "arrowdown": "down", "arrowleft": "left", "arrowright": "right",
    "printscreen": "print", "prtsc": "print",
}
_MODIFIERS = ("ctrl", "alt", "shift", "win")
_NAMED_KEYS = frozenset(
    _MODIFIERS + (
        "enter", "tab", "escape", "space", "backspace", "delete", "insert",
        "home", "end", "pageup", "pagedown", "up", "down", "left", "right",
        "capslock", "numlock", "print", "pause", "menu",
    ) + tuple(f"f{i}" for i in range(1, 25))
)


def parse_key_combo(combo: Any) -> List[str]:
    """``"Ctrl+Shift+S"`` -> ``["ctrl", "shift", "s"]`` (canonical names).

    Modifiers first (in the order given), then exactly one key: a named key
    or a single printable character.  Raises ``DesktopError`` on anything
    else so the model gets told what was wrong.
    """
    raw = str(combo or "").strip()
    if not raw:
        raise DesktopError("desktop_key needs a `combo` like \"ctrl+s\", \"alt+tab\" or \"enter\".")
    compact = raw.replace(" ", "").lower()
    if compact == "+":
        parts = ["+"]
    elif compact.endswith("++"):
        # "ctrl++" — the literal plus key with modifiers.
        parts = [p for p in compact[:-2].split("+") if p] + ["+"]
    else:
        parts = compact.split("+")
        if any(p == "" for p in parts):
            raise DesktopError(
                f"desktop_key: combo {raw!r} has an empty key part — write it like \"ctrl+s\" or \"alt+tab\"."
            )
    keys = [_KEY_ALIASES.get(p, p) for p in parts]
    mods = [k for k in keys if k in _MODIFIERS]
    rest = [k for k in keys if k not in _MODIFIERS]
    if len(rest) != 1:
        raise DesktopError(
            f"desktop_key: combo {raw!r} must have exactly one non-modifier key "
            "(e.g. \"ctrl+shift+s\", \"alt+f4\", \"enter\")."
        )
    key = rest[0]
    if key not in _NAMED_KEYS and len(key) != 1:
        raise DesktopError(
            f"desktop_key: unknown key {key!r}. Use a single character or one of: "
            + ", ".join(sorted(k for k in _NAMED_KEYS if k not in _MODIFIERS))
        )
    return mods + [key]


# ── Backend abstraction ───────────────────────────────────────────────────

class DesktopBackend:
    """Platform access. Every method may raise ``DesktopError``."""

    name = "abstract"

    def available(self) -> Tuple[bool, str]:
        return False, "desktop control is not supported on this platform"

    def screen_size(self) -> Tuple[int, int]:
        raise DesktopError("screen size unavailable")

    def list_monitors(self) -> List[Dict[str, Any]]:
        w, h = self.screen_size()
        return [{"index": 0, "left": 0, "top": 0, "width": w, "height": h, "primary": True}]

    def grab(self, region: Tuple[int, int, int, int]):
        raise DesktopError("screen capture unavailable")

    def grab_window(self, handle: int):
        """The window's own drawing, even when others cover it, or None when this platform cannot."""
        return None

    def top_window_at(self, x: int, y: int) -> Optional[int]:
        """Handle of the top-level window at a screen point, or None when it cannot be told."""
        return None

    def list_windows(self) -> List[Dict[str, Any]]:
        raise DesktopError("window listing unavailable")

    def focus_window(self, title: str) -> Dict[str, Any]:
        raise DesktopError("window focus unavailable")

    def click(self, x: int, y: int, button: str) -> None:
        raise DesktopError("mouse input unavailable")

    def type_text(self, text: str) -> None:
        raise DesktopError("keyboard input unavailable")

    def key_combo(self, keys: Sequence[str]) -> None:
        raise DesktopError("keyboard input unavailable")

    def scroll(self, x: int, y: int, dy: int) -> None:
        raise DesktopError("mouse input unavailable")

    def semantic(self):
        """ADP-08 optional capability: a `desktop_semantics` backend
        (`src/desktop_semantics/`) for THIS platform, or ``None`` when there
        isn't one. The base class has none — every existing subclass keeps
        working with zero semantic support until it opts in, and
        `desktop_snapshot`/`desktop_find`/`desktop_act`
        (`src/agent_tools/desktop_semantic_tools.py`) treat ``None`` as
        "not available on this platform", never as an error to surface as a
        crash."""
        return None


class UnsupportedBackend(DesktopBackend):
    name = "unsupported"

    def __init__(self, reason: str):
        self.reason = reason

    def available(self) -> Tuple[bool, str]:
        return False, self.reason

    def _fail(self, *_a, **_k):
        raise DesktopError(self.reason)

    screen_size = grab = list_windows = focus_window = click = type_text = key_combo = scroll = _fail  # type: ignore[assignment]


def _grab_with_pillow(region: Tuple[int, int, int, int], all_screens: bool):
    from PIL import ImageGrab

    left, top, w, h = region
    bbox = (left, top, left + w, top + h)
    try:
        if all_screens:
            return ImageGrab.grab(bbox=bbox, all_screens=True)
        return ImageGrab.grab(bbox=bbox)
    except TypeError:
        return ImageGrab.grab(bbox=bbox)


def _grab_with_mss(region: Tuple[int, int, int, int]):
    """Optional accelerator: `mss` is faster and multi-monitor aware."""
    import mss  # noqa: F401 - optional
    from PIL import Image

    left, top, w, h = region
    with mss.mss() as sct:
        shot = sct.grab({"left": left, "top": top, "width": w, "height": h})
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def _grab(region: Tuple[int, int, int, int], all_screens: bool = True):
    try:
        return _grab_with_mss(region)
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001 - fall back to Pillow
        logger.debug("mss capture failed, using ImageGrab: %s", exc)
    return _grab_with_pillow(region, all_screens)


# ── Windows (ctypes) ──────────────────────────────────────────────────────

class WindowsBackend(DesktopBackend):
    name = "windows"

    _dpi_done = False

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        self.ctypes = ctypes
        self.wintypes = wintypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._set_dpi_awareness()

    # DPI: without this a 150 % display reports logical pixels while the
    # capture is physical pixels, so every click lands short.
    def _set_dpi_awareness(self) -> None:
        if WindowsBackend._dpi_done:
            return
        WindowsBackend._dpi_done = True
        try:
            shcore = self.ctypes.WinDLL("shcore")
            shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
            return
        except Exception:  # noqa: BLE001
            pass
        try:
            self.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass

    def available(self) -> Tuple[bool, str]:
        try:
            # A service / session-0 process has no interactive window station
            # and GetForegroundWindow / GetSystemMetrics report nothing useful.
            w, h = self.screen_size()
            if w <= 0 or h <= 0:
                return False, "no interactive desktop (screen size is 0x0 — is Faustus running as a service?)"
        except Exception as exc:  # noqa: BLE001
            return False, f"desktop unavailable: {exc}"
        return True, ""

    def screen_size(self) -> Tuple[int, int]:
        SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79
        w = int(self.user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        h = int(self.user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        if w <= 0 or h <= 0:
            w = int(self.user32.GetSystemMetrics(0))
            h = int(self.user32.GetSystemMetrics(1))
        return w, h

    def list_monitors(self) -> List[Dict[str, Any]]:
        ctypes, wintypes = self.ctypes, self.wintypes
        monitors: List[Dict[str, Any]] = []

        class MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        MonitorEnumProc = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
        )

        def _cb(hmon, _hdc, _rect, _lparam):
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(MONITORINFO)
            if self.user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                r = info.rcMonitor
                monitors.append({
                    "index": len(monitors),
                    "left": int(r.left), "top": int(r.top),
                    "width": int(r.right - r.left), "height": int(r.bottom - r.top),
                    "primary": bool(info.dwFlags & 1),
                })
            return True

        try:
            self.user32.EnumDisplayMonitors(None, None, MonitorEnumProc(_cb), 0)
        except Exception as exc:  # noqa: BLE001
            logger.debug("EnumDisplayMonitors failed: %s", exc)
        if not monitors:
            return super().list_monitors()
        # Primary first so `monitor: 0` is the main screen.
        monitors.sort(key=lambda m: (not m["primary"], m["left"], m["top"]))
        for i, m in enumerate(monitors):
            m["index"] = i
        return monitors

    def grab(self, region: Tuple[int, int, int, int]):
        return _grab(region, all_screens=True)

    def grab_window(self, handle: int):
        """`PrintWindow` into an off-screen bitmap: no focus change, and a covered window is drawn whole. A minimized
        window or one that does not answer gives None and the caller captures the screen instead."""
        ctypes, wintypes = self.ctypes, self.wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        for fn, restype, argtypes in (
            (user32.GetWindowDC, wintypes.HDC, (wintypes.HWND,)),
            (user32.ReleaseDC, ctypes.c_int, (wintypes.HWND, wintypes.HDC)),
            (user32.PrintWindow, wintypes.BOOL, (wintypes.HWND, wintypes.HDC, wintypes.UINT)),
            (gdi32.CreateCompatibleDC, wintypes.HDC, (wintypes.HDC,)),
            (gdi32.CreateCompatibleBitmap, wintypes.HBITMAP, (wintypes.HDC, ctypes.c_int, ctypes.c_int)),
            (gdi32.SelectObject, wintypes.HGDIOBJ, (wintypes.HDC, wintypes.HGDIOBJ)),
            (gdi32.DeleteObject, wintypes.BOOL, (wintypes.HGDIOBJ,)),
            (gdi32.DeleteDC, wintypes.BOOL, (wintypes.HDC,)),
            (gdi32.GetDIBits, ctypes.c_int, (wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                                             ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT)),
        ):
            fn.restype, fn.argtypes = restype, argtypes
        hwnd = wintypes.HWND(int(handle))
        if user32.IsIconic(hwnd):
            return None
        left, top, right, bottom = self._window_rect(hwnd)
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            return None
        window_dc = user32.GetWindowDC(hwnd)
        if not window_dc:
            return None
        memory_dc = gdi32.CreateCompatibleDC(window_dc)
        bitmap = gdi32.CreateCompatibleBitmap(window_dc, width, height)
        try:
            previous = gdi32.SelectObject(memory_dc, bitmap)
            PW_RENDERFULLCONTENT = 2
            drawn = user32.PrintWindow(hwnd, memory_dc, PW_RENDERFULLCONTENT)
            gdi32.SelectObject(memory_dc, previous)
            if not drawn:
                return None
            header = (ctypes.c_uint32 * 10)()
            header[0] = 40
            header[1] = width
            header[2] = ctypes.c_uint32(-height).value  # top-down rows
            header[3] = 1 | (32 << 16)
            pixels = ctypes.create_string_buffer(width * height * 4)
            if gdi32.GetDIBits(memory_dc, bitmap, 0, height, pixels, header, 0) != height:
                return None
        finally:
            gdi32.DeleteObject(bitmap)
            gdi32.DeleteDC(memory_dc)
            user32.ReleaseDC(hwnd, window_dc)
        from PIL import Image
        return Image.frombuffer("RGB", (width, height), pixels, "raw", "BGRX", 0, 1).copy()

    def top_window_at(self, x: int, y: int) -> Optional[int]:
        ctypes, wintypes = self.ctypes, self.wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.WindowFromPoint.argtypes, user32.WindowFromPoint.restype = (wintypes.POINT,), wintypes.HWND
        user32.GetAncestor.argtypes, user32.GetAncestor.restype = (wintypes.HWND, wintypes.UINT), wintypes.HWND
        found = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
        if not found:
            return None
        GA_ROOT = 2
        return int(user32.GetAncestor(found, GA_ROOT) or found)

    # -- windows --
    def _window_title(self, hwnd) -> str:
        length = int(self.user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buf = self.ctypes.create_unicode_buffer(length + 1)
        self.user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value

    def _window_rect(self, hwnd) -> List[int]:
        rect = self.wintypes.RECT()
        self.user32.GetWindowRect(hwnd, self.ctypes.byref(rect))
        return [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)]

    def list_windows(self) -> List[Dict[str, Any]]:
        ctypes, wintypes = self.ctypes, self.wintypes
        EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        foreground = self.user32.GetForegroundWindow()
        out: List[Dict[str, Any]] = []

        def _cb(hwnd, _lparam):
            try:
                if not self.user32.IsWindowVisible(hwnd):
                    return True
                title = self._window_title(hwnd)
                if not title:
                    return True
                out.append({
                    "title": title,
                    "handle": int(hwnd),
                    "hwnd": int(hwnd),
                    "rect": self._window_rect(hwnd),
                    "foreground": int(hwnd) == int(foreground),
                })
                try:
                    import psutil
                    pid = wintypes.DWORD()
                    get_window_pid = self.user32.GetWindowThreadProcessId
                    get_window_pid.argtypes = (wintypes.HWND, self.ctypes.POINTER(wintypes.DWORD))
                    get_window_pid.restype = wintypes.DWORD
                    get_window_pid(hwnd, self.ctypes.byref(pid))
                    out[-1]["pid"] = int(pid.value)
                    out[-1]["create_time"] = float(psutil.Process(int(pid.value)).create_time())
                except Exception:  # noqa: BLE001 - omit targetability if identity cannot be established
                    pass
            except Exception:  # noqa: BLE001 - keep enumerating
                pass
            return True

        self.user32.EnumWindows(EnumWindowsProc(_cb), 0)
        return out

    def focus_window(self, title: str) -> Dict[str, Any]:
        needle = title.lower()
        windows = self.list_windows()
        matches = [w for w in windows if needle == w["title"].lower()]
        if not matches:
            matches = [w for w in windows if needle in w["title"].lower()]
        if not matches:
            raise DesktopError(f"no visible window title contains {title!r}")
        if len(matches) > 1:
            matches = prefer_app_windows(matches)
        if len(matches) != 1:
            listing = "; ".join(repr(w["title"]) for w in matches[:8])
            raise DesktopError(f"ambiguous window title {title!r}: {len(matches)} windows match ({listing}). "
                               "Call desktop_focus_window again with the full title of the one you mean.")
        target = matches[0]
        return self.focus_target(target)

    def focus_target(self, target: Dict[str, Any]) -> Dict[str, Any]:
        current = next((w for w in self.list_windows() if w["handle"] == target["handle"] and w["title"] == target["title"]), None)
        if current is None:
            raise DesktopError("The selected window changed or closed. List windows and select it again.")
        hwnd = self.wintypes.HWND(target["handle"])
        SW_RESTORE = 9
        try:
            if self.user32.IsIconic(hwnd):
                self.user32.ShowWindow(hwnd, SW_RESTORE)
            # Windows refuses SetForegroundWindow from a background process
            # unless the caller "owns" the input; a synthetic ALT press is
            # the documented workaround.
            # Activation is asynchronous and the first request after another
            # app had the foreground is often ignored: retry a few times and
            # wait for it instead of failing on the first check.
            ok = False
            for _attempt in range(4):
                self._send_key_vk(0x12, up=False)
                self._send_key_vk(0x12, up=True)
                ok = bool(self.user32.SetForegroundWindow(hwnd)) or ok
                try:
                    self.user32.BringWindowToTop(hwnd)
                except Exception:  # noqa: BLE001 - best effort
                    pass
                for _ in range(10):
                    if int(self.user32.GetForegroundWindow() or 0) == target["handle"]:
                        return target
                    time.sleep(0.05)
        except Exception as exc:  # noqa: BLE001
            raise DesktopError(f"could not focus {target['title']!r}: {exc}") from exc
        if not ok:
            raise DesktopError(f"Windows refused to bring {target['title']!r} to the foreground")
        raise DesktopError("The selected window did not receive focus; input was not sent.")

    # -- input (SendInput) --
    def _input_structs(self):
        ctypes, wintypes = self.ctypes, self.wintypes
        if getattr(self, "_INPUT", None) is not None:
            return self._INPUT, self._MOUSEINPUT, self._KEYBDINPUT

        ULONG_PTR = ctypes.c_size_t

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

        class HARDWAREINPUT(ctypes.Structure):
            _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

        class _U(ctypes.Union):
            _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

        class INPUT(ctypes.Structure):
            _anonymous_ = ("u",)
            _fields_ = [("type", wintypes.DWORD), ("u", _U)]

        self._INPUT, self._MOUSEINPUT, self._KEYBDINPUT = INPUT, MOUSEINPUT, KEYBDINPUT
        return INPUT, MOUSEINPUT, KEYBDINPUT

    def _send(self, inputs: list) -> None:
        INPUT, _, _ = self._input_structs()
        arr = (INPUT * len(inputs))(*inputs)
        sent = self.user32.SendInput(len(inputs), arr, self.ctypes.sizeof(INPUT))
        if int(sent) != len(inputs):
            err = self.ctypes.get_last_error()
            raise DesktopError(f"SendInput delivered {sent}/{len(inputs)} events (error {err})")

    def _mouse_input(self, flags: int, data: int = 0, dx: int = 0, dy: int = 0):
        INPUT, MOUSEINPUT, _ = self._input_structs()
        inp = INPUT()
        inp.type = 0  # INPUT_MOUSE
        inp.mi = MOUSEINPUT(dx, dy, data, flags, 0, 0)
        return inp

    def _key_input(self, vk: int = 0, scan: int = 0, flags: int = 0):
        INPUT, _, KEYBDINPUT = self._input_structs()
        inp = INPUT()
        inp.type = 1  # INPUT_KEYBOARD
        inp.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
        return inp

    def _send_key_vk(self, vk: int, up: bool) -> None:
        KEYEVENTF_KEYUP = 0x0002
        self._send([self._key_input(vk=vk, flags=KEYEVENTF_KEYUP if up else 0)])

    def click(self, x: int, y: int, button: str) -> None:
        MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
        MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
        MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
        if not self.user32.SetCursorPos(int(x), int(y)):
            raise DesktopError(f"SetCursorPos({x}, {y}) failed")
        if button == "right":
            seq = [(MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP)]
        elif button == "middle":
            seq = [(MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP)]
        elif button == "double":
            seq = [(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)] * 2
        else:
            seq = [(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)]
        events = []
        for down, up in seq:
            events.append(self._mouse_input(down))
            events.append(self._mouse_input(up))
        self._send(events)

    def scroll(self, x: int, y: int, dy: int) -> None:
        MOUSEEVENTF_WHEEL = 0x0800
        WHEEL_DELTA = 120
        self.user32.SetCursorPos(int(x), int(y))
        # dy > 0 scrolls DOWN (browser deltaY convention); Windows' wheel
        # delta is positive when the wheel rolls AWAY from the user (= up).
        amount = -int(dy) * WHEEL_DELTA
        self._send([self._mouse_input(MOUSEEVENTF_WHEEL, data=amount & 0xFFFFFFFF)])

    def type_text(self, text: str) -> None:
        KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0002, 0x0004
        VK_RETURN, VK_TAB = 0x0D, 0x09
        events = []
        for ch in text:
            if ch in ("\r",):
                continue
            if ch == "\n":
                events.append(self._key_input(vk=VK_RETURN))
                events.append(self._key_input(vk=VK_RETURN, flags=KEYEVENTF_KEYUP))
                continue
            if ch == "\t":
                events.append(self._key_input(vk=VK_TAB))
                events.append(self._key_input(vk=VK_TAB, flags=KEYEVENTF_KEYUP))
                continue
            # UTF-16 code units: astral characters (emoji) are two events each.
            for unit in _utf16_units(ch):
                events.append(self._key_input(scan=unit, flags=KEYEVENTF_UNICODE))
                events.append(self._key_input(scan=unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
        # SendInput in chunks: very long arrays are rejected on some builds.
        for i in range(0, len(events), 200):
            self._send(events[i:i + 200])

    _VK = {
        "ctrl": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B,
        "enter": 0x0D, "tab": 0x09, "escape": 0x1B, "space": 0x20, "backspace": 0x08,
        "delete": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23, "pageup": 0x21,
        "pagedown": 0x22, "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
        "capslock": 0x14, "numlock": 0x90, "print": 0x2C, "pause": 0x13, "menu": 0x5D,
        **{f"f{i}": 0x6F + i for i in range(1, 25)},
    }

    def _vk_for(self, key: str) -> int:
        if key in self._VK:
            return self._VK[key]
        self.user32.VkKeyScanW.restype = self.ctypes.c_short
        code = int(self.user32.VkKeyScanW(self.ctypes.c_wchar(key)))
        if code == -1:
            raise DesktopError(f"no virtual key for {key!r} on this keyboard layout")
        return code & 0xFF

    def key_combo(self, keys: Sequence[str]) -> None:
        KEYEVENTF_KEYUP = 0x0002
        vks = [self._vk_for(k) for k in keys]
        events = [self._key_input(vk=vk) for vk in vks]
        events += [self._key_input(vk=vk, flags=KEYEVENTF_KEYUP) for vk in reversed(vks)]
        self._send(events)

    def semantic(self):
        # ADP-09: lazy — `windows_uia` only imports `pywinauto` inside its
        # own methods, so building this object costs nothing when the
        # optional dependency is missing; `available()` on the returned
        # backend is what actually probes for it.
        if getattr(self, "_semantic", None) is None:
            from src.desktop_semantics.windows_uia import WindowsUiaSemanticBackend

            self._semantic = WindowsUiaSemanticBackend()
        return self._semantic


def _utf16_units(ch: str) -> List[int]:
    data = ch.encode("utf-16-le")
    return [int.from_bytes(data[i:i + 2], "little") for i in range(0, len(data), 2)]


# ── Linux / X11 (xdotool, wmctrl) ─────────────────────────────────────────

class LinuxBackend(DesktopBackend):
    name = "linux"

    def __init__(self):
        self.xdotool = shutil.which("xdotool")
        self.wmctrl = shutil.which("wmctrl")

    def available(self) -> Tuple[bool, str]:
        # Capture needs only a display; input additionally needs xdotool, which
        # each input method checks so a box without it can still screenshot.
        if not os.environ.get("DISPLAY"):
            return False, "no X display (DISPLAY is not set — headless session or Wayland without XWayland)"
        return True, ""

    def _need_xdotool(self) -> str:
        if not self.xdotool:
            raise DesktopError("xdotool is not installed (apt install xdotool) — needed for desktop input on Linux")
        return self.xdotool

    def _run(self, *args: str, timeout: float = 10.0) -> str:
        try:
            proc = run_hidden(list(args), capture_output=True, text=True, timeout=timeout, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DesktopError(f"{args[0]} failed: {exc}") from exc
        if proc.returncode != 0:
            raise DesktopError(f"{' '.join(args[:2])} failed: {(proc.stderr or proc.stdout).strip()[:300]}")
        return proc.stdout

    def screen_size(self) -> Tuple[int, int]:
        if self.xdotool:
            out = self._run(self.xdotool, "getdisplaygeometry").split()
            if len(out) >= 2:
                return int(out[0]), int(out[1])
        from PIL import ImageGrab

        return ImageGrab.grab().size

    def grab(self, region: Tuple[int, int, int, int]):
        return _grab(region, all_screens=False)

    def list_windows(self) -> List[Dict[str, Any]]:
        xdotool = self._need_xdotool()
        active = ""
        try:
            active = self._run(xdotool, "getactivewindow").strip()
        except DesktopError:
            pass
        out: List[Dict[str, Any]] = []
        if self.wmctrl:
            for line in self._run(self.wmctrl, "-lG").splitlines():
                parts = line.split(None, 7)
                if len(parts) < 8:
                    continue
                wid, _desk, x, y, w, h, _host, title = parts
                try:
                    handle = int(wid, 16)
                    out.append({
                        "title": title.strip(), "handle": handle,
                        "rect": [int(x), int(y), int(x) + int(w), int(y) + int(h)],
                        "foreground": bool(active) and int(active) == handle,
                    })
                except ValueError:
                    continue
            return out
        ids = self._run(xdotool, "search", "--onlyvisible", "--name", "").split()
        for wid in ids:
            try:
                title = self._run(xdotool, "getwindowname", wid).strip()
            except DesktopError:
                continue
            if not title:
                continue
            out.append({"title": title, "handle": int(wid), "rect": [], "foreground": active == wid})
        return out

    def focus_window(self, title: str) -> Dict[str, Any]:
        needle = title.lower()
        matches = [w for w in self.list_windows() if needle in w["title"].lower()]
        if not matches:
            raise DesktopError(f"no visible window title contains {title!r}")
        target = matches[0]
        self._run(self._need_xdotool(), "windowactivate", "--sync", str(target["handle"]))
        return target

    def click(self, x: int, y: int, button: str) -> None:
        code = {"left": "1", "middle": "2", "right": "3", "double": "1"}[button]
        args = [self._need_xdotool(), "mousemove", str(x), str(y), "click"]
        if button == "double":
            args += ["--repeat", "2", "--delay", "80"]
        args.append(code)
        self._run(*args)

    def type_text(self, text: str) -> None:
        self._run(self._need_xdotool(), "type", "--delay", "12", "--", text, timeout=60)

    _X_KEYS = {"ctrl": "ctrl", "alt": "alt", "shift": "shift", "win": "super", "enter": "Return",
               "tab": "Tab", "escape": "Escape", "space": "space", "backspace": "BackSpace",
               "delete": "Delete", "insert": "Insert", "home": "Home", "end": "End",
               "pageup": "Prior", "pagedown": "Next", "up": "Up", "down": "Down", "left": "Left",
               "right": "Right", "capslock": "Caps_Lock", "numlock": "Num_Lock", "print": "Print",
               "pause": "Pause", "menu": "Menu", "+": "plus"}

    def key_combo(self, keys: Sequence[str]) -> None:
        combo = "+".join(self._X_KEYS.get(k, k.upper() if k.startswith("f") and k[1:].isdigit() else k) for k in keys)
        self._run(self._need_xdotool(), "key", "--", combo)

    def scroll(self, x: int, y: int, dy: int) -> None:
        button = "5" if dy > 0 else "4"
        self._run(self._need_xdotool(), "mousemove", str(x), str(y), "click", "--repeat", str(abs(int(dy))), "--delay", "30", button)


# ── macOS (ImageGrab + optional pyautogui) ────────────────────────────────

class MacBackend(DesktopBackend):
    name = "macos"

    def __init__(self):
        try:
            import pyautogui  # noqa: F401 - optional
            self.pyautogui = pyautogui
        except Exception:  # noqa: BLE001
            self.pyautogui = None

    def available(self) -> Tuple[bool, str]:
        return True, ""

    def _need_input(self):
        if self.pyautogui is None:
            raise DesktopError("desktop input on macOS needs the optional `pyautogui` package (pip install pyautogui)")
        return self.pyautogui

    def screen_size(self) -> Tuple[int, int]:
        if self.pyautogui is not None:
            w, h = self.pyautogui.size()
            return int(w), int(h)
        from PIL import ImageGrab

        return ImageGrab.grab().size

    def grab(self, region: Tuple[int, int, int, int]):
        return _grab(region, all_screens=False)

    def list_windows(self) -> List[Dict[str, Any]]:
        raise DesktopError("window listing is not supported on macOS yet")

    def focus_window(self, title: str) -> Dict[str, Any]:
        raise DesktopError("window focus is not supported on macOS yet")

    def click(self, x: int, y: int, button: str) -> None:
        pg = self._need_input()
        if button == "double":
            pg.doubleClick(x, y)
        else:
            pg.click(x, y, button=button)

    def type_text(self, text: str) -> None:
        self._need_input().write(text, interval=0.01)

    def key_combo(self, keys: Sequence[str]) -> None:
        pg = self._need_input()
        mapped = [{"win": "command", "escape": "esc", "pageup": "pgup", "pagedown": "pgdn"}.get(k, k) for k in keys]
        pg.hotkey(*mapped)

    def scroll(self, x: int, y: int, dy: int) -> None:
        self._need_input().scroll(-int(dy), x=x, y=y)


# ── Backend selection ─────────────────────────────────────────────────────

_backend: Optional[DesktopBackend] = None
_backend_lock = threading.Lock()


def _make_backend() -> DesktopBackend:
    system = platform.system()
    try:
        if system == "Windows" or sys.platform.startswith("win"):
            return WindowsBackend()
        if system == "Linux":
            return LinuxBackend()
        if system == "Darwin":
            return MacBackend()
    except Exception as exc:  # noqa: BLE001 - never let backend setup raise
        return UnsupportedBackend(f"desktop backend failed to initialise on {system}: {exc}")
    return UnsupportedBackend(f"desktop control is not supported on {system or 'this platform'}")


def get_backend() -> DesktopBackend:
    """The process-wide platform backend (tests monkeypatch this)."""
    global _backend
    with _backend_lock:
        if _backend is None:
            _backend = _make_backend()
        return _backend


def desktop_availability() -> Tuple[bool, str]:
    """Cheap, structural: can desktop tools work in this process at all?
    Used by the tool preflight to keep impossible tools off the offer."""
    try:
        return get_backend().available()
    except Exception as exc:  # noqa: BLE001
        return False, f"desktop backend unavailable: {exc}"


# ── Capture geometry (screenshot pixels -> screen pixels) ─────────────────

_capture_lock = threading.Lock()
_last_capture: Dict[str, Any] = {}


def reset_capture_state() -> None:
    with _capture_lock:
        _last_capture.clear()


def _remember_capture(origin: Tuple[int, int], scale: float, image_size: Tuple[int, int],
                      screen_size: Tuple[int, int], window: Optional[Dict[str, Any]] = None) -> None:
    with _capture_lock:
        _last_capture.clear()
        if window:
            _last_capture["window"] = dict(window)
        _last_capture.update({
            "origin": (int(origin[0]), int(origin[1])),
            "scale": float(scale),
            "image_size": (int(image_size[0]), int(image_size[1])),
            "screen_size": (int(screen_size[0]), int(screen_size[1])),
        })


def map_to_screen(x: float, y: float, coords: str) -> Tuple[int, int, str]:
    """Return ``(screen_x, screen_y, frame_note)`` for a tool coordinate.

    ``coords="screenshot"`` (default) maps through the last capture's origin
    and scale; with no capture yet it is the screen frame.  ``"screen"`` is
    taken as-is.  ``"relative"`` is the 0-999 grid over the last capture.
    """
    with _capture_lock:
        capture = dict(_last_capture)
    if coords == "relative":
        if not capture:
            raise DesktopError("coords=\"relative\" is a grid over the last capture: call desktop_screenshot first.")
        if not (0 <= x < model_profile.GRID and 0 <= y < model_profile.GRID):
            raise DesktopError(f"relative coordinates go from 0 to {model_profile.GRID - 1}, got ({x}, {y}).")
        x, y = model_profile.relative_to_image(x, y, capture["image_size"])
    if coords == "screen" or not capture:
        return int(round(x)), int(round(y)), "screen pixels"
    ox, oy = capture["origin"]
    scale = capture["scale"] or 1.0
    if coords == "relative":
        return (int(round(ox + x / scale)), int(round(oy + y / scale)),
                f"0-999 grid over the last capture (origin {ox},{oy}) -> screen")
    sx = int(round(ox + x / scale))
    sy = int(round(oy + y / scale))
    return sx, sy, f"screenshot pixels (scale {scale:.4g}, origin {ox},{oy}) -> screen"


# ── Argument helpers ──────────────────────────────────────────────────────

def _parse_args(content: Any) -> Dict[str, Any]:
    raw = (content or "").strip() if isinstance(content, str) else content
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {"_raw": str(raw)}
    return parsed if isinstance(parsed, dict) else {"_raw": parsed}


def _int_arg(args: Dict[str, Any], key: str, *, required: bool = True, default: Optional[int] = None) -> Optional[int]:
    value = args.get(key, None)
    if value is None or value == "":
        if required:
            raise DesktopError(f"missing integer argument `{key}`")
        return default
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        raise DesktopError(f"argument `{key}` must be a number, got {value!r}") from None


def _error(tool: str, message: str) -> Tuple[str, Dict[str, Any]]:
    return f"{tool}: failed", {"error": f"{tool}: {message}", "exit_code": 1}


def _control_mode_guard(tool: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    if tool in DESKTOP_CONTROL_TOOLS and desktop_control_mode() == "off":
        return _error(tool, "desktop control is disabled (setting desktop_control_mode=off). "
                            "Do not call desktop input tools again in this turn.")
    return None


def _primary_monitor_centre(backend: DesktopBackend) -> Tuple[int, int]:
    """Centre of the primary monitor (the first listed one when none is
    flagged). ``screen_size() // 2`` was the centre of the VIRTUAL screen
    without its origin: with a second monitor left of the primary the virtual
    screen starts at x=-1920, so the "centre" landed on the primary's edge or,
    with the primary on the right, outside every monitor."""
    try:
        monitors = [m for m in backend.list_monitors() if int(m.get("width", 0)) > 0 and int(m.get("height", 0)) > 0]
    except Exception:  # noqa: BLE001 - no monitor list: fall back to the plain size
        monitors = []
    if monitors:
        primary = next((m for m in monitors if m.get("primary")), monitors[0])
        return (int(primary["left"]) + int(primary["width"]) // 2,
                int(primary["top"]) + int(primary["height"]) // 2)
    screen_w, screen_h = backend.screen_size()
    return screen_w // 2, screen_h // 2


def _foreground_window_title(backend: DesktopBackend) -> Optional[str]:
    """The title of whichever window is currently in the foreground, or
    ``None`` when it cannot be determined -- used only by the DESK-01
    allowlist check, which fails open on ``None`` (see
    `desktop_control_session.check_focus_authorized`)."""
    try:
        windows = backend.list_windows()
    except Exception:  # noqa: BLE001 - best effort; the caller fails open
        return None
    for window in windows:
        if window.get("foreground"):
            return window.get("title")
    return None


def _screen_hash(backend: DesktopBackend) -> str:
    """sha256 of a full-screen capture, for the DESK-01 audit trail's
    before/after fields. Best effort: any capture failure yields "" rather
    than interrupting the action it is only observing."""
    try:
        width, height = backend.screen_size()
        image = backend.grab((0, 0, width, height))
        if image is None:
            return ""
        return hashlib.sha256(image.tobytes()).hexdigest()
    except Exception:  # noqa: BLE001 - audit capture must never break the action
        return ""


def _check_on_screen(backend: DesktopBackend, x: int, y: int) -> None:
    try:
        monitors = backend.list_monitors()
    except Exception:  # noqa: BLE001 - cannot verify, let the platform decide
        return
    for m in monitors:
        if m["left"] <= x < m["left"] + m["width"] and m["top"] <= y < m["top"] + m["height"]:
            return
    geometry = "; ".join(
        "{}x{} at {},{}".format(m["width"], m["height"], m["left"], m["top"]) for m in monitors
    )
    raise DesktopError(
        f"point ({x}, {y}) is outside every monitor ({geometry}). "
        "Take a fresh desktop_screenshot and use its pixel coordinates."
    )


# ── Handlers ──────────────────────────────────────────────────────────────

class DesktopTool:
    """One handler per tool name, all with the ``ask_user`` signature."""

    def __init__(self, name: str):
        if name not in DESKTOP_TOOLS:
            raise ValueError(f"unknown desktop tool {name!r}")
        self.name = name

    async def execute(self, content, ctx):
        try:
            return await self._execute(content, ctx)
        except DesktopError as exc:
            return _error(self.name, str(exc))
        except Exception as exc:  # noqa: BLE001 - tools never raise
            logger.warning("%s failed: %s", self.name, exc, exc_info=True)
            return _error(self.name, f"{type(exc).__name__}: {exc}")

    async def _execute(self, content, ctx):
        args = model_profile.normalize_args(self.name, _parse_args(content))
        guard = _control_mode_guard(self.name)
        if guard is not None:
            return guard
        backend = get_backend()
        ok, reason = backend.available()
        if not ok:
            raise DesktopError(reason)
        handler = getattr(self, "_" + self.name[len("desktop_"):])
        session = str((ctx or {}).get("session_id") or "")
        if isinstance(backend, WindowsBackend):
            from src.desktop_control_session import ensure_indicator
            await ensure_indicator()
        if isinstance(backend, WindowsBackend) and self.name in {"desktop_key", "desktop_type"}:
            target = _focused_targets.get(session)
            if not target:
                raise DesktopError("Select the intended window with desktop_focus_window before sending keyboard input.")
            # Approval and progress UI can steal focus between tools. Reacquire
            # the observed handle after approval, immediately before SendInput.
            backend.focus_target(target)

        # DESK-01: both opt-in (see src/desktop_control_session.py) -- a
        # session with no allowlist/audit configured takes neither branch, so
        # this changes nothing for the default, unconfigured case.
        from src.desktop_control_session import audit_enabled, check_focus_authorized, get_allowlist
        is_control_action = self.name in DESKTOP_CONTROL_TOOLS and self.name != "desktop_focus_window"
        if is_control_action:
            allowlist = get_allowlist(session)
            if allowlist:
                reason = check_focus_authorized(_foreground_window_title(backend), allowlist)
                if reason:
                    raise DesktopError(reason)
        audit_active = self.name in DESKTOP_CONTROL_TOOLS and audit_enabled(session)
        before_hash = _screen_hash(backend) if audit_active else ""

        result = handler(args, backend)
        if self.name == "desktop_focus_window" and result[1].get("window"):
            _focused_targets[session] = dict(result[1]["window"])

        if audit_active:
            from src.desktop_control_session import record_action
            record_action(session, self.name, before_hash=before_hash, after_hash=_screen_hash(backend))
        return result

    # -- desktop_screenshot --
    def _screenshot(self, args: Dict[str, Any], backend: DesktopBackend):
        monitors = backend.list_monitors()
        screen_w, screen_h = backend.screen_size()
        monitor_index = _int_arg(args, "monitor", required=False, default=0) or 0
        region_arg = args.get("region")
        window_arg = str(args.get("window") or "").strip()
        captured_window: Optional[Dict[str, Any]] = None
        if window_arg and region_arg in (None, "", []):
            # Capture a window by (part of) its title: no rect arithmetic.
            wins = [w for w in backend.list_windows() if window_arg.lower() in str(w.get("title") or "").lower()]
            if not wins:
                raise DesktopError(f"no visible window title contains {window_arg!r}; see desktop_list_windows")
            captured_window = (prefer_app_windows(wins) if len(wins) > 1 else wins)[0]
            wl, wt, wr, wb = captured_window["rect"]
            region_arg = [wl, wt, wr - wl, wb - wt]
        if region_arg not in (None, "", []):
            if not isinstance(region_arg, (list, tuple)) or len(region_arg) != 4:
                raise DesktopError("`region` must be [x, y, width, height] in screen pixels")
            try:
                rx, ry, rw, rh = (int(round(float(v))) for v in region_arg)
            except (TypeError, ValueError):
                raise DesktopError("`region` must be four numbers [x, y, width, height]") from None
            if rw <= 0 or rh <= 0:
                raise DesktopError("`region` width and height must be positive")
            region = (rx, ry, rw, rh)
            label = f"region {rx},{ry} {rw}x{rh}"
        else:
            match = next((m for m in monitors if m.get("index") == monitor_index), None)
            if match is None:
                raise DesktopError(
                    f"monitor {monitor_index} does not exist; available: "
                    + ", ".join(f"{m['index']} ({m['width']}x{m['height']})" for m in monitors)
                )
            region = (match["left"], match["top"], match["width"], match["height"])
            label = f"monitor {monitor_index}"

        img = None
        own_drawing = False
        if captured_window is not None and model_profile.background_first():
            img = self._window_drawing(backend, captured_window, region)
            own_drawing = img is not None
        if img is None:
            img = backend.grab(region)
        if img is None:
            raise DesktopError("screen capture returned nothing")
        if image_is_blank(img):
            raise DesktopError(
                "the capture is blank (uniform colour) — the session is probably locked, "
                "headless, or Faustus is not running on the interactive desktop"
            )
        profile = model_profile.active_profile()
        b64, mime, info = encode_image(
            img, max_px=model_profile.capture_max_side(img.size[0], img.size[1], image_max_px(), profile))
        scale = float(info["scale"])
        _remember_capture((region[0], region[1]), scale, (info["width"], info["height"]), (screen_w, screen_h),
                          window=captured_window)

        src_w, src_h = info["source_width"], info["source_height"]
        lines = [
            f"Screenshot of {label}: captured {src_w}x{src_h} px, returned as {info['width']}x{info['height']} px "
            f"(scale {scale:.4g}). Screen (all monitors): {screen_w}x{screen_h} px.",
            "Coordinates for desktop_click / desktop_scroll: give x,y in pixels of THIS image "
            "(default coords=\"screenshot\"); they are mapped back to the screen automatically. "
            "Use coords=\"screen\" for raw screen pixels.",
        ]
        if len(monitors) > 1:
            lines.append("Monitors: " + "; ".join(
                f"{m['index']}: {m['width']}x{m['height']} at {m['left']},{m['top']}{' (primary)' if m.get('primary') else ''}"
                for m in monitors))
        if own_drawing:
            lines.append("This is the window's own drawing: it shows it whole even when other windows cover it.")
        note = model_profile.capture_note(profile)
        if note:
            lines.append(note)
        result: Dict[str, Any] = {
            "output": "\n".join(lines),
            "exit_code": 0,
            "images": [{"data": b64, "mimeType": mime}],
            "screenshot": f"data:{mime};base64,{b64}",
            "screen": {"width": screen_w, "height": screen_h},
            "image": {"width": info["width"], "height": info["height"]},
            "scale": scale,
            "monitor": monitor_index,
        }
        if region_arg not in (None, "", []):
            result["region"] = list(region)
        if captured_window is not None:
            result["window"] = {k: captured_window[k] for k in ("title", "hwnd", "pid", "create_time")
                                if k in captured_window}
            result["own_drawing"] = own_drawing
        return f"desktop_screenshot: {label}", result

    @staticmethod
    def _window_drawing(backend: DesktopBackend, window: Dict[str, Any], region: Tuple[int, int, int, int]):
        """The window drawn by itself, or None when that is not available or came out empty or with another size."""
        try:
            img = backend.grab_window(int(window["handle"]))
        except Exception as exc:  # noqa: BLE001 - the screen capture is always there
            logger.debug("window drawing failed: %s", exc)
            return None
        if img is None or tuple(img.size) != (region[2], region[3]) or image_is_blank(img):
            return None
        return img

    # -- desktop_list_windows --
    def _list_windows(self, args: Dict[str, Any], backend: DesktopBackend):
        windows = backend.list_windows()
        if not windows:
            return "desktop_list_windows: none", {"output": "No visible windows.", "exit_code": 0, "windows": []}
        lines = []
        for w in windows:
            rect = w.get("rect") or []
            geo = f" [{rect[0]},{rect[1]} {rect[2] - rect[0]}x{rect[3] - rect[1]}]" if len(rect) == 4 else ""
            mark = " * (foreground)" if w.get("foreground") else ""
            lines.append(f"- {w['title']}{geo}{mark}")
        return f"desktop_list_windows: {len(windows)} window(s)", {
            "output": f"{len(windows)} visible window(s):\n" + "\n".join(lines),
            "exit_code": 0,
            "windows": windows,
        }

    # -- desktop_focus_window --
    def _focus_window(self, args: Dict[str, Any], backend: DesktopBackend):
        title = str(args.get("title") or args.get("_raw") or "").strip()
        if not title:
            raise DesktopError("missing `title` (a substring of the window title)")
        target = backend.focus_window(title)
        return f"desktop_focus_window: {target['title'][:60]}", {
            "output": f"Focused window: {target['title']}",
            "exit_code": 0,
            "window": target,
        }

    # -- desktop_click --
    def _locate_text(self, args: Dict[str, Any], backend: DesktopBackend) -> Dict[str, Any]:
        """Find `text` on screen with local OCR; the chosen match in screen pixels."""
        from src import screen_ocr

        query = str(args.get("text") or "").strip()
        if not screen_ocr.available():
            raise DesktopError("clicking by text needs local OCR (pip install rapidocr_onnxruntime): "
                               + screen_ocr.unavailable_reason())
        window = str(args.get("window") or "").strip()
        chosen: Optional[Dict[str, Any]] = None
        if window:
            wins = [w for w in backend.list_windows() if window.lower() in str(w.get("title") or "").lower()]
            if not wins:
                raise DesktopError(f"no visible window title contains {window!r}; see desktop_list_windows")
            chosen = (prefer_app_windows(wins) if len(wins) > 1 else wins)[0]
            left, top, right, bottom = chosen["rect"]
            regions = [(left, top, right - left, bottom - top)]
        else:
            regions = [(m["left"], m["top"], m["width"], m["height"]) for m in backend.list_monitors()]
        candidates: List[Dict[str, Any]] = []
        for region in regions:
            img = self._window_drawing(backend, chosen, region) if chosen and model_profile.background_first() else None
            if img is None:
                img = backend.grab(region)
            if img is None:
                continue
            for line in screen_ocr.read_text(img):
                score = screen_ocr.match_score(query, line["text"])
                if score >= screen_ocr.MATCH_MIN:
                    cx, cy = line["center"]
                    candidates.append({"text": line["text"], "score": round(score, 3),
                                       "screen_xy": [region[0] + cx, region[1] + cy]})
        if not candidates:
            raise DesktopError(
                f"no text on screen matches {query!r}. Check the exact label (desktop_screenshot "
                "lists the OCR text for a model that cannot see images), or pass `window`."
            )
        candidates.sort(key=lambda c: -c["score"])
        index = _int_arg(args, "index", required=False)
        if index:
            if not 1 <= index <= len(candidates):
                raise DesktopError(f"`index` {index} is out of range: {len(candidates)} match(es)")
            return dict(candidates[index - 1], candidates=candidates, window=chosen)
        best = [c for c in candidates if c["score"] >= candidates[0]["score"] - 1e-9]
        if len(best) > 1:
            listing = "; ".join(f"{i}: {c['text']!r} at {c['screen_xy']}" for i, c in enumerate(candidates[:10], 1))
            raise DesktopError(f"{query!r} appears {len(best)} times on screen; pass `index` to pick one: {listing}")
        return dict(candidates[0], candidates=candidates, window=chosen)

    def _click(self, args: Dict[str, Any], backend: DesktopBackend):
        button = str(args.get("button") or "left").strip().lower()
        if button not in _BUTTONS:
            raise DesktopError(f"`button` must be one of {', '.join(_BUTTONS)}; got {button!r}")
        if str(args.get("text") or "").strip() and args.get("x") in (None, "") and args.get("y") in (None, ""):
            found = self._locate_text(args, backend)
            sx, sy = found["screen_xy"]
            how = self._press(backend, sx, sy, button, window=found.get("window"), mouse=args.get("mouse") is True)
            return f"desktop_click: {button} on {found['text'][:40]!r}", {
                "output": (f"{button} click on the text {found['text']!r} at screen ({sx}, {sy}) "
                           f"[found by OCR, match {found['score']}]{how['note']}. "
                           "Take a new desktop_screenshot to see the effect."),
                "exit_code": 0,
                "screen_xy": [sx, sy],
                "button": button,
                "matched_text": found["text"],
                **how["facts"],
            }
        x = _int_arg(args, "x")
        y = _int_arg(args, "y")
        coords = str(args.get("coords") or "screenshot").strip().lower()
        sx, sy, note = map_to_screen(x, y, coords)
        with _capture_lock:
            window = dict(_last_capture.get("window") or {}) if coords != "screen" else {}
        how = self._press(backend, sx, sy, button, window=window or None, mouse=args.get("mouse") is True)
        return f"desktop_click: {button} at {sx},{sy}", {
            "output": f"{button} click at screen ({sx}, {sy}) [{note}]{how['note']}. "
                      "Take a new desktop_screenshot to see the effect.",
            "exit_code": 0,
            "screen_xy": [sx, sy],
            "button": button,
            **how["facts"],
        }

    @staticmethod
    def _press(backend: DesktopBackend, x: int, y: int, button: str,
               window: Optional[Dict[str, Any]] = None, mouse: bool = False) -> Dict[str, Any]:
        """Click a screen point: first through the control's own accessibility action (nothing moves on the person's
        screen), then with the mouse. ``window`` is the captured window the point was read from, when there is one: a
        control is looked up inside it even when another window covers it, and the mouse is refused in that case,
        because the click would land on whatever is in front. ``mouse`` skips the first way: some programs accept the
        accessibility action and do nothing with it."""
        if button == "left" and not mouse and model_profile.background_first():
            semantic = None
            try:
                semantic = backend.semantic()
                press = getattr(semantic, "press_at", None)
                if press is not None and semantic.available()[0]:
                    target = {k: window[k] for k in ("hwnd", "pid", "create_time")} if window and all(
                        window.get(k) for k in ("hwnd", "pid", "create_time")) else None
                    outcome = press(x, y, target_window=target)
                    if outcome.get("delivery") in ("delivered", "unknown"):
                        # Unknown means the control took the order and has not answered yet (a dialog it opened keeps
                        # the call waiting): pressing again with the mouse could press twice.
                        control = f"{outcome.get('role') or 'control'} {str(outcome.get('name') or '')[:60]!r}"
                        waiting = ("; if nothing changed, repeat with mouse: true" if outcome["delivery"] == "delivered"
                                   else ", no answer yet: check before repeating")
                        return {"note": f" through {control}, without moving the mouse{waiting}",
                                "facts": {"channel": "native_a11y", "delivery": outcome["delivery"],
                                          "control": {"role": outcome.get("role"), "name": outcome.get("name")}}}
            except Exception as exc:  # noqa: BLE001 - the mouse still works
                logger.debug("background press failed: %s", exc)
        _check_on_screen(backend, x, y)
        if window and window.get("handle"):
            on_top = backend.top_window_at(x, y)
            if on_top is not None and int(on_top) != int(window["handle"]):
                raise DesktopError(
                    f"another window covers {window.get('title')!r} at that point and the control there has no "
                    "background action, so a mouse click would land on the wrong window. Use desktop_focus_window "
                    "with its title and then click, or act on a ref from desktop_snapshot with `window`."
                )
        backend.click(x, y, button)
        return {"note": "", "facts": {"channel": "pixels"}}

    # -- desktop_type --
    def _type(self, args: Dict[str, Any], backend: DesktopBackend):
        text = args.get("text")
        if text is None:
            text = args.get("_raw")
        text = "" if text is None else str(text)
        if not text:
            raise DesktopError("missing `text` to type")
        if len(text) > _MAX_TYPE_CHARS:
            raise DesktopError(f"`text` is longer than {_MAX_TYPE_CHARS} characters; split it")
        backend.type_text(text)
        return f"desktop_type: {len(text)} chars", {
            "output": f"Typed {len(text)} character(s) into the focused window.",
            "exit_code": 0,
        }

    # -- desktop_key --
    def _key(self, args: Dict[str, Any], backend: DesktopBackend):
        combo = args.get("combo") or args.get("keys") or args.get("key") or args.get("_raw")
        keys = parse_key_combo(combo)
        backend.key_combo(keys)
        return f"desktop_key: {'+'.join(keys)}", {
            "output": f"Pressed {'+'.join(keys)}.",
            "exit_code": 0,
            "keys": keys,
        }

    # -- desktop_scroll --
    def _scroll(self, args: Dict[str, Any], backend: DesktopBackend):
        dy = _int_arg(args, "dy")
        if dy == 0:
            raise DesktopError("`dy` must be a non-zero number of wheel notches (positive = down)")
        if abs(dy) > _MAX_SCROLL_NOTCHES:
            raise DesktopError(f"`dy` is capped at {_MAX_SCROLL_NOTCHES} notches per call")
        x = _int_arg(args, "x", required=False)
        y = _int_arg(args, "y", required=False)
        coords = str(args.get("coords") or "screenshot").strip().lower()
        if x is None or y is None:
            sx, sy = _primary_monitor_centre(backend)
            note = "primary monitor centre"
        else:
            sx, sy, note = map_to_screen(x, y, coords)
        _check_on_screen(backend, sx, sy)
        backend.scroll(sx, sy, dy)
        direction = "down" if dy > 0 else "up"
        return f"desktop_scroll: {direction} {abs(dy)} at {sx},{sy}", {
            "output": f"Scrolled {direction} {abs(dy)} notch(es) at screen ({sx}, {sy}) [{note}].",
            "exit_code": 0,
            "screen_xy": [sx, sy],
        }


DESKTOP_TOOL_HANDLERS = {name: DesktopTool(name).execute for name in sorted(DESKTOP_TOOLS)}


# ---------------------------------------------------------------------------
# DESK-01 (Lote 54) — manage_desktop_control: the policy primitives already
# lived in src/desktop_control_session.py (Lote 48: allowlist + audit) but
# had no tool the model could call, so a chat could only ever run with the
# default "no policy" state. This wraps that existing authority — no second
# store, per rule 4 — the same way ManageBgJobsTool wraps src/bg_jobs.py:
# one action-dispatched tool over library functions that already have their
# own tests (tests/test_p1_desk_01_control.py).
# ---------------------------------------------------------------------------

MANAGE_DESKTOP_CONTROL_ACTIONS = frozenset(
    {"get_allowlist", "set_allowlist", "clear_allowlist", "enable_audit", "disable_audit", "audit_log"}
)


class ManageDesktopControlTool:
    """`manage_desktop_control`: the DESK-01 safety policy for THIS session —
    which windows desktop input is authorised to touch, and whether every
    action leaves a before/after audit entry.

    Both are opt-in and per-session (``src/desktop_control_session.py``): a
    session that never calls this keeps the exact behaviour it always had —
    unrestricted focus, no audit trail — so adding this tool changes nothing
    for a chat that does not use it.
    """

    async def execute(self, content: Any, ctx: dict) -> Dict[str, Any]:
        from src import desktop_control_session as policy

        args = _parse_args(content)
        action = str(args.get("action") or "").strip().lower()
        if action not in MANAGE_DESKTOP_CONTROL_ACTIONS:
            return {
                "error": f"manage_desktop_control: `action` must be one of "
                         f"{sorted(MANAGE_DESKTOP_CONTROL_ACTIONS)}, got {action!r}",
                "exit_code": 1,
            }
        session = str((ctx or {}).get("session_id") or "")
        try:
            if action == "get_allowlist":
                allowlist = policy.get_allowlist(session)
                return {"output": f"Allowlist: {', '.join(allowlist) or '(none — all windows authorized)'}",
                        "exit_code": 0, "allowlist": allowlist}
            if action == "set_allowlist":
                titles = args.get("titles") or args.get("allowlist") or []
                if isinstance(titles, str):
                    titles = [t.strip() for t in titles.split(",") if t.strip()]
                if not isinstance(titles, list):
                    return {"error": "manage_desktop_control: `titles` must be a list of window-title substrings",
                            "exit_code": 1}
                policy.set_allowlist(session, titles)
                allowlist = policy.get_allowlist(session)
                return {"output": f"Allowlist set: {', '.join(allowlist) or '(cleared — all windows authorized)'}",
                        "exit_code": 0, "allowlist": allowlist}
            if action == "clear_allowlist":
                policy.clear_allowlist(session)
                return {"output": "Allowlist cleared — desktop control is authorized for any window again.",
                        "exit_code": 0, "allowlist": []}
            if action == "enable_audit":
                policy.enable_audit(session)
                return {"output": "Desktop-control audit trail enabled for this session "
                                   "(before/after screen hash per action, data/runtime/desktop-audit.log).",
                        "exit_code": 0, "audit_enabled": True}
            if action == "disable_audit":
                policy.disable_audit(session)
                return {"output": "Desktop-control audit trail disabled for this session.",
                        "exit_code": 0, "audit_enabled": False}
            # action == "audit_log"
            entries = policy.audit_log(session)
            return {"output": f"{len(entries)} audited desktop action(s) this session."
                               if entries else "No audited desktop actions yet (audit may be disabled).",
                    "exit_code": 0, "entries": entries[-200:]}
        except Exception as exc:  # noqa: BLE001 - tools never raise
            logger.warning("manage_desktop_control failed: %s", exc, exc_info=True)
            return {"error": f"manage_desktop_control: {type(exc).__name__}: {exc}", "exit_code": 1}
