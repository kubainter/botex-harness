"""Unit tests for Stage 2B of Plan 039 (`tts_win32`, `osd_tk`, `tray_win32`) and Plan 074 OSD app wiring."""

from __future__ import annotations

import base64
import io
import logging
import time
from pathlib import Path
from typing import Any, Optional

from botex.voice.app import (
    BotexEarsApp,
    _voice_osd_backend,
    cli_ears,
    configure_voice_logging,
    run_doctor,
)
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
from botex.voice.osd_webview import WebViewOSD
from botex.voice.tray_win32 import (
    MENU_ID_DAEMON_STATUS,
    MENU_ID_MODE_MUTED,
    MENU_ID_MODE_PTT,
    MENU_ID_MODE_WAKE_SOON,
    MENU_ID_QUIT,
    Win32TrayController,
)
from botex.voice.tts_win32 import Win32SapiTTS
from botex.voice.types import ActivationMode, OSDContractCard, STTResult, VoiceEventName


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


class _StubTrigger:
    def register_handlers(self, *, on_trigger: Any) -> None:
        del on_trigger

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


class _StubSTT:
    def transcribe(self, samples: Any) -> None:
        del samples


class _StubRouter:
    def probe_daemon(self) -> Any:
        class _Probe:
            status = "offline"
            detail = "stub"

        return _Probe()


class _StubTray:
    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def set_daemon_connected(self, connected: bool) -> None:
        del connected


