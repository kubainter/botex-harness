"""Plan 074 / Plan 105: Windows 11 Edge WebView2 Voice OSD (`botex-ears`).

Implements the thread-safe `TransientOSD` contract (`post_card`, `post_hide`,
`post_shutdown`, `drain_once`, `run_mainloop`, `current_state`) plus:
- top-center Floating Pill -> Morphing Card positioning (`top_center` default),
- live microphone RMS streaming (`post_level`) and TTS speaking cadence (`post_speaking`),
- zero-focus-stealing (`WS_EX_NOACTIVATE`) & dynamic `WS_EX_TRANSPARENT` click-through,
- top-edge mouse hover peek with dwell debounce and hover-pause on active cards,
- automatic fallback to `TransientOSD` when `pywebview` or WebView2 is unavailable.
"""

from __future__ import annotations

import collections
import importlib.util
import json
import logging
import math
import os
import queue
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from botex.voice.hud_assets import build_hud_html
from botex.voice.osd_tk import (
    DEFAULT_AUTO_HIDE_MS,
    ERROR_MAX_DWELL_MS,
    WS_EX_NOACTIVATE,
    OSDStateMachine,
    TransientOSD,
    apply_noactivate_exstyle,
    should_card_stay_sticky,
)
from botex.voice.swarm_watch import build_safe_pwa_url
from botex.voice.types import OSDContractCard, VoiceEventName

log = logging.getLogger(__name__)

OSD_BACKENDS = ("auto", "webview", "tk")
_OSD_BACKEND_MAP: Dict[str, str] = {
    "auto": "auto",
    "webview": "webview",
    "webview2": "webview",
    "tk": "tk",
    "tkinter": "tk",
}

OSD_POSITIONS = ("top_center", "bottom_right")
_OSD_POSITION_MAP: Dict[str, str] = {
    "top_center": "top_center",
    "top-center": "top_center",
    "top": "top_center",
    "bottom_right": "bottom_right",
    "bottom-right": "bottom_right",
}

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000

# Window geometry per HUD mode. The physical pywebview window is resized to
# match the rendered surface exactly and rounded at the DWM level
# (`DWMWCP_ROUND`, 8 px) so the whole visual - including the WebView2
# DirectComposition child - is clipped to a rounded rect by the compositor.
# Per-pixel window transparency is impossible with a windowed WebView2 child
# (LWA_COLORKEY and SetWindowRgn do not reach its GPU surface), so the window
# stays an opaque rounded rect sized 1:1 to the HUD content.
PILL_WIDTH = 280
PILL_HEIGHT = 48
CARD_WIDTH = 432
CARD_HEIGHT = 216
DRAWER_WIDTH = CARD_WIDTH
DRAWER_MAX_HEIGHT = 520
OSD_WINDOW_BG_HEX = "#0b1120"  # matches the in-page HUD surface color

HUD_WIDTH = CARD_WIDTH
HUD_HEIGHT = CARD_HEIGHT
HUD_TOP_MARGIN = 8

# Win11 DWM window attributes (dwmapi.h) used for the OSD chrome.
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2
DWMWA_BORDER_COLOR = 34
DWMWA_COLOR_NONE = 0xFFFFFFFE
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020
_DEFAULT_LEVEL_PUSH_INTERVAL_S = 1.0 / 30.0

DEFAULT_HOVER_DWELL_MS = 180
DEFAULT_HOVER_LEAVE_MS = 450
HOVER_STRIP_HEIGHT_PX = 6
HOVER_STRIP_HALF_WIDTH_PX = 120

_TERMINAL_STATES = frozenset(
    {
        VoiceEventName.DISPATCHED,
        VoiceEventName.QUEUED,
        VoiceEventName.BUFFERED_OFFLINE,
        VoiceEventName.ERROR,
    }
)


def normalize_osd_backend(raw: Optional[str]) -> str:
    """Normalize an OSD backend selector against a static allowlist (CodeQL-safe)."""
    key = str(raw or "auto").strip().lower()
    return _OSD_BACKEND_MAP.get(key, "auto")


def normalize_osd_position(raw: Optional[str]) -> str:
    """Normalize an OSD position selector against a static allowlist (CodeQL-safe)."""
    key = str(raw or "top_center").strip().lower()
    return _OSD_POSITION_MAP.get(key, "top_center")


