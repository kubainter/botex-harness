"""WebView2 Quick Settings Popover controller for BoteX Ears (Plan 136).

Opens a compact, frameless dark popover anchored near the Windows system tray
with deduplicated WASAPI audio selectors, a live RMS preview meter (strictly
active ONLY while the popover is visible and paused during active capture),
activation-mode switching, and privacy/duplex toggles.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from typing import Any, Callable, Dict, Optional

from botex.voice.audio_devices import (
    AudioDeviceInfo,
    clean_device_text,
    is_default_selection,
    query_audio_devices,
    resolve_audio_device,
)
from botex.voice.capture import SAMPLE_RATE_HZ, compute_rms_level
from botex.voice.osd_webview import apply_win11_corner_preferences, probe_webview2_environment
from botex.voice.quick_settings_assets import (
    QUICK_SETTINGS_HEIGHT_PX,
    QUICK_SETTINGS_WIDTH_PX,
    build_quick_settings_html,
)

log = logging.getLogger(__name__)

_ANCHOR_MARGIN_PX = 12
_LEVEL_INTERVAL_S = 0.045
_ALLOWED_MODES = {"ptt": "ptt", "muted": "muted"}
_ALLOWED_EGRESS_POLICIES = {
    "off": "off",
    "local_only": "local_only",
    "cloud_allowed": "cloud_allowed",
}
_ALLOWED_TOGGLES = {
    "multi_turn": "multi_turn",
    "dnd": "dnd",
    "privacy": "privacy",
    "headphone": "headphone",
}


def compute_popover_geometry(
    *,
    work_area_x: int = 0,
    work_area_y: int = 0,
    work_area_w: int = 1920,
    work_area_h: int = 1040,
    anchor_x: Optional[int] = None,
    width: int = QUICK_SETTINGS_WIDTH_PX,
    height: int = QUICK_SETTINGS_HEIGHT_PX,
    margin: int = _ANCHOR_MARGIN_PX,
) -> Dict[str, int]:
    """Place the popover near the tray/bottom-right work area, clamped on screen."""
    w = max(240, min(int(width), max(240, int(work_area_w) - margin * 2)))
    h = max(240, min(int(height), max(240, int(work_area_h) - margin * 2)))
    min_x = int(work_area_x) + margin
    max_x = int(work_area_x) + int(work_area_w) - w - margin
    min_y = int(work_area_y) + margin
    max_y = int(work_area_y) + int(work_area_h) - h - margin

    desired_x = (int(anchor_x) - w // 2) if anchor_x is not None else max_x
    x = max(min_x, min(desired_x, max_x)) if max_x >= min_x else int(work_area_x)
    y = max_y if max_y >= min_y else int(work_area_y)
    return {"x": x, "y": y, "width": w, "height": h}


def _get_work_area() -> tuple[int, int, int, int]:
    if sys.platform != "win32":
        return (0, 0, 1920, 1040)
    try:
        import ctypes
        from ctypes import wintypes

        rect = wintypes.RECT()
        # SPI_GETWORKAREA = 0x0030
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            return (
                int(rect.left),
                int(rect.top),
                int(rect.right - rect.left),
                int(rect.bottom - rect.top),
            )
    except Exception:
        pass
    return (0, 0, 1920, 1040)


def _get_cursor_x() -> Optional[int]:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        pt = wintypes.POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x)
    except Exception:
        pass
    return None


def serialize_devices_for_ui(
    devices: list[AudioDeviceInfo],
    *,
    direction: str,
) -> list[Dict[str, Any]]:
    is_input = direction == "input"
    rows: list[Dict[str, Any]] = []
    for dev in devices:
        rows.append(
            {
                "key": dev.selection_key,
                "label": clean_device_text(dev.name, max_len=48) or dev.selection_key,
                "is_default": bool(dev.is_default_input if is_input else dev.is_default_output),
            }
        )
    return rows


class _InputLevelPreview:
    """Short-lived RAM-only RMS preview stream active ONLY while the popover is open."""

    def __init__(
        self,
        *,
        on_level: Callable[[float, str], None],
        is_capture_active: Optional[Callable[[], bool]] = None,
        sounddevice_module: Any = None,
        sample_rate_hz: int = SAMPLE_RATE_HZ,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._on_level = on_level
        self._is_capture_active = is_capture_active
        self._sd = sounddevice_module
        self._sample_rate_hz = int(sample_rate_hz)
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._stream: Any = None
        self._running = False
        self._device: Optional[int | str] = None
        self._last_emit_ts = 0.0

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def current_device(self) -> Optional[int | str]:
        with self._lock:
            return self._device

    def _get_sounddevice(self) -> Any:
        if self._sd is None:
            import sounddevice as sd

            self._sd = sd
        return self._sd

    def _on_audio(self, indata: Any, frames: int, time_info: Any, status: Any) -> None:
        del frames, time_info, status
        if not self._running:
            return
        if self._is_capture_active is not None and self._is_capture_active():
            return
        now = self._monotonic()
        if now - self._last_emit_ts < _LEVEL_INTERVAL_S:
            return
        self._last_emit_ts = now
        if hasattr(indata, "reshape"):
            flat = indata.reshape(-1).tolist()
        else:
            flat = [row[0] if isinstance(row, (list, tuple)) else row for row in indata]
        try:
            self._on_level(compute_rms_level(flat), "")
        except Exception:
            pass

    def start(self, device: Optional[int | str]) -> bool:
        self.stop()
        if self._is_capture_active is not None and self._is_capture_active():
            self._on_level(0.0, "Microphone busy (recording)")
            return False
        try:
            from botex.voice.audio_devices import open_input_stream_with_fallback

            sd = self._get_sounddevice()
            stream, _actual_rate = open_input_stream_with_fallback(
                sd,
                device=device,
                preferred_rate_hz=self._sample_rate_hz,
                channels=1,
                callback=self._on_audio,
            )
            stream.start()
        except Exception:
            log.debug("Quick Settings RMS preview failed to open device=%r", device, exc_info=True)
            self._on_level(0.0, "Unable to open input device")
            return False
        with self._lock:
            self._stream = stream
            self._device = device
            self._running = True
            self._last_emit_ts = 0.0
        return True

    def stop(self) -> None:
        with self._lock:
            stream = self._stream
            self._stream = None
            self._running = False
            self._last_emit_ts = 0.0
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
        try:
            self._on_level(0.0, "")
        except Exception:
            pass


class _QuickSettingsJsApi:
    """Thin allowlisted JS -> Python bridge for the WebView2 Quick Settings popover."""

    def __init__(self, popover: "QuickSettingsPopover") -> None:
        self._popover = popover

    def set_input(self, selection: Any) -> None:
        self._popover._handle_set_input(clean_device_text(selection))

    def set_output(self, selection: Any) -> None:
        self._popover._handle_set_output(clean_device_text(selection))

    def test_output(self) -> None:
        self._popover._handle_test_output()

    def set_mode(self, mode: Any) -> None:
        canonical = _ALLOWED_MODES.get(str(mode or "").strip().lower())
        if canonical is not None:
            self._popover._handle_set_mode(canonical)

    def set_toggle(self, name: Any, enabled: Any) -> None:
        canonical = _ALLOWED_TOGGLES.get(str(name or "").strip().lower())
        if canonical is not None:
            self._popover._handle_set_toggle(canonical, bool(enabled))

    def set_egress_policy(self, policy: Any) -> None:
        canonical = _ALLOWED_EGRESS_POLICIES.get(str(policy or "").strip().lower())
        if canonical is not None:
            self._popover._handle_set_egress_policy(canonical)

    def dismiss(self) -> None:
        self._popover.hide()

    def quit_app(self) -> None:
        self._popover._handle_quit()


class QuickSettingsPopover:
    """Manages a hidden-by-default WebView2 Quick Settings popover window."""

    def __init__(
        self,
        *,
        get_state: Callable[[], Dict[str, Any]],
        on_set_input: Optional[Callable[[str], None]] = None,
        on_set_output: Optional[Callable[[str], None]] = None,
        on_test_output: Optional[Callable[[], None]] = None,
        on_set_mode: Optional[Callable[[str], None]] = None,
        on_set_toggle: Optional[Callable[[str, bool], None]] = None,
        on_set_egress_policy: Optional[Callable[[str], None]] = None,
        on_quit: Optional[Callable[[], None]] = None,
        is_capture_active: Optional[Callable[[], bool]] = None,
        input_provider: Optional[Callable[[], list[AudioDeviceInfo]]] = None,
        output_provider: Optional[Callable[[], list[AudioDeviceInfo]]] = None,
        resolve_device_fn: Optional[Callable[[str, str], Optional[int]]] = None,
        sounddevice_module: Any = None,
    ) -> None:
        self._get_state = get_state
        self._on_set_input = on_set_input
        self._on_set_output = on_set_output
        self._on_test_output = on_test_output
        self._on_set_mode = on_set_mode
        self._on_set_toggle = on_set_toggle
        self._on_set_egress_policy = on_set_egress_policy
        self._on_quit = on_quit
        self._input_provider = input_provider or (lambda: query_audio_devices("input"))
        self._output_provider = output_provider or (lambda: query_audio_devices("output"))
        self._resolve_device_fn = resolve_device_fn or (
            lambda sel, direction: resolve_audio_device(sel, direction)
        )
        self._preview = _InputLevelPreview(
            on_level=self._push_level,
            is_capture_active=is_capture_active,
            sounddevice_module=sounddevice_module,
        )
        self._window: Any = None
        self._visible = False
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._closed = False
        self._api = _QuickSettingsJsApi(self)

    @property
    def is_visible(self) -> bool:
        with self._lock:
            return self._visible

    def build_ui_state(self) -> Dict[str, Any]:
        raw = dict(self._get_state() or {})
        in_sel = clean_device_text(raw.get("input_device") or "")
        out_sel = clean_device_text(raw.get("output_device") or "")
        try:
            in_devices = list(self._input_provider() or [])
        except Exception:
            in_devices = []
        try:
            out_devices = list(self._output_provider() or [])
        except Exception:
            out_devices = []

        in_warn = ""
        if not is_default_selection(in_sel):
            try:
                if self._resolve_device_fn(in_sel, "input") is None:
                    in_warn = "Saved device offline — using System default"
            except Exception:
                in_warn = "Saved device offline — using System default"

        out_warn = ""
        if not is_default_selection(out_sel):
            try:
                if self._resolve_device_fn(out_sel, "output") is None:
                    out_warn = "Saved device offline — using System default"
            except Exception:
                out_warn = "Saved device offline — using System default"

        return {
            "inputs": serialize_devices_for_ui(in_devices, direction="input"),
            "outputs": serialize_devices_for_ui(out_devices, direction="output"),
            "input_device": in_sel,
            "output_device": out_sel,
            "input_warning": in_warn,
            "output_warning": out_warn,
            "daemon_connected": bool(raw.get("daemon_connected", False)),
            "mode": _ALLOWED_MODES.get(str(raw.get("mode") or "ptt").lower(), "ptt"),
            "egress_policy": _ALLOWED_EGRESS_POLICIES.get(
                str(raw.get("egress_policy") or "local_only").strip().lower(), "local_only"
            ),
            "toggles": dict(raw.get("toggles") or {}),
        }

    def _eval_js(self, script: str) -> None:
        win = self._window
        if win is None:
            return
        try:
            win.evaluate_js(script)
        except Exception:
            pass

    def _push_state(self) -> None:
        payload = json.dumps(self.build_ui_state(), ensure_ascii=False)
        self._eval_js(f"window.__botexApplyState && window.__botexApplyState({payload});")

    def _push_level(self, rms: float, hint: str) -> None:
        if not self.is_visible:
            return
        hint_json = json.dumps(str(hint or ""), ensure_ascii=False)
        self._eval_js(
            f"window.__botexSetLevel && window.__botexSetLevel({float(rms):.4f}, {hint_json});"
        )

    def _start_preview_for(self, selection: str) -> None:
        device: Optional[int] = None
        if not is_default_selection(selection):
            try:
                device = self._resolve_device_fn(selection, "input")
            except Exception:
                device = None
        self._preview.start(device)

    def _handle_set_input(self, selection: str) -> None:
        if self._on_set_input is not None:
            self._on_set_input(selection)
        if self.is_visible:
            self._start_preview_for(selection)
            self._push_state()

    def _handle_set_output(self, selection: str) -> None:
        if self._on_set_output is not None:
            self._on_set_output(selection)
        if self.is_visible:
            self._push_state()

    def _handle_test_output(self) -> None:
        if self._on_test_output is not None:
            self._on_test_output()

    def _handle_set_mode(self, mode: str) -> None:
        if self._on_set_mode is not None:
            self._on_set_mode(mode)
        if self.is_visible:
            self._push_state()

    def _handle_set_toggle(self, name: str, enabled: bool) -> None:
        if self._on_set_toggle is not None:
            self._on_set_toggle(name, enabled)

    def _handle_set_egress_policy(self, policy: str) -> None:
        if self._on_set_egress_policy is not None:
            self._on_set_egress_policy(policy)
        if self.is_visible:
            self._push_state()

    def _handle_quit(self) -> None:
        self.hide()
        if self._on_quit is not None:
            self._on_quit()

    def _attach_existing_loop_window(self, webview: Any) -> bool:
        wa_x, wa_y, wa_w, wa_h = _get_work_area()
        geom = compute_popover_geometry(
            work_area_x=wa_x,
            work_area_y=wa_y,
            work_area_w=wa_w,
            work_area_h=wa_h,
            anchor_x=_get_cursor_x(),
        )
        try:
            window = webview.create_window(
                "BoteX Ears Quick Settings",
                html=build_quick_settings_html(),
                js_api=self._api,
                x=geom["x"],
                y=geom["y"],
                width=geom["width"],
                height=geom["height"],
                frameless=True,
                on_top=True,
                easy_drag=False,
                hidden=True,
                background_color="#0b1120",
            )
        except Exception:
            log.debug("Quick Settings failed to attach window to existing loop", exc_info=True)
            return False
        self._window = window
        if sys.platform == "win32":
            try:
                import ctypes

                hwnd = ctypes.windll.user32.FindWindowW(None, "BoteX Ears Quick Settings")
                if hwnd:
                    apply_win11_corner_preferences(int(hwnd))
            except Exception:
                pass
        return True

    def _ensure_window_thread(self) -> bool:
        if self._closed:
            return False
        if self._window is not None:
            return True
        if self._thread is not None and self._thread.is_alive():
            return self._ready.wait(timeout=3.0)
        probe = probe_webview2_environment()
        if not probe.get("available"):
            return False
        # Reuse the active pywebview GUI loop when WebViewOSD already started it.
        try:
            import webview

            if list(getattr(webview, "windows", ()) or ()):
                return self._attach_existing_loop_window(webview)
        except Exception:
            pass
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run_webview_thread,
            name="botex-ears-quick-settings",
            daemon=True,
        )
        self._thread.start()
        return self._ready.wait(timeout=4.0)

    def _run_webview_thread(self) -> None:
        try:
            import webview
        except Exception:
            self._ready.set()
            return
        wa_x, wa_y, wa_w, wa_h = _get_work_area()
        geom = compute_popover_geometry(
            work_area_x=wa_x,
            work_area_y=wa_y,
            work_area_w=wa_w,
            work_area_h=wa_h,
            anchor_x=_get_cursor_x(),
        )
        window = webview.create_window(
            "BoteX Ears Quick Settings",
            html=build_quick_settings_html(),
            js_api=self._api,
            x=geom["x"],
            y=geom["y"],
            width=geom["width"],
            height=geom["height"],
            frameless=True,
            on_top=True,
            easy_drag=False,
            hidden=True,
            background_color="#0b1120",
        )
        self._window = window

        def _on_loaded() -> None:
            if sys.platform == "win32":
                try:
                    import ctypes

                    hwnd = ctypes.windll.user32.FindWindowW(None, "BoteX Ears Quick Settings")
                    if hwnd:
                        apply_win11_corner_preferences(int(hwnd))
                except Exception:
                    pass
            self._ready.set()

        window.events.loaded += _on_loaded
        try:
            webview.start(debug=False)
        except Exception:
            log.debug("Quick Settings WebView2 loop exited", exc_info=True)
        finally:
            self._preview.stop()
            self._window = None
            with self._lock:
                self._visible = False
            self._ready.set()

    def toggle(self) -> bool:
        if self.is_visible:
            self.hide()
            return False
        return self.show()

    def show(self) -> bool:
        if self._closed:
            return False
        if not self._ensure_window_thread() or self._window is None:
            return False
        wa_x, wa_y, wa_w, wa_h = _get_work_area()
        geom = compute_popover_geometry(
            work_area_x=wa_x,
            work_area_y=wa_y,
            work_area_w=wa_w,
            work_area_h=wa_h,
            anchor_x=_get_cursor_x(),
        )
        try:
            self._window.move(geom["x"], geom["y"])
            self._window.resize(geom["width"], geom["height"])
            self._window.show()
        except Exception:
            return False
        with self._lock:
            self._visible = True
        state = self.build_ui_state()
        self._push_state()
        self._start_preview_for(state["input_device"])
        return True

    def hide(self) -> None:
        with self._lock:
            was_visible = self._visible
            self._visible = False
        self._preview.stop()
        if was_visible and self._window is not None:
            try:
                self._window.hide()
            except Exception:
                pass

    def stop(self) -> None:
        self._closed = True
        self.hide()
        win = self._window
        self._window = None
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass


__all__ = [
    "QuickSettingsPopover",
    "compute_popover_geometry",
    "serialize_devices_for_ui",
]
