"""Unit tests for Stage 2B of Plan 039 (`tts_win32`, `osd_tk`, `tray_win32`)."""

from __future__ import annotations

import base64
import io
import logging
import time

from botex.voice.osd_tk import (
    DWMWA_BORDER_COLOR,
    DWMWA_WINDOW_CORNER_PREFERENCE,
    GWL_EXSTYLE,
    OSD_EXSTYLE_FLAGS,
    OSD_STATE_ACCENTS,
    OSD_SWP_FLAGS,
    OSDStateMachine,
    TransientOSD,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    apply_noactivate_exstyle,
    apply_win11_rounded_corners,
    hex_to_colorref,
    resolve_toplevel_hwnd,
)
from botex.voice.tray_win32 import (
    MENU_ID_DAEMON_STATUS,
    MENU_ID_MODE_MUTED,
    MENU_ID_MODE_PTT,
    MENU_ID_MODE_WAKE_SOON,
    MENU_ID_QUIT,
    Win32TrayController,
)
from botex.voice.tts_win32 import Win32SapiTTS
from botex.voice.types import ActivationMode, OSDContractCard, VoiceEventName


class _FakeProc:
    def __init__(self, header: str = "VOICE_SELECTED:pl\n") -> None:
        self.lines: list[str] = []
        self.terminated = False
        self.stdout = io.StringIO(header)
        self.stdin = self

    def write(self, data: str) -> int:
        self.lines.append(data.rstrip("\n"))
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def poll(self):
        return 0 if self.terminated else None

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout=None) -> int:
        del timeout
        return 0

    def kill(self) -> None:
        self.terminated = True


class _FakeUser32:
    def __init__(self, initial_style: int = 0x100) -> None:
        self.style = initial_style
        self.ptr_called = False
        self.non_ptr_called = False
        self.swp_calls: list[tuple] = []

    def GetWindowLongPtrW(self, hwnd, idx):
        del hwnd, idx
        self.ptr_called = True
        return self.style

    def SetWindowLongPtrW(self, hwnd, idx, val):
        del hwnd, idx
        self.ptr_called = True
        self.style = val
        return val

    def GetWindowLongW(self, hwnd, idx):
        del hwnd, idx
        self.non_ptr_called = True
        return self.style

    def SetWindowLongW(self, hwnd, idx, val):
        del hwnd, idx
        self.non_ptr_called = True
        self.style = val
        return val

    def SetWindowPos(self, hwnd, after, x, y, cx, cy, flags):
        self.swp_calls.append((hwnd, after, x, y, cx, cy, flags))
        return 1


class _FakeTrayBackend:
    def __init__(self) -> None:
        self.tooltips: list[str] = []
        self.added = False
        self.removed = False

    def add_icon(self, tooltip: str) -> None:
        self.added = True
        self.tooltips.append(tooltip)

    def update_tooltip(self, tooltip: str) -> None:
        self.tooltips.append(tooltip)

    def remove_icon(self) -> None:
        self.removed = True


def test_tts_speak_cancel_and_shutdown_protocol() -> None:
    proc = _FakeProc(header="VOICE_SELECTED:default\n")
    tts = Win32SapiTTS(spawn_fn=lambda: proc, enabled=True)
    try:
        tts.speak("Zlecenie dodane do kolejki")
        time.sleep(0.08)
        tts.cancel()
        time.sleep(0.08)
    finally:
        tts.shutdown()

    speak_lines = [l for l in proc.lines if l.startswith("SPEAK ")]
    assert len(speak_lines) == 1
    decoded = base64.b64decode(speak_lines[0].split(" ", 1)[1]).decode("utf-8")
    assert decoded == "Zlecenie dodane do kolejki"
    assert "CANCEL" in proc.lines
    assert "QUIT" in proc.lines
    assert proc.terminated is True
    assert "default voice" in tts.voice_notice


def test_osd_apply_noactivate_exstyle_64bit_and_32bit() -> None:
    u64 = _FakeUser32(initial_style=0x00000100)
    updated64 = apply_noactivate_exstyle(1234, user32=u64, is_64bit=True)
    assert u64.ptr_called is True
    assert u64.non_ptr_called is False
    assert (updated64 & WS_EX_TOPMOST) == WS_EX_TOPMOST
    assert (updated64 & WS_EX_NOACTIVATE) == WS_EX_NOACTIVATE
    assert (updated64 & WS_EX_TOOLWINDOW) == WS_EX_TOOLWINDOW
    assert (updated64 & OSD_EXSTYLE_FLAGS) == OSD_EXSTYLE_FLAGS
    assert u64.swp_calls[0][-1] == OSD_SWP_FLAGS

    u32 = _FakeUser32(initial_style=0)
    apply_noactivate_exstyle(5678, user32=u32, is_64bit=False)
    assert u32.non_ptr_called is True
    assert GWL_EXSTYLE == -20