def _compute_window_position(
    position: str,
    *,
    screen_w: int,
    screen_h: int,
) -> tuple[int, int]:
    """Compute `(x, y)` coordinates for the WebView2 overlay on the primary screen."""
    norm = normalize_osd_position(position)
    if norm == "bottom_right":
        return (max(16, screen_w - HUD_WIDTH - 24), max(16, screen_h - HUD_HEIGHT - 68))
    return (max(16, (screen_w - HUD_WIDTH) // 2), HUD_TOP_MARGIN)


def _detect_webview2_runtime() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg  # type: ignore

        guid = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
        subkeys = (
            (
                winreg.HKEY_LOCAL_MACHINE,
                rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{guid}",
            ),
            (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}"),
            (winreg.HKEY_CURRENT_USER, rf"Software\Microsoft\EdgeUpdate\Clients\{guid}"),
        )
        for root_key, path in subkeys:
            try:
                with winreg.OpenKey(root_key, path) as handle:
                    pv, _ = winreg.QueryValueEx(handle, "pv")
                    if pv and str(pv) != "0.0.0.0":
                        return True
            except OSError:
                continue
    except Exception:
        return False
    return False


def probe_webview2_environment() -> Dict[str, Any]:
    """Check whether `pywebview` + Windows Edge WebView2 runtime are ready."""
    pywebview_ok = importlib.util.find_spec("webview") is not None
    runtime_ok = _detect_webview2_runtime()
    available = bool(sys.platform == "win32" and pywebview_ok and runtime_ok)
    if available:
        detail = "pywebview + Edge WebView2 runtime ready"
    elif sys.platform != "win32":
        detail = f"non-Windows platform ({sys.platform}); falling back to Tk OSD"
    elif not pywebview_ok:
        detail = "pywebview not installed (pip install -e '.[voice]'); falling back to Tk OSD"
    else:
        detail = "Microsoft Edge WebView2 Runtime not found; falling back to Tk OSD"
    return {
        "available": available,
        "pywebview_installed": pywebview_ok,
        "webview2_runtime": runtime_ok,
        "detail": detail,
    }


def apply_click_through_exstyle(hwnd: int, *, click_through: bool, user32: Any = None) -> int:
    """Toggle Win32 `WS_EX_TRANSPARENT` on `hwnd` while preserving `WS_EX_LAYERED`."""
    if user32 is None:
        if sys.platform != "win32":
            return 0
        import ctypes

        user32 = ctypes.windll.user32
    current = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
    if click_through:
        updated = current | WS_EX_LAYERED | WS_EX_TRANSPARENT
    else:
        updated = (current | WS_EX_LAYERED) & ~WS_EX_TRANSPARENT
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, updated)
    return updated


class TurnHistoryRing:
    """Thread-safe RAM-only ring buffer of the latest conversation turns (Plan 129)."""

    def __init__(self, maxlen: int = 20) -> None:
        self._maxlen = max(1, int(maxlen))
        self._lock = threading.Lock()
        self._items: "collections.deque[Dict[str, str]]" = collections.deque(maxlen=self._maxlen)

    def append(
        self,
        role: str,
        text: str,
        *,
        tier: str = "",
        ts_iso: Optional[str] = None,
    ) -> Dict[str, str]:
        norm_role = "user" if str(role or "").strip().lower() == "user" else "assistant"
        entry = {
            "role": norm_role,
            "text": str(text or ""),
            "ts_iso": ts_iso or datetime.now(timezone.utc).isoformat(),
            "tier": str(tier or "").strip().lower()[:16],
        }
        with self._lock:
            self._items.append(entry)
        return dict(entry)

    def snapshot(self) -> List[Dict[str, str]]:
        with self._lock:
            return [dict(item) for item in self._items]

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


def apply_interactive_focus_exstyle(
    hwnd: int,
    *,
    interactive: bool,
    user32: Any = None,
) -> int:
    """Two-mode Win32 focus controller for the WebView2 HUD (Plan 129 / Arena R1).

    - ``interactive=True`` clears ``WS_EX_NOACTIVATE`` and ``WS_EX_TRANSPARENT``
      so the text follow-up input can receive keyboard focus, then calls
      ``SetForegroundWindow(hwnd)``.
    - ``interactive=False`` immediately restores ``WS_EX_NOACTIVATE`` so passive
      notifications never steal focus.
    """
    if user32 is None:
        if sys.platform != "win32":
            return 0
        import ctypes

        user32 = ctypes.windll.user32
    current = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
    if interactive:
        updated = (current | WS_EX_LAYERED) & ~(WS_EX_NOACTIVATE | WS_EX_TRANSPARENT)
    else:
        updated = current | WS_EX_NOACTIVATE
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, updated)
    if hasattr(user32, "SetWindowPos"):
        user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOZORDER | _SWP_FRAMECHANGED | _SWP_NOACTIVATE,
        )
    if interactive and hasattr(user32, "SetForegroundWindow"):
        user32.SetForegroundWindow(hwnd)
    return updated


def compute_hud_geometry(
    mode: str,
    *,
    surface_height: Optional[int] = None,
    screen_w: int = 1920,
    position: str = "top_center",
    anchor_x: Optional[int] = None,
    anchor_y: Optional[int] = None,
) -> Dict[str, int]:
    """Compute `(x, y, w, h)` for the physical HUD window in `mode`.

    `pill` maps to the floating pill (280x48); `card` maps to the morphing
    card (432 x measured surface height); `drawer` expands up to
    `DRAWER_MAX_HEIGHT` (520px).
    """
    if mode == "drawer":
        w = DRAWER_WIDTH
        h = max(CARD_HEIGHT, min(DRAWER_MAX_HEIGHT, int(surface_height or DRAWER_MAX_HEIGHT)))
    elif mode == "card":
        w = CARD_WIDTH
        h = max(PILL_HEIGHT, int(surface_height or CARD_HEIGHT))
    else:
        w = PILL_WIDTH
        h = PILL_HEIGHT
    x = int(anchor_x) if anchor_x is not None else max(16, (screen_w - w) // 2)
    y = int(anchor_y) if anchor_y is not None else HUD_TOP_MARGIN
    return {"x": x, "y": y, "w": w, "h": h}


def apply_window_geometry(
    hwnd: int,
    *,
    x: int,
    y: int,
    w: int,
    h: int,
    user32: Any = None,
) -> bool:
    """Resize/move `hwnd` to `(x, y, w, h)` without touching z-order or focus.

    The window shape itself is owned by the DWM (`DWMWCP_ROUND` clipping, see
    `apply_win11_corner_preferences`) which - unlike `SetWindowRgn` or
    `LWA_COLORKEY` - does clip the WebView2 DirectComposition child surface.
    """
    if not hwnd:
        return False
    if user32 is None:
        if sys.platform != "win32":
            return False
        import ctypes

        user32 = ctypes.windll.user32
    flags = _SWP_NOZORDER | _SWP_NOACTIVATE
    return bool(user32.SetWindowPos(hwnd, 0, int(x), int(y), int(w), int(h), flags))


def apply_win11_corner_preferences(hwnd: int, dwmapi: Any = None) -> bool:
    """Round the window via DWM (`DWMWCP_ROUND`) and drop its 1px border ring.

    DWM-level rounding is the only clip that reaches the WebView2 GPU child,
    so the OSD appears as a native Win11 rounded surface with no box corners.
    Returns True when both attributes were accepted (non-Windows: False).
    """
    if not hwnd:
        return False
    if dwmapi is None:
        if sys.platform != "win32":
            return False
        import ctypes

        dwmapi = ctypes.windll.dwmapi
    import ctypes

    # byref() is mandatory: ctypes does not auto-convert a c_uint32 instance
    # for the c_void_p attribute pointer (ArgumentError on Python 3.14).
    pref = ctypes.c_uint32(DWMWCP_ROUND)
    hr_pref = int(
        dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), 4)
    )
    none_color = ctypes.c_uint32(DWMWA_COLOR_NONE)
    hr_border = int(
        dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_BORDER_COLOR, ctypes.byref(none_color), 4)
    )
    return hr_pref == 0 and hr_border == 0


