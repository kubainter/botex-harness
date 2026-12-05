"""Unit tests for Stage 2B of Plan 039 (`tts_win32`, `osd_tk`, `tray_win32`)."""

from __future__ import annotations

import base64
import io
import time

from botex.voice.osd_tk import (
    GWL_EXSTYLE,
    OSD_EXSTYLE_FLAGS,
    OSD_SWP_FLAGS,
    OSDStateMachine,
    TransientOSD,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    apply_noactivate_exstyle,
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
