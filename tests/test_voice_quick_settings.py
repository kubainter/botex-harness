"""Hermetic unit tests for Plan 136 WebView2 Quick Settings Popover."""

from __future__ import annotations

from botex.voice.audio_devices import AudioDeviceInfo
from botex.voice.quick_settings_assets import (
    QUICK_SETTINGS_CSP,
    QUICK_SETTINGS_HEIGHT_PX,
    QUICK_SETTINGS_WIDTH_PX,
    build_quick_settings_html,
)
from botex.voice.quick_settings_webview import (
    QuickSettingsPopover,
    _InputLevelPreview,
    compute_popover_geometry,
    serialize_devices_for_ui,
)
from botex.voice.tray_win32 import MENU_ID_QUICK_SETTINGS, Win32TrayController


def test_quick_settings_html_csp_and_xss_safety() -> None:
    doc = build_quick_settings_html()
    assert QUICK_SETTINGS_CSP in doc
    assert "default-src 'none'" in doc
    assert "innerHTML" not in doc
    assert "http://" not in doc
    assert "https://" not in doc
    assert "prefers-reduced-motion: reduce" in doc
    assert 'role="switch"' in doc
    assert 'role="meter"' in doc
    assert "SAPI5 fallback uses Windows default." in doc


def test_compute_popover_geometry_clamps_to_work_area() -> None:
    geom = compute_popover_geometry(
        work_area_x=0,
        work_area_y=0,
        work_area_w=1920,
        work_area_h=1040,
        anchor_x=1850,
    )
    assert geom["width"] == QUICK_SETTINGS_WIDTH_PX
    assert geom["height"] == QUICK_SETTINGS_HEIGHT_PX
    assert geom["x"] + geom["width"] <= 1920 - 12
    assert geom["y"] + geom["height"] <= 1040 - 12

    left_geom = compute_popover_geometry(
        work_area_x=0,
        work_area_y=0,
        work_area_w=1920,
        work_area_h=1040,
        anchor_x=-50,
    )
    assert left_geom["x"] == 12


def test_serialize_devices_for_ui_preserves_key_and_default_flag() -> None:
    dev = AudioDeviceInfo(
        index=48,
        name="Mikrofon (4 — Arctis Nova Pro Wireless)",
        hostapi="Windows WASAPI",
        max_input_channels=2,
        max_output_channels=0,
        is_default_input=True,
    )
    rows = serialize_devices_for_ui([dev], direction="input")
    assert len(rows) == 1
    assert rows[0]["key"] == dev.selection_key
    assert rows[0]["is_default"] is True


def test_input_level_preview_lifecycle_and_busy_guard() -> None:
    events: list[tuple[str, object]] = []
    levels: list[tuple[float, str]] = []

    class _FakeStream:
        def start(self) -> None:
            events.append(("start", True))

        def stop(self) -> None:
            events.append(("stop", True))

        def close(self) -> None:
            events.append(("close", True))

    class _FakeSD:
        def InputStream(self, **kwargs):
            events.append(("open", kwargs.get("device")))
            return _FakeStream()

    busy = [False]
    preview = _InputLevelPreview(
        on_level=lambda rms, hint: levels.append((rms, hint)),
        is_capture_active=lambda: busy[0],
        sounddevice_module=_FakeSD(),
    )
    assert preview.start(48) is True
    assert preview.is_running is True
    assert ("open", 48) in events

    preview.stop()
    assert preview.is_running is False
    assert ("stop", True) in events
    assert ("close", True) in events

    busy[0] = True
    assert preview.start(48) is False
    assert preview.is_running is False
    assert levels[-1][1] == "Microphone busy (recording)"


def test_popover_build_ui_state_warns_when_saved_device_offline() -> None:
    popover = QuickSettingsPopover(
        get_state=lambda: {
            "input_device": "Windows WASAPI|Unplugged Mic",
            "output_device": "",
            "daemon_connected": True,
            "mode": "ptt",
            "toggles": {"dnd": True},
        },
        input_provider=lambda: [],
        output_provider=lambda: [],
        resolve_device_fn=lambda _sel, _dir: None,
    )
    state = popover.build_ui_state()
    assert state["input_warning"] == "Saved device offline — using System default"
    assert state["output_warning"] == ""
    assert state["daemon_connected"] is True
    assert state["toggles"] == {"dnd": True}
    assert state["input_device"] == "Windows WASAPI|Unplugged Mic"


def test_tray_quick_settings_item_and_fallback_coexist() -> None:
    opened: list[bool] = []
    tray = Win32TrayController(
        on_open_quick_settings=lambda: opened.append(True),
        audio_input_provider=lambda: [],
        audio_output_provider=lambda: [],
    )
    items = tray.build_menu()
    assert items[0].item_id == MENU_ID_QUICK_SETTINGS
    assert items[1].separator is True
    assert tray.handle_menu_command(MENU_ID_QUICK_SETTINGS) is True
    assert opened == [True]


def test_popover_fallback_when_webview2_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(
        "botex.voice.quick_settings_webview.probe_webview2_environment",
        lambda: {"available": False},
    )
    popover = QuickSettingsPopover(get_state=lambda: {})
    assert popover.show() is False
    assert popover.is_visible is False