class WindowRegionController:
    """Immediate window shape driver: HUD mode -> physical geometry.

    Sizing follows the in-page HUD exclusively (JS reports the rendered mode
    and measured surface height after every content change), so the window
    never keeps pixels beyond the rendered surface; the DWM rounds its shape.
    """

    def __init__(
        self,
        *,
        hwnd: int = 0,
        screen_w: int = 1920,
        position: str = "top_center",
        region_fn: Callable[..., bool] = apply_window_geometry,
        geometry_fn: Callable[..., Dict[str, int]] = compute_hud_geometry,
    ) -> None:
        self._hwnd = int(hwnd)
        self._screen_w = int(screen_w)
        self._position = str(position)
        self._region_fn = region_fn
        self._geometry_fn = geometry_fn
        self._last_applied: Optional[Dict[str, int]] = None

    @property
    def hwnd(self) -> int:
        return self._hwnd

    def set_hwnd(self, hwnd: int) -> None:
        self._hwnd = int(hwnd)

    def set_screen_width(self, screen_w: int) -> None:
        self._screen_w = int(screen_w)

    def request(self, mode: str, *, surface_height: Optional[int] = None) -> bool:
        """Apply the geometry for `mode` unless it is already applied."""
        geometry = self._geometry_fn(
            mode,
            surface_height=surface_height,
            screen_w=self._screen_w,
            position=self._position,
        )
        if geometry == self._last_applied:
            return True
        return self._apply(geometry)

    def _apply(self, geometry: Dict[str, int]) -> bool:
        if not self._hwnd:
            return False
        try:
            ok = self._region_fn(self._hwnd, **geometry)
        except Exception:
            log.debug("window region update failed", exc_info=True)
            return False
        if ok:
            self._last_applied = geometry
        return ok

    def reset(self) -> None:
        """Forget the applied shape so the next request always re-applies."""
        self._last_applied = None


def _get_cursor_pos() -> Optional[tuple[int, int]]:
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        class _POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        pt = _POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
    except Exception:
        return None
    return None


class HoverPeekController:
    """Pure-Python dwell/leave state machine for top-center mouse hover peek."""

    def __init__(
        self,
        *,
        screen_w: int = 1920,
        win_x: int = 720,
        win_y: int = HUD_TOP_MARGIN,
        dwell_ms: int = DEFAULT_HOVER_DWELL_MS,
        leave_ms: int = DEFAULT_HOVER_LEAVE_MS,
        strip_height_px: int = HOVER_STRIP_HEIGHT_PX,
        strip_half_width_px: int = HOVER_STRIP_HALF_WIDTH_PX,
    ) -> None:
        self.screen_w = max(320, int(screen_w))
        self.win_x = int(win_x)
        self.win_y = int(win_y)
        self.dwell_s = max(0.0, float(dwell_ms) / 1000.0)
        self.leave_s = max(0.0, float(leave_ms) / 1000.0)
        self.strip_height_px = max(1, int(strip_height_px))
        self.strip_half_width_px = max(24, int(strip_half_width_px))
        self._dwell_start: Optional[float] = None
        self._leave_start: Optional[float] = None
        self.peeking: bool = False

    def configure_geometry(self, *, screen_w: int, win_x: int, win_y: int) -> None:
        self.screen_w = max(320, int(screen_w))
        self.win_x = int(win_x)
        self.win_y = int(win_y)

    def reset(self) -> None:
        self._dwell_start = None
        self._leave_start = None
        self.peeking = False

    def is_in_trigger_strip(self, cursor_pos: Optional[tuple[int, int]]) -> bool:
        if cursor_pos is None:
            return False
        cx, cy = cursor_pos
        center_x = self.screen_w // 2
        return abs(cx - center_x) <= self.strip_half_width_px and 0 <= cy <= self.strip_height_px

    def is_in_peek_bounds(self, cursor_pos: Optional[tuple[int, int]]) -> bool:
        if cursor_pos is None:
            return False
        cx, cy = cursor_pos
        return (self.win_x + 80) <= cx <= (self.win_x + HUD_WIDTH - 80) and 0 <= cy <= (
            self.win_y + 72
        )

    def is_cursor_over_hud(self, cursor_pos: Optional[tuple[int, int]]) -> bool:
        if cursor_pos is None:
            return False
        cx, cy = cursor_pos
        return (self.win_x + 20) <= cx <= (self.win_x + HUD_WIDTH - 20) and self.win_y <= cy <= (
            self.win_y + HUD_HEIGHT - 20
        )

    def step(
        self,
        *,
        cursor_pos: Optional[tuple[int, int]],
        osd_hidden: bool,
        now: float,
    ) -> Optional[str]:
        if not osd_hidden:
            self._dwell_start = None
            self._leave_start = None
            self.peeking = False
            return None

        if not self.peeking:
            if self.is_in_trigger_strip(cursor_pos):
                if self._dwell_start is None:
                    self._dwell_start = now
                elif (now - self._dwell_start) >= self.dwell_s:
                    self.peeking = True
                    self._dwell_start = None
                    self._leave_start = None
                    return "show_peek"
            else:
                self._dwell_start = None
            return None

        if self.is_in_peek_bounds(cursor_pos) or self.is_in_trigger_strip(cursor_pos):
            self._leave_start = None
            return None

        if self._leave_start is None:
            self._leave_start = now
        elif (now - self._leave_start) >= self.leave_s:
            self.peeking = False
            self._leave_start = None
            return "hide_peek"
        return None