def test_osd_state_machine_and_queue_marshaling() -> None:
    sm = OSDStateMachine()
    assert sm.state == VoiceEventName.HIDDEN
    # Invalid direct HIDDEN -> DISPATCHED rejected
    assert sm.transition(OSDContractCard(state=VoiceEventName.DISPATCHED, title="bad")) is False
    assert sm.state == VoiceEventName.HIDDEN

    rendered: list[VoiceEventName] = []
    osd = TransientOSD()
    osd.post_card(OSDContractCard(state=VoiceEventName.LISTENING, title="Listening..."))
    osd.post_card(OSDContractCard(state=VoiceEventName.PROCESSING, title="Transcribing..."))
    osd.post_card(
        OSDContractCard(
            state=VoiceEventName.CONTRACT,
            title="Order draft",
            repo_hint="harness",
            target_label="botex",
            mode_label="edit",
            show_actions=True,
        )
    )
    osd.post_card(OSDContractCard(state=VoiceEventName.BUFFERED_OFFLINE, title="Saved offline"))
    osd.post_hide()

    count = osd.drain_once(renderer=lambda c: rendered.append(c.state))
    assert count == 5
    assert rendered == [
        VoiceEventName.LISTENING,
        VoiceEventName.PROCESSING,
        VoiceEventName.CONTRACT,
        VoiceEventName.BUFFERED_OFFLINE,
        VoiceEventName.HIDDEN,
    ]
    assert osd.machine.state == VoiceEventName.HIDDEN


def test_tray_controller_menu_toggles_and_tooltips() -> None:
    backend = _FakeTrayBackend()
    modes: list[ActivationMode] = []
    status_clicks: list[bool] = []
    quit_clicks: list[bool] = []

    tray = Win32TrayController(
        on_mode_change=modes.append,
        on_daemon_status=lambda: status_clicks.append(True),
        on_quit=lambda: quit_clicks.append(True),
        backend=backend,
    )
    tray.start()
    time.sleep(0.05)
    try:
        assert tray.current_tooltip() == "BoteX Ears — Daemon Offline"
        tray.set_daemon_connected(True)
        assert tray.current_tooltip() == "BoteX Ears — Connected"

        menu = {m.item_id: m for m in tray.build_menu()}
        assert menu[MENU_ID_MODE_PTT].checked is True
        assert menu[MENU_ID_MODE_WAKE_SOON].enabled is False
        assert tray.handle_menu_command(MENU_ID_MODE_WAKE_SOON) is False

        assert tray.handle_menu_command(MENU_ID_MODE_MUTED) is True
        assert tray.mode == ActivationMode.MUTED
        assert tray.current_tooltip() == "BoteX Ears — Muted"

        assert tray.handle_menu_command(MENU_ID_MODE_PTT) is True
        assert tray.mode == ActivationMode.PTT
        assert modes == [ActivationMode.MUTED, ActivationMode.PTT]

        assert tray.handle_menu_command(MENU_ID_DAEMON_STATUS) is True
        assert tray.handle_menu_command(MENU_ID_QUIT) is True
        assert status_clicks == [True]
        assert quit_clicks == [True]
    finally:
        tray.stop()

    assert backend.added is True
    assert backend.removed is True


def test_resolve_toplevel_hwnd_prefers_wm_frame_then_get_parent() -> None:
    class _RootFrame:
        def wm_frame(self) -> str:
            return "0x2000"

        def winfo_id(self) -> int:
            return 1000

    assert resolve_toplevel_hwnd(_RootFrame()) == 0x2000

    class _RootChildOnly:
        def wm_frame(self) -> str:
            return "0x0"

        def winfo_id(self) -> int:
            return 1000

    class _User32Parent:
        def GetParent(self, hwnd: int) -> int:
            return 9000 if hwnd == 1000 else 0

    assert resolve_toplevel_hwnd(_RootChildOnly(), user32=_User32Parent()) == 9000

    class _User32NoParent:
        def GetParent(self, hwnd: int) -> int:
            del hwnd
            return 0

    assert resolve_toplevel_hwnd(_RootChildOnly(), user32=_User32NoParent()) == 1000


def test_osd_drain_once_logs_rejected_transition(caplog) -> None:
    osd = TransientOSD()
    with caplog.at_level(logging.WARNING, logger="botex.voice.osd_tk"):
        osd.post_card(OSDContractCard(state=VoiceEventName.DISPATCHED, title="premature"))
        osd.drain_once(renderer=lambda _c: None)
    assert any("Rejected invalid OSD transition" in r.message for r in caplog.records)
    assert osd.machine.state == VoiceEventName.HIDDEN


