"""Plan 074: Windows 11 Edge WebView2 JARVIS HUD overlay (`botex-ears`).

Implements the exact same thread-safe contract as `TransientOSD` (`post_card`,
`post_hide`, `post_shutdown`, `drain_once`, `run_mainloop`, `current_state`)
plus live microphone RMS streaming (`post_level`), strict `WS_EX_NOACTIVATE`
zero-focus-stealing, dynamic `WS_EX_TRANSPARENT` click-through outside
interactive Action Cards, and automatic fallback to `TransientOSD` whenever
`pywebview` or the Edge WebView2 runtime is unavailable.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import math
import queue
import sys
import threading
import time
from typing import Any, Callable, Dict, Optional

from botex.voice.hud_assets import build_hud_html
from botex.voice.osd_tk import (
    DEFAULT_AUTO_HIDE_MS,
    OSDStateMachine,
    TransientOSD,
    apply_noactivate_exstyle,
    apply_win11_rounded_corners,
)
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

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000

HUD_WIDTH = 460
HUD_HEIGHT = 164
_DEFAULT_LEVEL_PUSH_INTERVAL_S = 1.0 / 30.0

_STATE_BORDER_HEX: Dict[VoiceEventName, str] = {
    VoiceEventName.LISTENING: "#38bdf8",
    VoiceEventName.PROCESSING: "#a78bfa",
    VoiceEventName.CONTRACT: "#fbbf24",
    VoiceEventName.DISPATCHED: "#34d399",
    VoiceEventName.QUEUED: "#60a5fa",
    VoiceEventName.BUFFERED_OFFLINE: "#f59e0b",
    VoiceEventName.ERROR: "#f87171",
    VoiceEventName.HIDDEN: "#64748b",
}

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


class _HudJsApi:
    """JS -> Python callback bridge exposed to `window.pywebview.api`."""

    def __init__(
        self,
        *,
        on_confirm: Optional[Callable[[], None]] = None,
        on_backlog: Optional[Callable[[], None]] = None,
        on_cancel: Optional[Callable[[], None]] = None,
    ) -> None:
        self._on_confirm = on_confirm
        self._on_backlog = on_backlog
        self._on_cancel = on_cancel

    def confirm(self) -> None:
        if self._on_confirm is not None:
            self._on_confirm()

    def backlog(self) -> None:
        if self._on_backlog is not None:
            self._on_backlog()

    def cancel(self) -> None:
        if self._on_cancel is not None:
            self._on_cancel()


class WebViewOSD:
    """Thread-safe Windows 11 WebView2 JARVIS HUD implementing the `TransientOSD` contract."""

    def __init__(
        self,
        *,
        auto_hide_ms: int = DEFAULT_AUTO_HIDE_MS,
        on_confirm: Optional[Callable[[], None]] = None,
        on_backlog: Optional[Callable[[], None]] = None,
        on_cancel: Optional[Callable[[], None]] = None,
        tts_badge: str = "PIPER",
        webview_module: Any = None,
        level_interval_s: float = _DEFAULT_LEVEL_PUSH_INTERVAL_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.sm = OSDStateMachine()
        self.auto_hide_ms = max(0, int(auto_hide_ms))
        self._on_confirm = on_confirm
        self._on_backlog = on_backlog
        self._on_cancel = on_cancel
        self._tts_badge = (
            "PIPER" if tts_badge is None else (str(tts_badge).strip().upper()[:16] or "MUTE")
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
        self._hide_timer: Optional[threading.Timer] = None
        self._timer_lock = threading.Lock()
        self._last_click_through: Optional[bool] = None

    @property
    def current_state(self) -> VoiceEventName:
        return self.sm.state

    @property
    def last_level(self) -> float:
        return self._last_level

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

    def post_hide(self) -> None:
        self._queue.put(("hide", None))

    def post_shutdown(self) -> None:
        self._stop_event.set()
        self._queue.put(("shutdown", None))

    def _cancel_hide_timer(self) -> None:
        with self._timer_lock:
            if self._hide_timer is not None:
                self._hide_timer.cancel()
                self._hide_timer = None

    def _schedule_auto_hide(self) -> None:
        self._cancel_hide_timer()
        if self.auto_hide_ms <= 0:
            return
        timer = threading.Timer(self.auto_hide_ms / 1000.0, self.post_hide)
        timer.daemon = True
        with self._timer_lock:
            self._hide_timer = timer
        timer.start()

    @staticmethod
    def _serialize_card(card: OSDContractCard) -> str:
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
            },
            ensure_ascii=False,
        )

    def _apply_window_styles(self, card: OSDContractCard) -> None:
        if not self._hwnd:
            return
        click_through = not bool(card.show_actions)
        if self._last_click_through is not click_through:
            try:
                apply_click_through_exstyle(self._hwnd, click_through=click_through)
                self._last_click_through = click_through
            except Exception:
                log.debug("click-through update failed", exc_info=True)
        border_hex = _STATE_BORDER_HEX.get(card.state, "#38bdf8")
        try:
            apply_win11_rounded_corners(self._hwnd, border_hex=border_hex)
        except Exception:
            log.debug("Win11 rounded corners update failed", exc_info=True)

    def _render_to_window(self, kind: str, payload: Any) -> None:
        win = self._window
        if win is None:
            return
        if kind == "card" and isinstance(payload, OSDContractCard):
            self._apply_window_styles(payload)
            js_payload = self._serialize_card(payload)
            try:
                win.show()
            except Exception:
                pass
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
        elif kind == "hide":
            try:
                win.evaluate_js("window.botexHud && window.botexHud.hide()")
            except Exception:
                pass
            try:
                win.hide()
            except Exception:
                pass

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
                self.sm.transition(OSDContractCard(state=VoiceEventName.HIDDEN, title=""))
                self._render_to_window("hide", None)
                continue
            if kind == "level":
                if level_renderer is not None:
                    level_renderer(float(payload))
                self._render_to_window("level", payload)
                continue
            if kind == "card" and isinstance(payload, OSDContractCard):
                if not self.sm.transition(payload):
                    log.debug(
                        "WebViewOSD rejected transition %s -> %s",
                        self.sm.state.value,
                        payload.state.value,
                    )
                    continue
                if payload.state in _TERMINAL_STATES:
                    self._schedule_auto_hide()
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

    def _position_bottom_right(self) -> tuple[int, int]:
        if sys.platform != "win32":
            return (100, 100)
        try:
            import ctypes

            sw = int(ctypes.windll.user32.GetSystemMetrics(0))
            sh = int(ctypes.windll.user32.GetSystemMetrics(1))
            return (max(16, sw - HUD_WIDTH - 24), max(16, sh - HUD_HEIGHT - 68))
        except Exception:
            return (100, 100)

    def run_mainloop(self) -> None:
        """Launch the frameless WebView2 overlay and drain events until shutdown."""
        wv = self._webview
        if wv is None:
            import webview as wv  # type: ignore

        title = "BoteX Assistant HUD"
        x, y = self._position_bottom_right()
        api = _HudJsApi(
            on_confirm=self._on_confirm,
            on_backlog=self._on_backlog,
            on_cancel=self._on_cancel,
        )
        html_doc = build_hud_html(tts_badge=self._tts_badge)
        self._window = wv.create_window(
            title,
            html=html_doc,
            width=HUD_WIDTH,
            height=HUD_HEIGHT,
            x=x,
            y=y,
            frameless=True,
            on_top=True,
            transparent=True,
            easy_drag=False,
            focus=False,
            hidden=True,
            js_api=api,
        )

        def _pump() -> None:
            time.sleep(0.15)
            self._hwnd = self._resolve_win32_hwnd(title)
            if self._hwnd:
                try:
                    apply_noactivate_exstyle(self._hwnd)
                    apply_click_through_exstyle(self._hwnd, click_through=True)
                    apply_win11_rounded_corners(self._hwnd, border_hex="#38bdf8")
                    self._last_click_through = True
                except Exception:
                    log.debug("Initial Win32 WebView2 style setup failed", exc_info=True)
            while not self._stop_event.is_set():
                self.drain_once()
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
    tts_badge: str = "PIPER",
    probe_fn: Callable[[], Dict[str, Any]] = probe_webview2_environment,
) -> TransientOSD | WebViewOSD:
    """Create the configured OSD backend with automatic fallback to `TransientOSD`."""
    selected = normalize_osd_backend(backend)
    if selected == "tk":
        return TransientOSD(
            auto_hide_ms=auto_hide_ms,
            on_confirm=on_confirm,
            on_backlog=on_backlog,
            on_cancel=on_cancel,
        )
    probe = probe_fn()
    if probe.get("available"):
        return WebViewOSD(
            auto_hide_ms=auto_hide_ms,
            on_confirm=on_confirm,
            on_backlog=on_backlog,
            on_cancel=on_cancel,
            tts_badge=tts_badge,
        )
    if selected == "webview":
        log.warning("WebView2 OSD requested but unavailable: %s", probe.get("detail"))
    return TransientOSD(
        auto_hide_ms=auto_hide_ms,
        on_confirm=on_confirm,
        on_backlog=on_backlog,
        on_cancel=on_cancel,
    )


__all__ = [
    "HUD_HEIGHT",
    "HUD_WIDTH",
    "OSD_BACKENDS",
    "WS_EX_LAYERED",
    "WS_EX_TRANSPARENT",
    "WebViewOSD",
    "apply_click_through_exstyle",
    "create_osd",
    "normalize_osd_backend",
    "probe_webview2_environment",
]