_RATE_VALUES: Dict[str, str] = {"up": "up", "down": "down"}


class _HudJsApi:
    """JS -> Python callback bridge exposed to `window.pywebview.api`."""

    def __init__(
        self,
        *,
        on_confirm: Optional[Callable[[], None]] = None,
        on_backlog: Optional[Callable[[], None]] = None,
        on_cancel: Optional[Callable[[], None]] = None,
        on_trigger_listen: Optional[Callable[[], None]] = None,
        on_surface_resize: Optional[Callable[[str, str], None]] = None,
        on_dismiss: Optional[Callable[[], None]] = None,
        on_toggle_pin: Optional[Callable[[], bool]] = None,
        on_copy_body: Optional[Callable[[], bool]] = None,
        on_toggle_drawer: Optional[Callable[[], bool]] = None,
        on_request_input_focus: Optional[Callable[[bool], None]] = None,
        on_submit_text: Optional[Callable[[str], None]] = None,
        on_open_pwa: Optional[Callable[[], bool]] = None,
        on_rate_reply: Optional[Callable[[str], bool]] = None,
    ) -> None:
        self._on_confirm = on_confirm
        self._on_backlog = on_backlog
        self._on_cancel = on_cancel
        self._on_trigger_listen = on_trigger_listen
        self._on_surface_resize = on_surface_resize
        self._on_dismiss = on_dismiss
        self._on_toggle_pin = on_toggle_pin
        self._on_copy_body = on_copy_body
        self._on_toggle_drawer = on_toggle_drawer
        self._on_request_input_focus = on_request_input_focus
        self._on_submit_text = on_submit_text
        self._on_open_pwa = on_open_pwa
        self._on_rate_reply = on_rate_reply

    def confirm(self) -> None:
        if self._on_confirm is not None:
            self._on_confirm()

    def backlog(self) -> None:
        if self._on_backlog is not None:
            self._on_backlog()

    def cancel(self) -> None:
        if self._on_cancel is not None:
            self._on_cancel()

    def listen(self) -> None:
        if self._on_trigger_listen is not None:
            self._on_trigger_listen()

    def post_surface_resize(self, mode, height) -> None:
        if self._on_surface_resize is not None:
            self._on_surface_resize(str(mode), str(height))

    def dismiss(self) -> None:
        if self._on_dismiss is not None:
            self._on_dismiss()

    def toggle_pin(self) -> bool:
        if self._on_toggle_pin is not None:
            return bool(self._on_toggle_pin())
        return False

    def copy_body(self) -> bool:
        if self._on_copy_body is not None:
            return bool(self._on_copy_body())
        return False

    def toggle_drawer(self) -> bool:
        if self._on_toggle_drawer is not None:
            return bool(self._on_toggle_drawer())
        return False

    def request_input_focus(self, active: bool) -> None:
        if self._on_request_input_focus is not None:
            self._on_request_input_focus(bool(active))

    def submit_text(self, text: str) -> None:
        if self._on_request_input_focus is not None:
            self._on_request_input_focus(False)
        cleaned = str(text or "").strip()
        if cleaned and self._on_submit_text is not None:
            self._on_submit_text(cleaned)

    def open_pwa(self) -> bool:
        if self._on_open_pwa is not None:
            return bool(self._on_open_pwa())
        return False

    def rate_reply(self, value: Any) -> bool:
        norm = _RATE_VALUES.get(str(value or "").strip().lower())
        if norm is None or self._on_rate_reply is None:
            return False
        return bool(self._on_rate_reply(norm))


