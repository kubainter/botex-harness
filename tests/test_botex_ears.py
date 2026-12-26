"""End-to-end mocked pipeline tests for `botex-ears` (Plan 039 Stage 3)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from botex.voice.app import BotexEarsApp, cli_ears, run_doctor
from botex.voice.intent_router import (
    DEFERRED_QUEUE_FILENAME,
    LocalDeferredQueue,
    ResourceCheck,
    VoiceIntentRouter,
)
from botex.voice.osd_tk import TransientOSD
from botex.voice.tray_win32 import Win32TrayController
from botex.voice.triggers import (
    HOTKEY_ID_CANCEL,
    HOTKEY_ID_CONFIRM,
    HOTKEY_ID_PTT,
    HotkeyRegistrationError,
    HotkeyTrigger,
)
from botex.voice.types import (
    ActivationMode,
    OSDContractCard,
    STTResult,
    TriggerEvent,
    TriggerKind,
    VoiceEventName,
)


class _FakeRecorder:
    def __init__(self, samples: list[float]) -> None:
        self._samples = samples
        self.is_recording = False

    def start(self) -> None:
        self.is_recording = True

    def stop(self) -> list[float]:
        self.is_recording = False
        return list(self._samples)


class _FakeSTT:
    def __init__(self, result: STTResult) -> None:
        self._result = result

    def transcribe(self, samples: Any) -> STTResult:
        del samples
        return self._result


class _FakeTTS:
    def __init__(self) -> None:
        self.spoken: list[str] = []
        self.cancelled = 0
        self.shut_down = False

    def speak(self, text: str) -> None:
        self.spoken.append(text)

    def cancel(self) -> None:
        self.cancelled += 1

    def shutdown(self) -> None:
        self.shut_down = True


class _FakeTransport:
    def __init__(self, post_status: int = 200, post_body: Optional[Dict[str, Any]] = None) -> None:
        self.post_status = post_status
        self.post_body = post_body or {"ok": True, "order_id": "voice-abc123", "status": "QUEUED"}
        self.calls: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []

    def __call__(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]],
        headers: Dict[str, str],
    ) -> Tuple[int, Dict[str, Any]]:
        del headers
        self.calls.append((method, path, body))
        if method == "GET" and path.startswith("/workspaces"):
            return 200, {"ok": True, "workspaces": [{"workspace_id": "ws-1", "local_admin": False}]}
        if method == "GET" and path == "/status":
            return 200, {"ok": True, "status": "connected"}
        if method == "GET" and path == "/harnesses":
            return 200, {"harnesses": ["botex", "zcode"]}
        if method == "POST" and path == "/orders":
            resp = dict(self.post_body)
            if body and "order_id" in body:
                resp["order_id"] = body["order_id"]
            return self.post_status, resp
        return 404, {"error": "not_found"}


def _seed_daemon(tmp_path: Path, token: str = "secret-loopback-tok-999") -> Path:
    swarm_home = tmp_path / ".swarm"
    swarm_home.mkdir(parents=True, exist_ok=True)
    (swarm_home / "edge_daemon.json").write_text(
        json.dumps({"port": 56902, "loopback_token": token}),
        encoding="utf-8",
    )
    return swarm_home


def test_e2e_ptt_edit_hold_queued_and_offline_buffered(tmp_path: Path) -> None:
    swarm_home = _seed_daemon(tmp_path)

    for http_status, body, expected_state in [
        (200, {"ok": True, "status": "QUEUED", "held": True}, VoiceEventName.QUEUED),
        (
            202,
            {"ok": True, "status": "buffered_offline", "held": True},
            VoiceEventName.BUFFERED_OFFLINE,
        ),
    ]:
        transport = _FakeTransport(post_status=http_status, post_body=body)
        router = VoiceIntentRouter(
            swarm_home=swarm_home,
            transport=transport,
            resource_probe=lambda: ResourceCheck(saturated=False, detail="ok"),
            deferred_queue=LocalDeferredQueue(swarm_home / "voice_deferred_queue.jsonl"),
        )
        tts = _FakeTTS()
        osd = TransientOSD()
        app = BotexEarsApp(
            recorder=_FakeRecorder([0.1, 0.2]),
            stt=_FakeSTT(
                STTResult(
                    text="edytuj plik readme i popraw opis",
                    language="pl",
                    duration_s=1.2,
                    confidence=0.92,
                )
            ),
            router=router,
            osd=osd,
            tts=tts,
            tray=Win32TrayController(),
            foreground_title_fn=lambda: "harness - VS Code",
            workspace_id="ws-1",
            workspace_is_git=True,
            swarm_home=swarm_home,
        )

        app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_PRESS, timestamp_s=1.0))
        outcome = app.handle_trigger_event(
            TriggerEvent(kind=TriggerKind.PTT_RELEASE, timestamp_s=1.8, hold_duration_s=0.8)
        )
        assert outcome is not None
        assert outcome.status == body["status"].lower()

        states: list[VoiceEventName] = []
        osd.drain_once(renderer=lambda c, _s=states: _s.append(c.state))
        assert states == [
            VoiceEventName.LISTENING,
            VoiceEventName.PROCESSING,
            expected_state,
        ]
        assert len(tts.spoken) == 1
        assert tts.cancelled == 1


def test_e2e_muted_mode_ignores_ptt(tmp_path: Path) -> None:
    swarm_home = _seed_daemon(tmp_path)
    tts = _FakeTTS()
    osd = TransientOSD()
    app = BotexEarsApp(
        recorder=_FakeRecorder([0.1]),
        stt=_FakeSTT(STTResult(text="status", language="pl", duration_s=0.5, confidence=0.9)),
        router=VoiceIntentRouter(swarm_home=swarm_home, transport=_FakeTransport()),
        osd=osd,
        tts=tts,
        tray=Win32TrayController(),
        swarm_home=swarm_home,
    )
    app.set_mode(ActivationMode.MUTED)
    assert (
        app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_PRESS, timestamp_s=1.0)) is None
    )
    assert (
        app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_RELEASE, timestamp_s=2.0))
        is None
    )
    assert tts.spoken == []


def test_run_doctor_never_leaks_loopback_token(tmp_path: Path, capsys) -> None:
    secret_tok = "ultra-secret-loopback-token-xyz"
    swarm_home = _seed_daemon(tmp_path, token=secret_tok)
    router = VoiceIntentRouter(
        swarm_home=swarm_home,
        transport=_FakeTransport(),
        resource_probe=lambda: ResourceCheck(saturated=False, detail="ok"),
    )
    report = run_doctor(swarm_home=swarm_home, require_win32=False, router=router)
    serialized = json.dumps(report)
    assert secret_tok not in serialized
    assert report["probes"]["edge_daemon_file"]["ok"] is True
    assert report["probes"]["edge_daemon_loopback"]["ok"] is True

    rc = cli_ears(["--doctor"])
    assert rc in (0, 1)
    out = capsys.readouterr().out
    assert secret_tok not in out
    assert "platform" in out


class _RecordingHotkeyAPI:
    def __init__(self) -> None:
        self.registered: list[int] = []
        self.unregistered: list[int] = []

    def register_hotkey(self, hotkey_id: int, modifiers: int, vk_code: int) -> Tuple[bool, int]:
        del modifiers, vk_code
        self.registered.append(hotkey_id)
        return True, 0

    def unregister_hotkey(self, hotkey_id: int) -> bool:
        self.unregistered.append(hotkey_id)
        return True

    def get_async_key_state(self, vk_code: int) -> int:
        del vk_code
        return 0

    def get_current_thread_id(self) -> int:
        return 42

    def post_quit(self, thread_id: int) -> bool:
        del thread_id
        return True

    def poll_hotkey_id(self) -> Optional[int]:
        return None


def test_hotkey_trigger_register_confirm_flag() -> None:
    api_off = _RecordingHotkeyAPI()
    trigger_off = HotkeyTrigger(win32_api=api_off, register_confirm=False)
    trigger_off.start()
    trigger_off.stop()
    assert api_off.registered == [HOTKEY_ID_PTT, HOTKEY_ID_CANCEL]
    assert sorted(api_off.unregistered) == [HOTKEY_ID_PTT, HOTKEY_ID_CANCEL]
    assert api_off.unregistered == [HOTKEY_ID_PTT, HOTKEY_ID_CANCEL]

    api_on = _RecordingHotkeyAPI()
    trigger_on = HotkeyTrigger(win32_api=api_on, register_confirm=True)
    trigger_on.start()
    trigger_on.stop()
    assert api_on.registered == [HOTKEY_ID_PTT, HOTKEY_ID_CONFIRM, HOTKEY_ID_CANCEL]


class _FakeOSD:
    def __init__(self) -> None:
        self.cards: List[OSDContractCard] = []
        self.mainloop_called = False
        self.hidden = 0
        self.shutdown_posted = False

    def post_card(self, card: OSDContractCard) -> None:
        self.cards.append(card)

    def post_hide(self) -> None:
        self.hidden += 1

    def post_shutdown(self) -> None:
        self.shutdown_posted = True

    def run_mainloop(self) -> None:
        self.mainloop_called = True


class _FailingHotkeyTrigger:
    def register_handlers(self, *, on_trigger: Any) -> None:
        del on_trigger

    def start(self) -> None:
        raise HotkeyRegistrationError(
            "Hotkey Ctrl+Alt+Space is already registered (Win32 error 1409).",
            error_code=1409,
        )

    def stop(self) -> None:
        return None


class _FakeTray:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def set_daemon_connected(self, connected: bool) -> None:
        del connected


def _build_app(tmp_path: Path, osd: Any, tts: _FakeTTS) -> BotexEarsApp:
    swarm_home = _seed_daemon(tmp_path)
    return BotexEarsApp(
        recorder=_FakeRecorder([0.1]),
        stt=_FakeSTT(STTResult(text="status swarm", language="pl", duration_s=0.5, confidence=0.9)),
        router=VoiceIntentRouter(swarm_home=swarm_home, transport=_FakeTransport()),
        osd=osd,
        tts=tts,
        tray=_FakeTray(),
        swarm_home=swarm_home,
    )


def test_run_catches_hotkey_conflict_and_posts_osd_error(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(
        "botex.voice.app.require_voice_environment", lambda *, require_win32=True: None
    )
    osd = _FakeOSD()
    app = _build_app(tmp_path, osd, _FakeTTS())
    app.trigger = _FailingHotkeyTrigger()
    app.run()
    assert app.tray.started is True
    assert osd.mainloop_called is True
    error_cards = [c for c in osd.cards if c.state == VoiceEventName.ERROR]
    assert len(error_cards) == 1
    assert error_cards[0].title == "BoteX Ears — Hotkey Conflict"
    assert "Ctrl+Alt+Space" in error_cards[0].body
    assert osd.shutdown_posted is True


def test_run_doctor_includes_tts_report(tmp_path: Path) -> None:
    swarm_home = _seed_daemon(tmp_path)
    report = run_doctor(swarm_home=swarm_home, require_win32=False, router=_RouterStub())
    tts_report = report["probes"]["tts"]
    assert tts_report["privacy"] == "local_only"
    assert tts_report["configured_backend"] == "auto"
    assert tts_report["active_backend"] in ("piper", "sapi5")
    assert "piper_installed" in tts_report
    assert "reason" in tts_report


class _RouterStub:
    def probe_daemon(self) -> Any:
        class _P:
            status = "ok"
            detail = "stub"

        return _P()


def test_confirm_and_backlog_active(tmp_path: Path) -> None:
    swarm_home = _seed_daemon(tmp_path)
    tts = _FakeTTS()
    osd = _FakeOSD()
    app = BotexEarsApp(
        recorder=_FakeRecorder([0.1]),
        stt=_FakeSTT(
            STTResult(text="edytuj plik readme", language="pl", duration_s=1.0, confidence=0.9)
        ),
        router=VoiceIntentRouter(
            swarm_home=swarm_home,
            transport=_FakeTransport(),
            resource_probe=lambda: ResourceCheck(saturated=False, detail="ok"),
        ),
        osd=osd,
        tts=tts,
        tray=_FakeTray(),
        swarm_home=swarm_home,
    )
    app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_PRESS, timestamp_s=1.0))
    app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_RELEASE, timestamp_s=1.5))
    assert app._pending_draft is not None

    app.confirm_active()
    assert app._pending_draft is None
    assert osd.cards[-1].state == VoiceEventName.DISPATCHED
    assert osd.cards[-1].title == "Confirmed — Dispatched"
    assert tts.spoken and "potwierdzone" in tts.spoken[-1]

    app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_PRESS, timestamp_s=2.0))
    app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_RELEASE, timestamp_s=2.5))
    assert app._pending_draft is not None
    app.backlog_active()
    assert app._pending_draft is None
    assert osd.cards[-1].state == VoiceEventName.QUEUED
    assert osd.cards[-1].title == "Saved to Backlog"
    queue = LocalDeferredQueue(swarm_home / DEFERRED_QUEUE_FILENAME).entries()
    backlog_entries = [e for e in queue if e.get("kind") == "voice_deferred"]
    assert len(backlog_entries) == 1
    assert backlog_entries[0]["target_harness"] == "botex"
    assert backlog_entries[0]["goal"]


def test_e2e_ptt_with_osd_callbacks_wired(tmp_path: Path) -> None:
    swarm_home = _seed_daemon(tmp_path)
    tts = _FakeTTS()
    app = BotexEarsApp(
        recorder=_FakeRecorder([0.1, 0.2]),
        stt=_FakeSTT(STTResult(text="status", language="pl", duration_s=0.5, confidence=0.9)),
        router=VoiceIntentRouter(
            swarm_home=swarm_home,
            transport=_FakeTransport(),
            resource_probe=lambda: ResourceCheck(saturated=False, detail="ok"),
        ),
        tts=tts,
        tray=_FakeTray(),
        swarm_home=swarm_home,
    )
    app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_PRESS, timestamp_s=1.0))
    outcome = app.handle_trigger_event(
        TriggerEvent(kind=TriggerKind.PTT_RELEASE, timestamp_s=1.6, hold_duration_s=0.6)
    )
    assert outcome is not None
    states: list[VoiceEventName] = []
    app.osd.drain_once(renderer=lambda c: states.append(c.state))
    assert states == [
        VoiceEventName.LISTENING,
        VoiceEventName.PROCESSING,
        VoiceEventName.DISPATCHED,
    ]
    assert len(tts.spoken) == 1


def test_on_rate_reply_emits_telemetry_once_per_turn_and_rejects_empty(
    tmp_path: Path, monkeypatch
) -> None:
    import threading

    swarm_home = _seed_daemon(tmp_path)
    app = BotexEarsApp(
        recorder=_FakeRecorder([0.1]),
        stt=_FakeSTT(STTResult(text="hej", language="pl", duration_s=0.5, confidence=0.9)),
        router=VoiceIntentRouter(
            swarm_home=swarm_home,
            transport=_FakeTransport(),
            resource_probe=lambda: ResourceCheck(saturated=False, detail="ok"),
        ),
        osd=_FakeOSD(),
        tts=_FakeTTS(),
        tray=_FakeTray(),
        swarm_home=swarm_home,
    )

    emitted: list[dict[str, Any]] = []

    class _SyncThread:
        def __init__(self, target=None, kwargs=None, daemon=True):
            self._target = target
            self._kwargs = kwargs or {}

        def start(self) -> None:
            if self._target is not None:
                self._target(**self._kwargs)

    monkeypatch.setattr(threading, "Thread", _SyncThread)
    monkeypatch.setattr(app, "_emit_voice_telemetry", lambda **kw: emitted.append(kw))

    # Empty _last_turn_id -> False
    app._last_turn_id = ""
    assert app._on_rate_reply("down") is False
    assert emitted == []

    # Valid turn_id -> emits once with enum/ID keys only
    app._last_turn_id = "a1b2c3d4e5f60718"
    assert app._on_rate_reply("down") is True
    assert len(emitted) == 1
    assert emitted[0] == {
        "intent_kind": "CONVERSATION",
        "feedback": "down",
        "turn_id": "a1b2c3d4e5f60718",
    }
    assert set(emitted[0].keys()) <= {"intent_kind", "feedback", "turn_id", "barge_in"}

    # Second rating for same turn_id -> False, no extra emission
    assert app._on_rate_reply("up") is False
    assert len(emitted) == 1


def test_handle_utterance_and_text_followup_propagate_turn_id_for_rating(
    tmp_path: Path, monkeypatch
) -> None:
    import threading

    swarm_home = _seed_daemon(tmp_path)
    chat_payloads: list[dict[str, Any]] = []

    def _chat_transport(
        method: str, path: str, body: dict[str, Any], headers: dict[str, str]
    ) -> tuple[int, dict[str, Any]]:
        if path == "/assistant/chat":
            chat_payloads.append(dict(body))
            return 200, {"ok": True, "reply": "Wszystko działa poprawnie.", "model": "cloud"}
        return 200, {"ok": True}

    app = BotexEarsApp(
        recorder=_FakeRecorder([0.1]),
        stt=_FakeSTT(
            STTResult(
                text="jak się masz dzisiaj",
                language="pl",
                duration_s=0.6,
                confidence=0.95,
            )
        ),
        router=VoiceIntentRouter(
            swarm_home=swarm_home,
            transport=_chat_transport,
            resource_probe=lambda: ResourceCheck(saturated=False, detail="ok"),
        ),
        osd=_FakeOSD(),
        tts=_FakeTTS(),
        tray=_FakeTray(),
        swarm_home=swarm_home,
    )

    emitted: list[dict[str, Any]] = []

    class _SyncThread:
        def __init__(self, target=None, kwargs=None, daemon=True):
            self._target = target
            self._kwargs = kwargs or {}

        def start(self) -> None:
            if self._target is not None:
                self._target(**self._kwargs)

    monkeypatch.setattr(threading, "Thread", _SyncThread)
    monkeypatch.setattr(app, "_emit_voice_telemetry", lambda **kw: emitted.append(kw))

    # 1) Voice utterance path via PTT_RELEASE
    app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_PRESS, timestamp_s=1.0))
    outcome = app.handle_trigger_event(
        TriggerEvent(kind=TriggerKind.PTT_RELEASE, timestamp_s=1.6, hold_duration_s=0.6)
    )
    assert outcome is not None and outcome.status == "answered"
    assert len(chat_payloads) == 1
    tid1 = chat_payloads[0].get("turn_id", "")
    assert len(tid1) == 16
    assert app._last_turn_id == tid1
    assert app._on_rate_reply("up") is True
    assert any(e.get("feedback") == "up" and e.get("turn_id") == tid1 for e in emitted)

    # 2) Typed HUD follow-up path gets a fresh turn_id
    outcome2 = app.submit_text_followup("a jak wczoraj?")
    assert outcome2 is not None and outcome2.status == "answered"
    assert len(chat_payloads) == 2
    tid2 = chat_payloads[1].get("turn_id", "")
    assert len(tid2) == 16
    assert tid2 != tid1
    assert app._last_turn_id == tid2
    assert app._on_rate_reply("down") is True
    assert any(e.get("feedback") == "down" and e.get("turn_id") == tid2 for e in emitted)