def test_osd_render_auto_hide_show_actions_accent_and_badge() -> None:
    class _FakeVar:
        def __init__(self) -> None:
            self.value = ""

        def set(self, v: str) -> None:
            self.value = v

    class _FakeCanvas:
        def __init__(self) -> None:
            self.configs: list[tuple] = []

        def itemconfig(self, item, **kwargs) -> None:
            self.configs.append((item, kwargs))

    class _FakeBtnRow:
        def __init__(self) -> None:
            self.packed = False
            self.pack_calls = 0
            self.forget_calls = 0

        def pack(self, **_kwargs) -> None:
            self.packed = True
            self.pack_calls += 1

        def pack_forget(self) -> None:
            self.packed = False
            self.forget_calls += 1

    class _FakeRoot:
        def __init__(self) -> None:
            self.visible = False
            self.after_calls: list[tuple[int, object]] = []
            self.cancelled: list[str] = []
            self._seq = 0

        def withdraw(self) -> None:
            self.visible = False

        def deiconify(self) -> None:
            self.visible = True

        def after(self, ms: int, fn):
            self._seq += 1
            token = f"after-{self._seq}"
            self.after_calls.append((ms, fn))
            return token

        def after_cancel(self, token: str) -> None:
            self.cancelled.append(token)

    osd = TransientOSD(auto_hide_ms=3200, backend_label="piper")
    root = _FakeRoot()
    canvas = _FakeCanvas()
    btn_row = _FakeBtnRow()
    osd._root = root
    osd._title_var = _FakeVar()
    osd._body_var = _FakeVar()
    osd._meta_var = _FakeVar()
    osd._badge_var = _FakeVar()
    osd._accent_canvas = canvas
    osd._accent_dot = "dot-1"
    osd._btn_row = btn_row
    osd._btn_row_visible = False

    osd.post_card(OSDContractCard(state=VoiceEventName.LISTENING, title="Listening"))
    osd.post_card(OSDContractCard(state=VoiceEventName.PROCESSING, title="Processing"))
    osd.post_card(
        OSDContractCard(
            state=VoiceEventName.CONTRACT,
            title="Confirm order",
            body="Run tests",
            show_actions=True,
        )
    )
    osd.drain_once()
    assert root.visible is True
    assert btn_row.packed is True
    assert osd._badge_var.value == "PIPER"
    assert canvas.configs[-1][1]["fill"] == OSD_STATE_ACCENTS[VoiceEventName.CONTRACT]
    assert root.after_calls == []

    osd.set_backend_label("sapi5")
    osd.post_card(
        OSDContractCard(
            state=VoiceEventName.DISPATCHED,
            title="Sent",
            body="Order queued",
            show_actions=False,
        )
    )
    osd.drain_once()
    assert btn_row.packed is False
    assert osd._badge_var.value == "SAPI5"
    assert len(root.after_calls) == 1
    assert root.after_calls[0][0] == 3200

    # Firing auto-hide callback hides window cleanly
    root.after_calls[0][1]()
    osd.drain_once()
    assert root.visible is False
    assert osd.machine.state == VoiceEventName.HIDDEN


def test_hex_to_colorref_and_win11_rounded_corners() -> None:
    assert hex_to_colorref("#22C55E") == 0x005EC522
    assert hex_to_colorref("#38BDF8") == 0x00F8BD38

    calls: list[tuple[int, int]] = []

    class _FakeDwm:
        def DwmSetWindowAttribute(self, hwnd, attr, _ptr, _size) -> int:
            calls.append((hwnd, attr))
            return 0

    assert apply_win11_rounded_corners(4321, border_hex="#22C55E", dwmapi=_FakeDwm()) is True
    assert calls == [
        (4321, DWMWA_WINDOW_CORNER_PREFERENCE),
        (4321, DWMWA_BORDER_COLOR),
    ]
    assert apply_win11_rounded_corners(0, dwmapi=_FakeDwm()) is False


def test_osd_animate_step_pulses_orb_and_wave_only_in_active_states() -> None:
    class _FakeCanvas:
        def __init__(self) -> None:
            self.coords_calls: list[tuple] = []
            self.config_calls: list[tuple] = []

        def coords(self, *args) -> None:
            self.coords_calls.append(args)

        def itemconfig(self, *args, **kwargs) -> None:
            self.config_calls.append((args, kwargs))

    osd = TransientOSD()
    orb = _FakeCanvas()
    wave = _FakeCanvas()
    osd._accent_canvas = orb
    osd._orb_halo = "halo"
    osd._wave_canvas = wave
    osd._wave_bars = ["b0", "b1", "b2", "b3", "b4"]

    # HIDDEN: animation is a no-op
    osd._animate_step()
    assert orb.coords_calls == []
    assert wave.coords_calls == []

    # LISTENING: orb halo + 5 wave bars animate
    osd.machine.transition(OSDContractCard(state=VoiceEventName.LISTENING, title="Listening"))
    osd._animate_step()
    assert len(orb.coords_calls) == 1
    assert len(wave.coords_calls) == 5