class WebViewOSD:
    """Thread-safe Windows 11 WebView2 Voice OSD implementing the `TransientOSD` contract."""

    def __init__(
        self,
        *,
        auto_hide_ms: int = DEFAULT_AUTO_HIDE_MS,
        on_confirm: Optional[Callable[[], None]] = None,
        on_backlog: Optional[Callable[[], None]] = None,
        on_cancel: Optional[Callable[[], None]] = None,
        on_trigger_listen: Optional[Callable[[], None]] = None,
        tts_badge: str = "PIPER",
        position: Optional[str] = None,
        hover_peek: Optional[bool] = None,
        hover_dwell_ms: int = DEFAULT_HOVER_DWELL_MS,
        hover_leave_ms: int = DEFAULT_HOVER_LEAVE_MS,
        webview_module: Any = None,
        level_interval_s: float = _DEFAULT_LEVEL_PUSH_INTERVAL_S,
        monotonic: Callable[[], float] = time.monotonic,
        on_submit_text: Optional[Callable[[str], None]] = None,
        pwa_base_url: str = "",
        history_maxlen: int = 20,
        on_rate_reply: Optional[Callable[[str], bool]] = None,
    ) -> None:
        self.sm = OSDStateMachine()
        self.auto_hide_ms = max(0, int(auto_hide_ms))
        self._on_confirm = on_confirm
        self._on_backlog = on_backlog
        self._on_cancel = on_cancel
        self._on_trigger_listen = on_trigger_listen
        self._on_submit_text = on_submit_text
        self._on_rate_reply = on_rate_reply
        self._pwa_base_url = str(pwa_base_url or "").strip()
        self.history_ring = TurnHistoryRing(maxlen=history_maxlen)
        self._drawer_open: bool = False
        self._input_focused: bool = False
        self._tts_badge = (
            "PIPER" if tts_badge is None else (str(tts_badge).strip().upper()[:16] or "MUTE")
        )
        raw_pos = position if position is not None else os.environ.get("BOTEX_EARS_OSD_POSITION")
        self._position = normalize_osd_position(raw_pos)
        if hover_peek is None:
            self._hover_peek_enabled = os.environ.get("BOTEX_EARS_OSD_HOVER_PEEK", "1") != "0"
        else:
            self._hover_peek_enabled = bool(hover_peek)
        self._hover_controller = HoverPeekController(
            dwell_ms=hover_dwell_ms,
            leave_ms=hover_leave_ms,
        )
        self._webview = webview_module
        self._level_interval_s = max(0.0, float(level_interval_s))
        self._monotonic = monotonic
        self._last_level_ts = 0.0
        self._queue: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self._stop_event = threading.Event()
        self._window: Any = None
        self._hwnd: int = 0
        self._last_level: float = 0.0
        self._is_speaking: bool = False
        self._is_pinned: bool = False
        self._active_rating: str = ""
        self._active_card: Optional[OSDContractCard] = None
        self._is_cursor_over_hud: bool = False
        self._hide_timer: Optional[threading.Timer] = None
        self._timer_lock = threading.Lock()
        self._last_click_through: Optional[bool] = None
        self._region = WindowRegionController(
            screen_w=self._screen_metrics()[0], position=self._position
        )

    @property
    def current_state(self) -> VoiceEventName:
        return self.sm.state

    @property
    def last_level(self) -> float:
        return self._last_level

    @property
    def is_speaking(self) -> bool:
        return self._is_speaking

    @property
    def position(self) -> str:
        return self._position

    def post_card(self, card: OSDContractCard) -> None:
        self._queue.put(("card", card))

    def post_level(self, rms: float) -> None:
        try:
            val = float(rms)
        except (TypeError, ValueError):
            return
        if not math.isfinite(val):
            val = 0.0
        clamped = max(0.0, min(1.0, val))
        now = self._monotonic()
        if clamped > 0.0 and (now - self._last_level_ts) < self._level_interval_s:
            return
        self._last_level_ts = now
        self._last_level = clamped
        self._queue.put(("level", clamped))

    def post_speaking(self, active: bool) -> None:
        self._queue.put(("speaking", bool(active)))

    def post_hide(self) -> None:
        self._drawer_open = False
        self.set_interactive_focus(False)
        self._queue.put(("hide", None))

    def set_interactive_focus(self, active: bool, *, user32: Any = None) -> None:
        """Toggle Win32 ``WS_EX_NOACTIVATE`` safely for drawer text input."""
        want = bool(active)
        self._input_focused = want
        if not self._hwnd:
            return
        try:
            apply_interactive_focus_exstyle(self._hwnd, interactive=want, user32=user32)
        except Exception:
            log.debug("interactive focus toggle failed", exc_info=True)

    def toggle_drawer(self, *, force_open: Optional[bool] = None) -> bool:
        self._drawer_open = (not self._drawer_open) if force_open is None else bool(force_open)
        if not self._drawer_open:
            self.set_interactive_focus(False)
        self._queue.put(("drawer", self._drawer_open))
        return self._drawer_open

    def push_history_turn(self, role: str, text: str, *, tier: str = "") -> Dict[str, str]:
        entry = self.history_ring.append(role, text, tier=tier)
        self._queue.put(("history", self.history_ring.snapshot()))
        return entry

    def open_pwa(self) -> bool:
        base = self._pwa_base_url or os.environ.get("BOTEX_PWA_URL", "")
        url = build_safe_pwa_url(base, "#/chat")
        if not url or not (url.startswith("https://") or url.startswith("http://")):
            return False
        try:
            return bool(webbrowser.open(url))
        except Exception:
            return False

    def post_shutdown(self) -> None:
        self._stop_event.set()
        self._queue.put(("shutdown", None))

    def _cancel_hide_timer(self) -> None:
        with self._timer_lock:
            if self._hide_timer is not None:
                self._hide_timer.cancel()
                self._hide_timer = None

    def toggle_pin(self) -> bool:
        self._is_pinned = not self._is_pinned
        card = self._active_card
        if card is not None:
            self._apply_window_styles(card)
            if should_card_stay_sticky(card, pinned=self._is_pinned):
                self._cancel_hide_timer()
            elif self.sm.state in _TERMINAL_STATES:
                self._schedule_auto_hide(card=card)
            self._render_to_window("card", card)
        return self._is_pinned

    def copy_active_body(self) -> bool:
        """Copy active reply text to the OS clipboard without logging or persisting it."""
        card = self._active_card
        text = str(card.body or "") if card is not None else ""
        if not text:
            return False
        if sys.platform == "win32":
            try:
                import subprocess

                subprocess.run(
                    ["clip"],
                    input=text.encode("utf-16le"),
                    check=True,
                    timeout=2.0,
                    creationflags=0x08000000,  # CREATE_NO_WINDOW
                )
                return True
            except Exception:
                pass
        try:
            import tkinter as tk

            root = tk.Tk()
            root.withdraw()
            root.clipboard_clear()
            root.clipboard_append(text)
            root.update()
            root.destroy()
            return True
        except Exception:
            return False

    def _schedule_auto_hide(
        self,
        *,
        delay_ms: Optional[int] = None,
        card: Optional[OSDContractCard] = None,
    ) -> None:
        self._cancel_hide_timer()
        active = card if card is not None else self._active_card
        if should_card_stay_sticky(active, pinned=self._is_pinned):
            return
        if delay_ms is not None:
            effective_ms = max(0, int(delay_ms))
        elif active is not None and active.state is VoiceEventName.ERROR:
            effective_ms = min(max(self.auto_hide_ms, 8000), ERROR_MAX_DWELL_MS)
        elif active is not None and active.countdown_s > 0:
            effective_ms = max(500, int(active.countdown_s * 1000))
        else:
            effective_ms = self.auto_hide_ms
        if effective_ms <= 0 or self._is_speaking or self._is_cursor_over_hud:
            return
        timer = threading.Timer(effective_ms / 1000.0, self.post_hide)
        timer.daemon = True
        with self._timer_lock:
            self._hide_timer = timer
        timer.start()

    def rate_active_reply(self, value: str) -> bool:
        norm = _RATE_VALUES.get(str(value or "").strip().lower())
        if norm is None or self._active_rating:
            return False
        if self._on_rate_reply is None:
            return False
        card = self._active_card
        if card is not None:
            is_sticky = bool(card.sticky or should_card_stay_sticky(card, pinned=self._pinned))
            mode_norm = str(card.mode_label or "").strip().lower()
            meta = card.metadata if isinstance(card.metadata, dict) else {}
            is_ratable = (
                not bool(card.streaming)
                and not bool(card.show_actions)
                and card.state is VoiceEventName.DISPATCHED
                and bool(str(card.body or "").strip())
                and (bool(card.dismissible) or is_sticky)
                and not str(card.order_id or "").strip()
                and mode_norm in ("", "voice")
                and not bool(meta.get("swarm_watch"))
            )
            if not is_ratable:
                return False
        if not bool(self._on_rate_reply(norm)):
            return False
        self._active_rating = norm
        if card is not None:
            self._render_to_window("card", card)
        return True

    @staticmethod
    def _serialize_card(
        card: OSDContractCard,
        *,
        pinned: bool = False,
        rated: str = "",
    ) -> str:
        is_sticky = bool(card.sticky or should_card_stay_sticky(card, pinned=pinned))
        mode_norm = str(card.mode_label or "").strip().lower()
        meta = card.metadata if isinstance(card.metadata, dict) else {}
        ratable = (
            not bool(card.streaming)
            and not bool(card.show_actions)
            and card.state is VoiceEventName.DISPATCHED
            and bool(str(card.body or "").strip())
            and (bool(card.dismissible) or is_sticky)
            and not str(card.order_id or "").strip()
            and mode_norm in ("", "voice")
            and not bool(meta.get("swarm_watch"))
        )
        norm_rated = _RATE_VALUES.get(str(rated or "").strip().lower(), "")
        return json.dumps(
            {
                "state": card.state.value,
                "title": card.title,
                "body": card.body,
                "repo_hint": card.repo_hint,
                "target_label": card.target_label,
                "mode_label": card.mode_label,
                "countdown_s": card.countdown_s,
                "show_actions": bool(card.show_actions),
                "order_id": card.order_id,
                "sticky": is_sticky,
                "streaming": bool(card.streaming),
                "dismissible": bool(card.dismissible),
                "pinned": bool(pinned),
                "ratable": ratable,
                "rated": norm_rated,
            },
            ensure_ascii=False,
        )

    def _set_click_through(self, click_through: bool) -> None:
        if not self._hwnd:
            self._last_click_through = click_through
            return
        if self._last_click_through is not click_through:
            try:
                apply_click_through_exstyle(self._hwnd, click_through=click_through)
                self._last_click_through = click_through
            except Exception:
                log.debug("click-through update failed", exc_info=True)

    def _apply_window_styles(self, card: OSDContractCard) -> None:
        interactive = (
            bool(card.show_actions)
            or bool(card.dismissible)
            or should_card_stay_sticky(card, pinned=self._is_pinned)
        )
        self._set_click_through(not interactive)

    def _queue_surface_resize(self, mode: str, *, surface_height: Optional[int] = None) -> None:
        self._region.request(mode, surface_height=surface_height)

    def _render_to_window(self, kind: str, payload: Any) -> None:
        win = self._window
        if win is None:
            return
        if kind == "card" and isinstance(payload, OSDContractCard):
            self._apply_window_styles(payload)
            js_payload = self._serialize_card(
                payload, pinned=self._is_pinned, rated=self._active_rating
            )
            try:
                win.show()
            except Exception:
                pass
            # Do NOT pre-size the window here: the in-page HUD decides pill vs
            # card (`shouldExpandCard`) and reports the measured mode + height
            # back through postSurfaceResize, which drives the window shape.
            try:
                win.evaluate_js(f"window.botexHud && window.botexHud.updateCard({js_payload})")
            except Exception:
                log.debug("webview evaluate_js(updateCard) failed", exc_info=True)
        elif kind == "level":
            try:
                win.evaluate_js(
                    f"window.botexHud && window.botexHud.setLevel({float(payload):.4f})"
                )
            except Exception:
                log.debug("webview evaluate_js(setLevel) failed", exc_info=True)
        elif kind == "speaking":
            flag = "true" if payload else "false"
            try:
                win.evaluate_js(f"window.botexHud && window.botexHud.setSpeaking({flag})")
            except Exception:
                log.debug("webview evaluate_js(setSpeaking) failed", exc_info=True)
        elif kind == "peek":
            self._set_click_through(False)
            js_payload = json.dumps({"title": str(payload or "BoteX · Gotowy")}, ensure_ascii=False)
            try:
                win.show()
            except Exception:
                pass
            self._queue_surface_resize("pill")
            try:
                win.evaluate_js(f"window.botexHud && window.botexHud.showPeek({js_payload})")
            except Exception:
                log.debug("webview evaluate_js(showPeek) failed", exc_info=True)
        elif kind == "resize":
            # In-page HUD report: the rendered mode + measured surface height.
            try:
                mode_raw, height_raw = payload
                surface_height = max(0, int(float(height_raw)))
            except (TypeError, ValueError):
                return
            mode_s = str(mode_raw)
            mode = mode_s if mode_s in ("pill", "card", "drawer") else "pill"
            self._queue_surface_resize(mode, surface_height=surface_height)
        elif kind == "drawer":
            is_open = bool(payload)
            if is_open:
                self._set_click_through(False)
                self._cancel_hide_timer()
                try:
                    win.show()
                except Exception:
                    pass
                self._queue_surface_resize("drawer", surface_height=DRAWER_MAX_HEIGHT)
            hist_json = json.dumps(self.history_ring.snapshot(), ensure_ascii=False)
            flag = "true" if is_open else "false"
            try:
                win.evaluate_js(
                    f"window.botexHud && window.botexHud.setDrawerOpen({flag}, {hist_json})"
                )
            except Exception:
                log.debug("webview evaluate_js(setDrawerOpen) failed", exc_info=True)
        elif kind == "history":
            hist_json = json.dumps(payload or [], ensure_ascii=False)
            try:
                win.evaluate_js(f"window.botexHud && window.botexHud.setHistory({hist_json})")
            except Exception:
                log.debug("webview evaluate_js(setHistory) failed", exc_info=True)
        elif kind == "hide":
            self.set_interactive_focus(False)
            self._set_click_through(True)
            try:
                win.evaluate_js("window.botexHud && window.botexHud.hide()")
            except Exception:
                pass
            try:
                win.hide()
            except Exception:
                pass

    def poll_hover(
        self,
        *,
        cursor_pos: Optional[tuple[int, int]] = None,
        now: Optional[float] = None,
    ) -> Optional[str]:
        """Evaluate hover-peek dwell/leave and active-card auto-hide pause."""
        if not self._hover_peek_enabled or self._position != "top_center":
            return None
        ts = self._monotonic() if now is None else float(now)
        osd_hidden = self.sm.state is VoiceEventName.HIDDEN

        if not osd_hidden:
            over = self._hover_controller.is_cursor_over_hud(cursor_pos)
            if over != self._is_cursor_over_hud:
                self._is_cursor_over_hud = over
                if over:
                    self._cancel_hide_timer()
                elif self.sm.state in _TERMINAL_STATES:
                    self._schedule_auto_hide()
            self._hover_controller.reset()
            return None

        self._is_cursor_over_hud = False
        action = self._hover_controller.step(cursor_pos=cursor_pos, osd_hidden=True, now=ts)
        if action == "show_peek":
            self._render_to_window("peek", "BoteX · Gotowy")
        elif action == "hide_peek":
            self._render_to_window("hide", None)
        return action

    def drain_once(
        self,
        *,
        renderer: Optional[Callable[[OSDContractCard], None]] = None,
        level_renderer: Optional[Callable[[float], None]] = None,
    ) -> int:
        """Process all queued events without blocking (safe for unit tests)."""
        processed = 0
        while True:
            try:
                kind, payload = self._queue.get_nowait()
            except queue.Empty:
                break
            processed += 1
            if kind == "shutdown":
                self._cancel_hide_timer()
                self._stop_event.set()
                break
            if kind == "hide":
                self._cancel_hide_timer()
                self._is_speaking = False
                self._is_pinned = False
                self._active_rating = ""
                self._active_card = None
                self._hover_controller.reset()
                self.sm.transition(OSDContractCard(state=VoiceEventName.HIDDEN, title=""))
                self._render_to_window("hide", None)
                continue
            if kind == "resize":
                self._render_to_window("resize", payload)
                continue
            if kind == "level":
                if level_renderer is not None:
                    level_renderer(float(payload))
                self._render_to_window("level", payload)
                continue
            if kind == "speaking":
                self._is_speaking = bool(payload)
                self._render_to_window("speaking", self._is_speaking)
                if self._is_speaking:
                    self._cancel_hide_timer()
                elif self.sm.state in _TERMINAL_STATES:
                    self._schedule_auto_hide()
                continue
            if kind == "card" and isinstance(payload, OSDContractCard):
                if not self.sm.transition(payload):
                    log.debug(
                        "WebViewOSD rejected transition %s -> %s",
                        self.sm.state.value,
                        payload.state.value,
                    )
                    continue
                if payload.state is VoiceEventName.LISTENING:
                    self._is_pinned = False
                self._active_rating = ""
                self._active_card = payload
                self._hover_controller.reset()
                if payload.state in _TERMINAL_STATES and not should_card_stay_sticky(
                    payload, pinned=self._is_pinned
                ):
                    self._schedule_auto_hide(card=payload)
                else:
                    self._cancel_hide_timer()
                if renderer is not None:
                    renderer(payload)
                self._render_to_window("card", payload)
        return processed

    def _resolve_win32_hwnd(self, title: str) -> int:
        if sys.platform != "win32":
            return 0
        try:
            import ctypes

            hwnd = int(ctypes.windll.user32.FindWindowW(None, title))
            return hwnd
        except Exception:
            return 0

    def _screen_metrics(self) -> tuple[int, int]:
        if sys.platform != "win32":
            return (1920, 1080)
        try:
            import ctypes

            sw = int(ctypes.windll.user32.GetSystemMetrics(0))
            sh = int(ctypes.windll.user32.GetSystemMetrics(1))
            return (sw or 1920, sh or 1080)
        except Exception:
            return (1920, 1080)

    def _position_window(self) -> tuple[int, int]:
        sw, sh = self._screen_metrics()
        x, y = _compute_window_position(self._position, screen_w=sw, screen_h=sh)
        self._hover_controller.configure_geometry(screen_w=sw, win_x=x, win_y=y)
        return (x, y)

    def run_mainloop(self) -> None:
        """Launch the frameless WebView2 overlay and drain events until shutdown."""
        wv = self._webview
        if wv is None:
            import webview as wv  # type: ignore

        title = "BoteX Assistant HUD"
        x, y = self._position_window()
        api = _HudJsApi(
            on_confirm=self._on_confirm,
            on_backlog=self._on_backlog,
            on_cancel=self._on_cancel,
            on_trigger_listen=self._on_trigger_listen,
            on_surface_resize=lambda mode, h: self._queue.put(("resize", (mode, h))),
            on_dismiss=self.post_hide,
            on_toggle_pin=self.toggle_pin,
            on_copy_body=self.copy_active_body,
            on_toggle_drawer=self.toggle_drawer,
            on_request_input_focus=self.set_interactive_focus,
            on_submit_text=self._on_submit_text,
            on_open_pwa=self.open_pwa,
            on_rate_reply=self.rate_active_reply,
        )
        html_doc = build_hud_html(tts_badge=self._tts_badge)
        self._window = wv.create_window(
            title,
            html=html_doc,
            width=PILL_WIDTH,
            height=PILL_HEIGHT,
            x=x,
            y=y,
            frameless=True,
            on_top=True,
            resizable=False,
            shadow=False,
            transparent=False,
            background_color=OSD_WINDOW_BG_HEX,
            easy_drag=False,
            focus=False,
            hidden=True,
            min_size=(PILL_WIDTH, PILL_HEIGHT),
            js_api=api,
        )

        def _pump() -> None:
            time.sleep(0.15)
            self._hwnd = self._resolve_win32_hwnd(title)
            if self._hwnd:
                self._region.set_hwnd(self._hwnd)
                try:
                    apply_noactivate_exstyle(self._hwnd)
                    apply_click_through_exstyle(self._hwnd, click_through=True)
                    apply_win11_corner_preferences(self._hwnd)
                    self._last_click_through = True
                except Exception:
                    log.warning("Initial Win32 WebView2 style setup failed", exc_info=True)
                # Pin the window to the pill geometry; the DWM owns the rounding.
                self._region.reset()
                self._region.request("pill")
            while not self._stop_event.is_set():
                self.drain_once()
                if self._hover_peek_enabled and self._position == "top_center":
                    self.poll_hover(cursor_pos=_get_cursor_pos())
                time.sleep(0.02)
            self._cancel_hide_timer()
            if self._window is not None:
                try:
                    self._window.destroy()
                except Exception:
                    pass

        wv.start(_pump, gui="edgechromium")