class _StubTTS:
    def __init__(self, active_backend: Optional[str] = None) -> None:
        if active_backend is not None:
            self.active_backend = active_backend

    def speak(self, text: str) -> None:
        del text

    def cancel(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


class _LevelRecorder:
    def __init__(self) -> None:
        self.level_cb: Optional[Any] = None

    def set_on_level(self, callback: Optional[Any]) -> None:
        self.level_cb = callback


class _LegacyRecorder:
    """Recorder predating `set_on_level` (no level support)."""


_UNSET = object()


def _build_app(
    swarm_home: Path,
    *,
    recorder: Any = None,
    osd: Any = None,
    tts: Any = _UNSET,
    osd_backend: Optional[str] = None,
) -> BotexEarsApp:
    return BotexEarsApp(
        trigger=_StubTrigger(),
        recorder=recorder or _LevelRecorder(),
        stt=_StubSTT(),
        router=_StubRouter(),
        osd=osd,
        tts=_StubTTS() if tts is _UNSET else tts,
        tray=_StubTray(),
        swarm_home=swarm_home,
        osd_backend=osd_backend,
    )


def test_app_wires_recorder_level_to_webview_osd(tmp_path: Path) -> None:
    recorder = _LevelRecorder()
    app = _build_app(tmp_path, recorder=recorder, osd=WebViewOSD(auto_hide_ms=0))
    assert recorder.level_cb == app.osd.post_level
    recorder.level_cb(0.42)
    assert app.osd.last_level == 0.42


def test_app_skips_level_wiring_unless_both_sides_support_it(tmp_path: Path) -> None:
    tk_recorder = _LevelRecorder()
    tk_app = _build_app(tmp_path, recorder=tk_recorder, osd_backend="tk")
    assert isinstance(tk_app.osd, TransientOSD)
    assert tk_recorder.level_cb is None

    legacy_app = _build_app(tmp_path, recorder=_LegacyRecorder(), osd=WebViewOSD(auto_hide_ms=0))
    assert isinstance(legacy_app.osd, WebViewOSD)
    assert legacy_app.osd.last_level == 0.0


def test_app_rejected_stt_shows_hint_and_logs_diagnostic_metrics(tmp_path: Path, caplog) -> None:
    class _CardOSD:
        def __init__(self) -> None:
            self.cards: list[OSDContractCard] = []

        def post_card(self, card: OSDContractCard) -> None:
            self.cards.append(card)

    osd = _CardOSD()
    app = _build_app(tmp_path, osd=osd)
    result = STTResult(
        text="",
        language="pl",
        duration_s=1.2,
        confidence=0.0,
        avg_logprob=-1.4,
        no_speech_prob=0.2,
        compression_ratio=1.1,
        rejected_reason="low_logprob",
        language_probability=0.64,
    )

    with caplog.at_level(logging.INFO, logger="botex.voice.app"):
        outcome = app.process_stt_result(result)

    assert outcome.status == "rejected"
    assert osd.cards[-1].state == VoiceEventName.ERROR
    assert "low_logprob" in osd.cards[-1].body
    assert "too unclear" in osd.cards[-1].body
    assert any(
        "STT rejected reason=low_logprob" in record.message and "lang_prob=0.64" in record.message
        for record in caplog.records
    )


def test_app_builds_transient_osd_for_tk_backend_from_arg_or_env(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("BOTEX_EARS_OSD", "tk")
    env_app = _build_app(tmp_path)
    assert isinstance(env_app.osd, TransientOSD)

    monkeypatch.setenv("BOTEX_EARS_OSD", "webview")
    explicit_app = _build_app(tmp_path, tts=_StubTTS("sapi5"), osd_backend="tk")
    assert isinstance(explicit_app.osd, TransientOSD)
    assert explicit_app.osd.backend_label == "sapi5"


def test_app_resolves_create_osd_backend_and_tts_badge(tmp_path: Path, monkeypatch: Any) -> None:
    calls: list[dict] = []

    def _capture(**kwargs: Any) -> object:
        calls.append(kwargs)
        return object()

    monkeypatch.setattr("botex.voice.app.create_osd", _capture)

    app = _build_app(tmp_path, tts=_StubTTS("piper"), osd_backend="webview")
    assert calls[-1]["backend"] == "webview"
    assert calls[-1]["tts_badge"] == "piper"
    assert calls[-1]["on_confirm"] == app.confirm_active
    assert calls[-1]["on_backlog"] == app.backlog_active
    assert calls[-1]["on_cancel"] == app.cancel_active

    monkeypatch.setenv("BOTEX_EARS_OSD", "tkinter")
    _build_app(tmp_path)
    assert calls[-1]["backend"] == "tk"
    assert calls[-1]["tts_badge"] == ""

    monkeypatch.setattr("botex.voice.app._build_default_tts", lambda **kwargs: None)
    _build_app(tmp_path, tts=None)
    assert calls[-1]["tts_badge"] == ""


def test_configure_voice_logging_creates_local_rotating_log(tmp_path: Path) -> None:
    logger = logging.getLogger("botex.voice")
    previous_handlers = list(logger.handlers)
    previous_level = logger.level
    log_path = configure_voice_logging(tmp_path)
    assert log_path is not None
    new_handlers = [handler for handler in logger.handlers if handler not in previous_handlers]
    try:
        assert configure_voice_logging(tmp_path) == log_path
        assert len(
            [handler for handler in logger.handlers if handler not in previous_handlers]
        ) == len(new_handlers)
        logging.getLogger("botex.voice.app").info("voice logging smoke")
        for handler in new_handlers:
            handler.flush()
        assert "voice logging smoke" in log_path.read_text(encoding="utf-8")
    finally:
        for handler in new_handlers:
            logger.removeHandler(handler)
            handler.close()
        logger.setLevel(previous_level)


def test_voice_osd_backend_reads_env_through_allowlist(monkeypatch: Any) -> None:
    monkeypatch.delenv("BOTEX_EARS_OSD", raising=False)
    assert _voice_osd_backend() == "auto"
    for raw, expected in (("tk", "tk"), (" WebView2 ", "webview"), ("tkinter", "tk")):
        monkeypatch.setenv("BOTEX_EARS_OSD", raw)
        assert _voice_osd_backend() == expected
    monkeypatch.setenv("BOTEX_EARS_OSD", "bogus")
    assert _voice_osd_backend() == "auto"


def test_cli_ears_passes_osd_flag_to_app(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}
    tts_settings = {
        "configured_backend": "auto",
        "tts_voice": "pl_PL-gosia-medium",
        "piper_model_path": None,
    }

    class _CapturingApp:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

        def run(self) -> None:
            captured["ran"] = True

    def _skip_voice_env(*, require_win32: bool = True) -> None:
        del require_win32

    monkeypatch.setattr("botex.voice.app.require_voice_environment", _skip_voice_env)
    monkeypatch.setattr("botex.voice.app._voice_tts_settings", lambda: dict(tts_settings))
    monkeypatch.setattr("botex.voice.app._build_default_tts", lambda **kwargs: object())

    def _fake_stt(config=None):
        captured["stt_config"] = config
        return object()

    monkeypatch.setattr("botex.voice.app.WhisperSTT", _fake_stt)
    monkeypatch.setattr("botex.voice.app.BotexEarsApp", _CapturingApp)

    assert cli_ears(["--osd", "tk", "--stt-languages", "pl,en"]) == 0
    assert captured["osd_backend"] == "tk"
    assert tuple(captured["stt_config"].allowed_languages) == ("pl", "en")
    assert captured["ran"] is True

    assert cli_ears([]) == 0
    assert captured["osd_backend"] is None
    assert tuple(captured["stt_config"].allowed_languages) == ("pl", "en")
    assert captured["ran"] is True


def test_run_doctor_reports_osd_webview_as_informational(tmp_path: Path, monkeypatch: Any) -> None:
    probe = {
        "available": False,
        "pywebview_installed": False,
        "webview2_runtime": False,
        "detail": "stub: unavailable",
    }
    monkeypatch.setattr("botex.voice.app.probe_webview2_environment", lambda: dict(probe))

    report = run_doctor(swarm_home=tmp_path, require_win32=False, router=_StubRouter())
    osd = report["probes"]["osd_webview"]
    assert osd["ok"] is True
    assert osd["active_backend"] == "tk"
    assert osd["available"] is False
    assert osd["pywebview_installed"] is False
    assert osd["webview2_runtime"] is False
    assert osd["detail"] == "stub: unavailable"
    verdict_probes = ("platform", "voice_extras", "edge_daemon_loopback", "sapi5_powershell")
    assert report["ok"] is all(report["probes"][name]["ok"] for name in verdict_probes)

    probe.update(
        available=True, pywebview_installed=True, webview2_runtime=True, detail="stub: ready"
    )
    report = run_doctor(swarm_home=tmp_path, require_win32=False, router=_StubRouter())
    assert report["probes"]["osd_webview"]["ok"] is True
    assert report["probes"]["osd_webview"]["active_backend"] == "webview"


def test_tray_audio_submenus_build_and_dispatch() -> None:
    from botex.voice.audio_devices import AudioDeviceInfo
    from botex.voice.tray_win32 import (
        MENU_ID_AUDIO_INPUT_DEFAULT,
        MENU_ID_AUDIO_INPUT_DEVICE_BASE,
        MENU_ID_AUDIO_INPUT_SUBMENU,
        MENU_ID_AUDIO_OUTPUT_SAPI_NOTE,
        MENU_ID_AUDIO_OUTPUT_SUBMENU,
        Win32TrayController,
    )

    in_dev = AudioDeviceInfo(
        index=1,
        name="SteelSeries Sonar - Mic",
        hostapi="Windows WASAPI",
        max_input_channels=2,
        max_output_channels=0,
        is_default_input=True,
    )
    out_dev = AudioDeviceInfo(
        index=2,
        name="Headphones (Realtek)",
        hostapi="Windows WASAPI",
        max_input_channels=0,
        max_output_channels=2,
        is_default_output=True,
    )
    picked_in: list[str] = []
    picked_out: list[str] = []
    tray = Win32TrayController(
        audio_input_provider=lambda: [in_dev],
        audio_output_provider=lambda: [out_dev],
        on_audio_input_change=picked_in.append,
        on_audio_output_change=picked_out.append,
    )

    items = tray.build_menu()
    in_menu = next(i for i in items if i.item_id == MENU_ID_AUDIO_INPUT_SUBMENU)
    out_menu = next(i for i in items if i.item_id == MENU_ID_AUDIO_OUTPUT_SUBMENU)
    assert in_menu.label == "Audio Input: System default"
    assert in_menu.children[0].label == "System default"
    assert in_menu.children[0].checked is True
    assert "(default)" in in_menu.children[1].label
    assert any(
        c.item_id == MENU_ID_AUDIO_OUTPUT_SAPI_NOTE and not c.enabled for c in out_menu.children
    )

    assert tray.handle_menu_command(MENU_ID_AUDIO_OUTPUT_SAPI_NOTE) is False
    assert tray.handle_menu_command(MENU_ID_AUDIO_INPUT_DEVICE_BASE) is True
    assert picked_in == [in_dev.selection_key]
    assert tray.audio_input_device == in_dev.selection_key

    assert tray.handle_menu_command(MENU_ID_AUDIO_INPUT_DEFAULT) is True
    assert picked_in[-1] == ""
    assert picked_out == []


def test_app_wires_audio_device_selection_and_persists(tmp_path: Path, monkeypatch: Any) -> None:
    persisted: list[tuple[str, str]] = []

    class _AudioRecorder:
        def __init__(self) -> None:
            self.devices: list[Optional[int | str]] = []

        def set_device(self, device: Optional[int | str]) -> None:
            self.devices.append(device)

    class _AudioTTS(_StubTTS):
        def __init__(self) -> None:
            super().__init__()
            self.devices: list[Optional[int | str]] = []

        def set_output_device(self, device: Optional[int | str]) -> None:
            self.devices.append(device)

    monkeypatch.setattr(
        "botex.voice.app.resolve_audio_device",
        lambda sel, direction: 3 if direction == "input" and sel else (7 if sel else None),
    )
    monkeypatch.setattr(
        "botex.voice.app.set_local_config",
        lambda key, val: persisted.append((key, val)),
    )

    recorder = _AudioRecorder()
    tts = _AudioTTS()
    app = BotexEarsApp(
        trigger=_StubTrigger(),
        recorder=recorder,  # type: ignore[arg-type]
        stt=_StubSTT(),  # type: ignore[arg-type]
        router=_StubRouter(),  # type: ignore[arg-type]
        osd=WebViewOSD(auto_hide_ms=0),
        tts=tts,
        tray=_StubTray(),  # type: ignore[arg-type]
        swarm_home=tmp_path,
        audio_input_device="Windows WASAPI|Mic",
        audio_output_device="Windows WASAPI|Headphones",
    )
    assert recorder.devices == [3]
    assert tts.devices == [7]

    app.set_audio_input_device("")
    app.set_audio_output_device("")
    assert recorder.devices[-1] is None
    assert tts.devices[-1] is None
    assert persisted == [
        ("voice.audio_input_device", ""),
        ("voice.audio_output_device", ""),
    ]


def test_run_doctor_reports_audio_devices_as_informational(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr("botex.voice.app.query_audio_devices", lambda _dir: [])
    monkeypatch.setattr("botex.voice.app.resolve_audio_device", lambda _sel, _dir: None)
    monkeypatch.setattr(
        "botex.voice.app._voice_audio_settings",
        lambda: {
            "audio_input_device": "Windows WASAPI|Unplugged Mic",
            "audio_output_device": "",
            "stt_languages": ["pl", "en"],
        },
    )

    report = run_doctor(swarm_home=tmp_path, require_win32=False, router=_StubRouter())
    audio = report["probes"]["audio_devices"]
    assert audio["ok"] is True
    assert audio["input_configured"] is True
    assert audio["output_configured"] is False
    assert audio["input_resolved_index"] is None
    assert audio["stt_languages"] == ["pl", "en"]