def create_osd(
    *,
    backend: str = "auto",
    auto_hide_ms: int = DEFAULT_AUTO_HIDE_MS,
    on_confirm: Optional[Callable[[], None]] = None,
    on_backlog: Optional[Callable[[], None]] = None,
    on_cancel: Optional[Callable[[], None]] = None,
    on_trigger_listen: Optional[Callable[[], None]] = None,
    on_rate_reply: Optional[Callable[[str], bool]] = None,
    tts_badge: str = "PIPER",
    position: Optional[str] = None,
    hover_peek: Optional[bool] = None,
    probe_fn: Callable[[], Dict[str, Any]] = probe_webview2_environment,
) -> TransientOSD | WebViewOSD:
    """Create the configured OSD backend with automatic fallback to `TransientOSD`."""
    selected = normalize_osd_backend(backend)
    if selected in ("auto", "webview"):
        probe = probe_fn()
        if probe.get("available"):
            return WebViewOSD(
                auto_hide_ms=auto_hide_ms,
                on_confirm=on_confirm,
                on_backlog=on_backlog,
                on_cancel=on_cancel,
                on_trigger_listen=on_trigger_listen,
                on_rate_reply=on_rate_reply,
                tts_badge=tts_badge,
                position=position,
                hover_peek=hover_peek,
            )
        log.info("WebView2 OSD unavailable (%s); falling back to Tk OSD", probe.get("detail", ""))
    return TransientOSD(
        auto_hide_ms=auto_hide_ms,
        on_confirm=on_confirm,
        on_backlog=on_backlog,
        on_cancel=on_cancel,
    )


__all__ = [
    "CARD_HEIGHT",
    "CARD_WIDTH",
    "DWMWA_BORDER_COLOR",
    "DWMWA_COLOR_NONE",
    "DWMWA_WINDOW_CORNER_PREFERENCE",
    "DWMWCP_ROUND",
    "DEFAULT_HOVER_DWELL_MS",
    "DEFAULT_HOVER_LEAVE_MS",
    "HOVER_STRIP_HALF_WIDTH_PX",
    "HOVER_STRIP_HEIGHT_PX",
    "HUD_HEIGHT",
    "HUD_TOP_MARGIN",
    "HUD_WIDTH",
    "OSD_BACKENDS",
    "OSD_POSITIONS",
    "OSD_WINDOW_BG_HEX",
    "PILL_HEIGHT",
    "PILL_WIDTH",
    "WS_EX_LAYERED",
    "WS_EX_TRANSPARENT",
    "HoverPeekController",
    "WebViewOSD",
    "WindowRegionController",
    "apply_click_through_exstyle",
    "apply_win11_corner_preferences",
    "apply_window_geometry",
    "compute_hud_geometry",
    "create_osd",
    "normalize_osd_backend",
    "normalize_osd_position",
    "probe_webview2_environment",
]
