"""Plan 073 Duplex Voice UX: hermetic unit tests.

No real audio hardware, no network, no `openwakeword`/`sounddevice`
dependency. All timing is deterministic via injected clocks/events.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from botex.edge.runner import EdgeHostDaemon
from botex.voice.app import BotexEarsApp, run_doctor
from botex.voice.intent_router import parse_voice_intent
from botex.voice.duplex import (
    DuplexPolicy,
    EchoGate,
    EnergyVAD,
    MultiTurnWindow,
    SentenceStreamBuffer,
    TTSQueuePlayer,
    is_barge_in_phrase,
)
from botex.voice.intent_router import VoiceIntentRouter
from botex.voice.tray_win32 import (
    MENU_ID_HEADPHONE_MODE,
    MENU_ID_MULTI_TURN,
    Win32TrayController,
)
from botex.voice.triggers import TriggerEvent, TriggerKind, WakeWordTrigger
from botex.voice.types import STTResult

_SECRET = "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeTTS:
    def __init__(self) -> None:
        self.spoken: List[str] = []
        self.cancelled = 0
        self.shut_down = False

    def speak(self, text: str) -> None:
        self.spoken.append(text)

    def cancel(self) -> None:
        self.cancelled += 1

    def shutdown(self) -> None:
        self.shut_down = True


class _BlockingTTS(_FakeTTS):
    """`speak` blocks until `release` is set — deterministic cancel tests."""

    def __init__(self) -> None:
        super().__init__()
        self.speak_started = threading.Event()
        self.release = threading.Event()

    def speak(self, text: str) -> None:
        self.speak_started.set()
        self.release.wait(timeout=3.0)
        super().speak(text)


class _FakeRecorder:
    def __init__(self) -> None:
        self.is_recording = False
        self.starts = 0

    def start(self) -> None:
        self.is_recording = True
        self.starts += 1

    def stop(self) -> List[float]:
        self.is_recording = False
        return [0.01]


class _FakeSTT:
    def transcribe(self, samples: Any) -> STTResult:
        del samples
        return STTResult(text="status", language="pl", duration_s=0.1, confidence=0.9)


class _FakeOSD:
    def __init__(self) -> None:
        self.cards: List[Any] = []

    def post_card(self, card: Any) -> None:
        self.cards.append(card)

    def post_hide(self) -> None:
        self.cards = []

    def post_level(self, level: float) -> None:
        del level


class _FakeEarcons:
    def __init__(self) -> None:
        self.played: List[str] = []

    def play(self, name: str) -> None:
        self.played.append(name)


class _FakeTray:
    def __init__(self) -> None:
        self.headphone: Optional[bool] = None
        self.multi_turn: Optional[bool] = None

    def set_daemon_connected(self, connected: bool) -> None:
        del connected

    def set_headphone_mode(self, enabled: bool) -> None:
        self.headphone = bool(enabled)

    def set_multi_turn_enabled(self, enabled: bool) -> None:
        self.multi_turn = bool(enabled)


class _FakeTransport:
    def __init__(self, chat_reply: str = "Wszystko działa.") -> None:
        self.chat_reply = chat_reply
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
            return 200, {"ok": True, "workspaces": [{"workspace_id": "ws-1"}]}
        if method == "GET" and path == "/status":
            return 200, {"ok": True, "status": "connected"}
        if method == "GET" and path == "/harnesses":
            return 200, {"harnesses": ["botex"]}
        if method == "POST" and path == "/assistant/chat":
            return 200, {"ok": True, "reply": self.chat_reply, "session_id": "sess-1"}
        return 404, {"error": "not_found"}


class _FakeDetector:
    def __init__(self, score: float = 0.9) -> None:
        self._score = score
        self.calls = 0

    def score(self, pcm_frame: Any) -> float:
        self.calls += 1
        return self._score

    def reset(self) -> None:
        return None


class _ClosedEchoGate:
    def allow_mic_capture(self) -> bool:
        return False


def _seed_daemon(tmp_path: Path) -> Path:
    swarm_home = tmp_path / ".swarm"
    swarm_home.mkdir(parents=True, exist_ok=True)
    (swarm_home / "edge_daemon.json").write_text(
        json.dumps({"port": 56942, "loopback_token": "lb-tok-duplex"}),
        encoding="utf-8",
    )
    return swarm_home


def _build_app(tmp_path: Path, tts: Any) -> BotexEarsApp:
    swarm_home = _seed_daemon(tmp_path)
    return BotexEarsApp(
        recorder=_FakeRecorder(),
        stt=_FakeSTT(),
        router=VoiceIntentRouter(swarm_home=swarm_home, transport=_FakeTransport()),
        osd=_FakeOSD(),
        tts=tts,
        tray=_FakeTray(),
        earcons=_FakeEarcons(),
        swarm_home=swarm_home,
        duplex_policy=DuplexPolicy(min_sentence_chars=4, max_sentence_chars=40),
    )


# ---------------------------------------------------------------------------
# DuplexPolicy
# ---------------------------------------------------------------------------


def test_duplex_policy_defaults_are_opt_in() -> None:
    policy = DuplexPolicy()
    assert policy.streaming_tts is True
    assert policy.multi_turn_enabled is False
    assert policy.headphone_mode is False
    assert policy.aec_verified is False
    assert policy.wake_word_enabled is False
    assert policy.wake_word_phrase == "BoteX"


def test_duplex_policy_clamps_out_of_range_values() -> None:
    policy = DuplexPolicy(
        multi_turn_window_s=99.0,
        max_auto_turns=0,
        min_sentence_chars=1,
        max_sentence_chars=5,
    )
    assert policy.multi_turn_window_s == 12.0
    assert policy.max_auto_turns == 1
    assert policy.min_sentence_chars == 4
    assert policy.max_sentence_chars >= policy.min_sentence_chars + 20


def test_duplex_policy_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {
        "BOTEX_VOICE_MULTI_TURN": "true",
        "BOTEX_VOICE_MULTI_TURN_WINDOW_S": "9.5",
        "BOTEX_VOICE_MAX_AUTO_TURNS": "5",
        "BOTEX_VOICE_HEADPHONE_MODE": "1",
        "BOTEX_VOICE_AEC_VERIFIED": "yes",
        "BOTEX_VOICE_WAKE_WORD": "on",
        "BOTEX_VOICE_WAKE_PHRASE": "Boteks",
    }
    policy = DuplexPolicy.from_env(env)
    assert policy.multi_turn_enabled is True
    assert policy.multi_turn_window_s == 9.5
    assert policy.max_auto_turns == 5
    assert policy.headphone_mode is True
    assert policy.aec_verified is True
    assert policy.wake_word_enabled is True
    assert policy.wake_word_phrase == "Boteks"


def test_duplex_policy_from_env_clamps_and_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = DuplexPolicy.from_env(
        {
            "BOTEX_VOICE_MULTI_TURN_WINDOW_S": "not-a-float",
            "BOTEX_VOICE_MAX_AUTO_TURNS": "0",
            "BOTEX_VOICE_MULTI_TURN": "banana",
            "BOTEX_VOICE_HEADPHONE_MODE": "",
        }
    )
    assert policy.multi_turn_window_s == 6.0
    assert policy.max_auto_turns == 1
    assert policy.multi_turn_enabled is False
    assert policy.headphone_mode is False


# ---------------------------------------------------------------------------
# is_barge_in_phrase
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["stop", "przestań", "cicho", "BoteX stop!", "anuluj", "STOP!", "zatrzymaj się"],
)
def test_barge_in_matches(text: str) -> None:
    assert is_barge_in_phrase(text) is True


@pytest.mark.parametrize(
    "text",
    ["zatrzymaj serwer", "proszę przestań", "dziś będzie dobrze", "", "   "],
)
def test_barge_in_rejects_non_matches(text: str) -> None:
    assert is_barge_in_phrase(text) is False


# ---------------------------------------------------------------------------
# SentenceStreamBuffer
# ---------------------------------------------------------------------------


def test_sentence_buffer_splits_on_punctuation_and_newline() -> None:
    buf = SentenceStreamBuffer(min_chars=4)
    out = buf.feed("Pierwsze zdanie tutaj. Drugie? Trzecie!\nCzwarte bez kropki")
    assert out == ["Pierwsze zdanie tutaj.", "Drugie?", "Trzecie!"]
    assert buf.flush() == ["Czwarte bez kropki"]
    assert buf.pending_text == ""


def test_sentence_buffer_ignores_abbreviations_and_numbers() -> None:
    buf = SentenceStreamBuffer(min_chars=4)
    assert buf.feed("To jest np. przykład i tzn. koniec. Dalej.") == [
        "To jest np. przykład i tzn. koniec.",
    ]
    assert buf.flush() == ["Dalej."]
    for text in ("Wersja v2.2 jest gotowa.", "Pi to 3.14 mniej więcej."):
        b = SentenceStreamBuffer(min_chars=4)
        assert b.feed(text) == []
        assert b.flush() == [text]
    b = SentenceStreamBuffer(min_chars=4)
    assert b.feed("Pan J. Kowalski mieszka tutaj. Koniec.") == [
        "Pan J. Kowalski mieszka tutaj.",
    ]
    assert b.flush() == ["Koniec."]


def test_sentence_buffer_waits_for_dot_at_buffer_tail() -> None:
    buf = SentenceStreamBuffer(min_chars=4)
    assert buf.feed("Kropka na końcu") == []
    assert buf.feed(".") == []
    assert buf.flush() == ["Kropka na końcu."]


def test_sentence_buffer_hard_splits_oversized_chunk() -> None:
    buf = SentenceStreamBuffer(min_chars=4, max_chars=40)
    long_text = "slowo " * 20
    out = buf.feed(long_text)
    assert out, "oversized buffer must emit hard-split chunks"
    assert all(len(chunk) <= 40 for chunk in out)
    remainder = buf.flush()
    assert remainder == ["slowo slowo"]
    assert " ".join(out + remainder).split() == long_text.split()


def test_sentence_buffer_flush_and_reset() -> None:
    buf = SentenceStreamBuffer(min_chars=4)
    assert buf.feed("bez kropki") == []
    assert buf.flush() == ["bez kropki"]
    buf.feed("drugi fragment")
    buf.reset()
    assert buf.pending_text == ""
    assert buf.flush() == []


# ---------------------------------------------------------------------------
# EchoGate
# ---------------------------------------------------------------------------


def test_echo_gate_blocks_capture_during_tts_speaker_mode() -> None:
    gate = EchoGate()
    assert gate.allow_mic_capture() is True
    assert gate.gate_reason() == "open"
    gate.set_speaking(True)
    assert gate.allow_mic_capture() is False
    assert gate.gate_reason() == "tts_playback_active"
    gate.set_speaking(False)
    assert gate.allow_mic_capture() is True


def test_echo_gate_bypass_paths() -> None:
    gate = EchoGate(headphone_mode=True)
    gate.set_speaking(True)
    assert gate.allow_mic_capture() is True
    assert gate.gate_reason() == "headphone_mode"
    other = EchoGate(aec_verified=True)
    other.set_speaking(True)
    assert other.allow_mic_capture() is True
    assert other.gate_reason() == "aec_verified"


# ---------------------------------------------------------------------------
# TTSQueuePlayer
# ---------------------------------------------------------------------------


def test_tts_queue_streaming_playback_reaches_idle() -> None:
    tts = _FakeTTS()
    gate = EchoGate()
    done: List[bool] = []
    player = TTSQueuePlayer(tts, echo_gate=gate, on_playback_done=done.append)
    gen = player.start_stream()
    assert player.enqueue("Pierwsze zdanie.", generation=gen) is True
    assert player.enqueue("Drugie zdanie.", generation=gen) is True
    player.finish_stream(gen)
    assert player.wait_idle(timeout_s=3.0) is True
    assert tts.spoken == ["Pierwsze zdanie.", "Drugie zdanie."]
    assert gate.is_speaking is False
    player.shutdown()
    assert tts.shut_down is True


def test_tts_queue_cancel_drains_and_releases_gate() -> None:
    tts = _BlockingTTS()
    gate = EchoGate()
    done: List[bool] = []
    player = TTSQueuePlayer(tts, echo_gate=gate, on_playback_done=done.append)
    gen = player.start_stream()
    player.enqueue("Pierwsze.", generation=gen)
    player.enqueue("Drugie.", generation=gen)
    assert tts.speak_started.wait(timeout=3.0) is True
    # start_stream() already cancelled once; the explicit cancel adds another.
    player.cancel()
    assert tts.cancelled == 2
    assert player.pending_count == 0
    assert gate.is_speaking is False
    assert done == [True]
    tts.release.set()
    player.shutdown()


def test_tts_queue_stale_generation_enqueue_ignored() -> None:
    tts = _FakeTTS()
    player = TTSQueuePlayer(tts)
    old_gen = player.start_stream()
    player.cancel()
    assert player.enqueue("stare zdanie", generation=old_gen) is False
    player.shutdown()
    assert tts.spoken == []


def test_tts_queue_shutdown_rejects_further_enqueue() -> None:
    tts = _FakeTTS()
    player = TTSQueuePlayer(tts)
    player.shutdown()
    assert player.enqueue("po zamknięciu") is False
    assert tts.shut_down is True


# ---------------------------------------------------------------------------
# MultiTurnWindow
# ---------------------------------------------------------------------------


def test_multi_turn_window_disabled_by_default() -> None:
    clock = {"t": 100.0}
    window = MultiTurnWindow(clock=lambda: clock["t"])
    assert window.open() is False
    assert window.is_open() is False
    assert window.remaining_s() == 0.0
    assert window.consume_turn() is False


def test_multi_turn_window_respects_max_auto_turns_and_clock() -> None:
    clock = {"t": 100.0}
    window = MultiTurnWindow(enabled=True, window_s=6.0, max_auto_turns=2, clock=lambda: clock["t"])
    assert window.open() is True
    assert window.is_open() is True
    assert window.remaining_s() == pytest.approx(6.0)
    clock["t"] += 5.0
    assert window.is_open() is True
    assert window.consume_turn() is True
    assert window.is_open() is False
    clock["t"] += 100.0
    assert window.open() is True
    assert window.consume_turn() is True
    assert window.open() is False
    assert window.auto_turns_used == 2
    window.reset_session()
    assert window.auto_turns_used == 0
    assert window.open() is True


def test_multi_turn_window_expires_after_window_s() -> None:
    clock = {"t": 0.0}
    window = MultiTurnWindow(enabled=True, window_s=6.0, clock=lambda: clock["t"])
    window.open()
    clock["t"] += 6.0
    assert window.is_open() is False
    assert window.remaining_s() == 0.0
    window.close(reset_turns=True)
    assert window.auto_turns_used == 0


# ---------------------------------------------------------------------------
# EnergyVAD
# ---------------------------------------------------------------------------


def test_energy_vad_compute_rms_pure_python() -> None:
    assert EnergyVAD.compute_rms([0.0, 0.0]) == 0.0
    assert EnergyVAD.compute_rms([0.1, -0.1]) == pytest.approx(0.1)
    assert EnergyVAD.compute_rms(None) == 0.0


def test_energy_vad_no_speech_timeout() -> None:
    vad = EnergyVAD(no_speech_timeout_s=2.0, silence_hangover_s=0.5)
    decision = vad.feed_chunk([0.0] * 64, duration_s=1.0)
    assert decision.state == "waiting"
    decision = vad.feed_chunk([0.0] * 64, duration_s=1.0)
    assert decision.state == "no_speech_timeout"


def test_energy_vad_endpoint_after_silence_hangover() -> None:
    loud = [0.1] * 64
    quiet = [0.0] * 64
    vad = EnergyVAD(min_speech_s=0.2, silence_hangover_s=0.5)
    assert vad.feed_chunk(loud, duration_s=0.1).state == "speaking"
    assert vad.feed_chunk(loud, duration_s=0.1).state == "speaking"
    assert vad.feed_chunk(quiet, duration_s=0.3).state == "speaking"
    decision = vad.feed_chunk(quiet, duration_s=0.3)
    assert decision.state == "endpoint"
    vad.reset()
    assert vad.feed_chunk(quiet, duration_s=0.3).state == "waiting"


def test_energy_vad_max_duration() -> None:
    loud = [0.2] * 64
    vad = EnergyVAD(max_utterance_s=3.0)
    decision = vad.feed_chunk(loud, duration_s=1.5)
    assert decision.state == "speaking"
    decision = vad.feed_chunk(loud, duration_s=1.5)
    assert decision.state == "max_duration"


# ---------------------------------------------------------------------------
# WakeWordTrigger
# ---------------------------------------------------------------------------


def test_wake_word_trigger_opt_in_disabled() -> None:
    trigger = WakeWordTrigger(detector=_FakeDetector())
    assert trigger.enabled is False
    assert trigger.start() is False
    assert trigger.process_audio_frame([0.0]) is False


def test_wake_word_trigger_emits_above_threshold_with_cooldown() -> None:
    clock = {"t": 1000.0}
    events: List[TriggerEvent] = []
    trigger = WakeWordTrigger(
        enabled=True,
        threshold=0.5,
        cooldown_s=0.2,
        detector=_FakeDetector(score=0.8),
        clock=lambda: clock["t"],
    )
    trigger.register_handlers(on_trigger=events.append)
    assert trigger.start() is True
    assert trigger.is_running is True
    assert trigger.process_audio_frame([0.0]) is True
    assert len(events) == 1
    assert events[0].kind == TriggerKind.WAKE_WORD
    clock["t"] += 0.1
    assert trigger.process_audio_frame([0.0]) is False
    clock["t"] += 0.3
    assert trigger.process_audio_frame([0.0]) is True
    assert len(events) == 2


def test_wake_word_trigger_respects_echo_gate() -> None:
    detector = _FakeDetector(score=0.9)
    trigger = WakeWordTrigger(
        enabled=True,
        detector=detector,
        echo_gate=_ClosedEchoGate(),
        clock=lambda: 10.0,
    )
    trigger.register_handlers(on_trigger=lambda _e: None)
    trigger.start()
    assert trigger.process_audio_frame([0.0]) is False
    assert trigger.suppressed_by_echo_gate == 1
    assert detector.calls == 0


# ---------------------------------------------------------------------------
# parse_voice_intent / VoiceIntentRouter SSE parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["przestań", "cicho", "stop"])
def test_parse_voice_intent_barge_in_maps_to_cancel(text: str) -> None:
    intent = parse_voice_intent(text)
    assert intent.kind.name == "LOCAL_ACTION"
    # Control vocabulary maps via LOCAL_VOICE_COMMANDS; the barge-in fallback
    # (phrases only in the duplex stop set) yields the plain "cancel" action.
    assert intent.local_action == "cancel_tts"


def test_parse_voice_intent_duplex_fallback_yields_plain_cancel() -> None:
    intent = parse_voice_intent("wystarczy")
    assert intent.kind.name == "LOCAL_ACTION"
    assert intent.local_action == "cancel"


def test_parse_assistant_sse_lines_delta_done_and_masking() -> None:
    deltas: List[str] = []
    lines = [
        ": keep-alive comment",
        "event: delta",
        f'data: {{"delta": "Cześć! {_SECRET}"}}',
        "",
        "event: done",
        'data: {"ok": true, "reply": ""}',
        "",
    ]
    status, body = VoiceIntentRouter._parse_assistant_sse_lines(lines, on_delta=deltas.append)
    assert status == 200
    assert body["ok"] is True
    assert _SECRET not in body["reply"]
    assert deltas and _SECRET not in "".join(deltas)


def test_parse_assistant_sse_lines_error_statuses() -> None:
    offline = [
        "event: error",
        'data: {"ok": false, "offline": true, "error": "offline"}',
        "",
    ]
    assert VoiceIntentRouter._parse_assistant_sse_lines(offline)[0] == 503
    timeout = [
        "event: error",
        'data: {"ok": false, "error": "assistant_timeout"}',
        "",
    ]
    assert VoiceIntentRouter._parse_assistant_sse_lines(timeout)[0] == 504
    generic = ["event: error", 'data: {"ok": false, "error": "boom"}', ""]
    status, body = VoiceIntentRouter._parse_assistant_sse_lines(generic)
    assert status == 502
    assert body["ok"] is False


def test_parse_assistant_sse_lines_fallback_deltas_only() -> None:
    lines = ["event: delta", 'data: {"delta": "Hej"}', "", "event: delta", 'data: {"delta": "!"}']
    status, body = VoiceIntentRouter._parse_assistant_sse_lines(lines)
    assert status == 200
    assert body == {"ok": True, "reply": "Hej!"}
    assert VoiceIntentRouter._parse_assistant_sse_lines(["event: ping", "data: {}"])[0] == 502


def test_send_assistant_chat_stream_with_injected_transport(tmp_path: Path) -> None:
    swarm_home = _seed_daemon(tmp_path)
    transport = _FakeTransport(chat_reply="Gotowe zdanie pierwsze. Drugie też.")
    router = VoiceIntentRouter(swarm_home=swarm_home, transport=transport)
    deltas: List[str] = []
    reply, outcome = router.send_assistant_chat_stream("jak leci?", on_delta=deltas.append)
    assert outcome.status == "answered"
    assert reply == "Gotowe zdanie pierwsze. Drugie też."
    assert deltas == [reply]
    assert any(call[1] == "/assistant/chat" for call in transport.calls)


# ---------------------------------------------------------------------------
# Tray duplex menu items
# ---------------------------------------------------------------------------


def test_tray_menu_contains_duplex_entries() -> None:
    tray = Win32TrayController()
    ids = {item.item_id for item in tray.build_menu()}
    assert MENU_ID_HEADPHONE_MODE in ids
    assert MENU_ID_MULTI_TURN in ids


def test_tray_headphone_and_multi_turn_toggles() -> None:
    toggles: List[str] = []
    tray = Win32TrayController(
        backend=object(),
        on_headphone_toggle=lambda enabled: toggles.append(f"hp:{enabled}"),
        on_multi_turn_toggle=lambda enabled: toggles.append(f"mt:{enabled}"),
    )
    assert tray.headphone_mode is False
    assert tray.multi_turn_enabled is False
    assert tray.handle_menu_command(MENU_ID_HEADPHONE_MODE) is True
    assert tray.handle_menu_command(MENU_ID_MULTI_TURN) is True
    assert tray.headphone_mode is True
    assert tray.multi_turn_enabled is True
    assert sorted(toggles) == ["hp:True", "mt:True"]
    menu = {item.item_id: item for item in tray.build_menu()}
    assert menu[MENU_ID_HEADPHONE_MODE].checked is True
    assert menu[MENU_ID_MULTI_TURN].checked is True
    assert tray.handle_menu_command(99999) is False


# ---------------------------------------------------------------------------
# BotexEarsApp duplex behaviors
# ---------------------------------------------------------------------------


def test_app_barge_in_cancels_tts_and_clears_state(tmp_path: Path) -> None:
    tts = _BlockingTTS()
    app = _build_app(tmp_path, tts)
    app._pending_draft = {"mode": "edit", "target": "botex", "repo": "x"}
    app.echo_gate.set_speaking(True)
    assert app.tts_queue is not None
    gen = app.tts_queue.start_stream()
    app.tts_queue.enqueue("Mówię długo.", generation=gen)
    assert tts.speak_started.wait(timeout=3.0) is True
    assert app.barge_in() is True
    assert app.echo_gate.is_speaking is False
    assert app.echo_gate.allow_mic_capture() is True
    assert app._pending_draft is None
    assert app.multi_turn.is_open() is False
    assert tts.cancelled >= 1
    tts.release.set()
    app.tts_queue.shutdown()


def test_app_ptt_press_barges_in_and_resets_multi_turn(tmp_path: Path) -> None:
    app = _build_app(tmp_path, _FakeTTS())
    app.multi_turn.set_enabled(True)
    app.multi_turn.open()
    app.multi_turn.consume_turn()
    assert app.multi_turn.auto_turns_used == 1
    outcome = app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_PRESS, timestamp_s=1.0))
    assert outcome is None
    recorder = app.recorder
    assert isinstance(recorder, _FakeRecorder)
    assert recorder.is_recording is True
    assert app.multi_turn.auto_turns_used == 0
    assert app.echo_gate.is_speaking is False


def test_app_wake_word_gated_by_echo_gate(tmp_path: Path) -> None:
    app = _build_app(tmp_path, _FakeTTS())
    app.echo_gate.set_speaking(True)
    outcome = app.handle_trigger_event(TriggerEvent(kind=TriggerKind.WAKE_WORD, timestamp_s=1.0))
    assert outcome is None
    recorder = app.recorder
    assert isinstance(recorder, _FakeRecorder)
    assert recorder.starts == 0
    app.set_headphone_mode(True)
    assert app.echo_gate.allow_mic_capture() is True
    app.handle_trigger_event(TriggerEvent(kind=TriggerKind.WAKE_WORD, timestamp_s=2.0))
    assert recorder.starts == 1
    assert recorder.is_recording is True


def test_app_stream_conversation_turn_feeds_tts_queue(tmp_path: Path) -> None:
    app = _build_app(tmp_path, _FakeTTS())
    assert app.tts_queue is not None
    reply, outcome = app.stream_conversation_turn("opowiedz coś")
    assert outcome.status == "answered"
    assert reply == "Wszystko działa."
    assert app.tts_queue.wait_idle(timeout_s=3.0) is True
    assert app.tts_queue.is_speaking is False
    assert app.echo_gate.is_speaking is False


def test_run_doctor_includes_duplex_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "BOTEX_VOICE_HEADPHONE_MODE",
        "BOTEX_VOICE_AEC_VERIFIED",
        "BOTEX_VOICE_MULTI_TURN",
        "BOTEX_VOICE_WAKE_WORD",
    ):
        monkeypatch.delenv(key, raising=False)
    swarm_home = _seed_daemon(tmp_path)

    class _StubRouter:
        def probe_daemon(self) -> Any:
            class _Probe:
                status = "daemon_offline"
                detail = "edge_daemon.json_missing"

            return _Probe()

    report = run_doctor(swarm_home=swarm_home, require_win32=False, router=_StubRouter())
    duplex = report["probes"]["duplex"]
    assert duplex["ok"] is True
    assert duplex["echo_gate_active"] is True
    assert duplex["headphone_mode"] is False
    assert duplex["aec_verified"] is False


# ---------------------------------------------------------------------------
# EdgeRunner voice conversation lane
# ---------------------------------------------------------------------------


def _bare_runner() -> EdgeHostDaemon:
    runner = EdgeHostDaemon.__new__(EdgeHostDaemon)
    runner._pending_assistant_chats = {}
    runner._pending_watch_policy_reqs = {}
    runner._watch_subscribers = set()
    runner._watch_policy_cache = None
    return runner


def _chat_entry(queue: Optional[Any] = None, future: Any = None) -> Dict[str, Any]:
    return {
        "agent": object(),
        "deltas": [],
        "stream_queue": queue,
        "future": future,
    }


def test_edge_push_stream_event_drops_oldest_on_backpressure() -> None:
    entry = {"stream_queue": asyncio.Queue(maxsize=2)}
    EdgeHostDaemon._push_stream_event(entry, {"n": 1})
    EdgeHostDaemon._push_stream_event(entry, {"n": 2})
    EdgeHostDaemon._push_stream_event(entry, {"n": 3})
    assert entry["stream_queue"].qsize() == 2
    assert entry["stream_queue"].get_nowait() == {"n": 2}
    assert entry["stream_queue"].get_nowait() == {"n": 3}
    EdgeHostDaemon._push_stream_event({"stream_queue": None}, {"n": 4})


def test_edge_settle_assistant_chat_pushes_settled_and_sentinel() -> None:
    runner = _bare_runner()
    loop = asyncio.new_event_loop()
    try:
        fut = loop.create_future()
        queue = asyncio.Queue(maxsize=8)
        runner._pending_assistant_chats["req-1"] = _chat_entry(queue=queue, future=fut)
        payload = {"ok": True, "reply": "koniec"}
        runner._settle_assistant_chat("req-1", payload)
        assert fut.done() is True
        assert fut.result() == payload
        first = queue.get_nowait()
        assert first["_settled"] is True
        assert first["payload"] == payload
        assert queue.get_nowait() is None
    finally:
        loop.close()


def test_edge_on_assistant_frame_masks_delta_and_settles() -> None:
    runner = _bare_runner()
    queue = asyncio.Queue(maxsize=8)
    runner._pending_assistant_chats["req-2"] = _chat_entry(queue=queue)
    runner._on_assistant_frame(
        None,
        {"type": "assistant_chat_delta", "request_id": "req-2", "delta": f"klucz {_SECRET}"},
    )
    event = queue.get_nowait()
    assert event["event"] == "delta"
    assert _SECRET not in event["delta"]
    assert runner._pending_assistant_chats["req-2"]["deltas"] == [event["delta"]]
    runner._on_assistant_frame(
        None,
        {
            "type": "assistant_chat_error",
            "request_id": "req-2",
            "error": "zła wartość!!!",
            "detail": f"szczegóły {_SECRET}",
        },
    )
    settled = queue.get_nowait()
    assert settled["_settled"] is True
    assert settled["payload"]["ok"] is False
    assert _SECRET not in settled["payload"]["detail"]
    assert queue.get_nowait() is None


def test_edge_on_assistant_frame_done_and_offline_fallback() -> None:
    runner = _bare_runner()
    queue = asyncio.Queue(maxsize=8)
    runner._pending_assistant_chats["req-3"] = _chat_entry(queue=queue)
    runner._on_assistant_frame(
        None,
        {"type": "assistant_chat_done", "request_id": "req-3", "ok": True, "reply": "siema"},
    )
    settled = queue.get_nowait()
    assert settled["_settled"] is True
    assert settled["payload"]["reply"] == "siema"
    assert queue.get_nowait() is None

    queue2 = asyncio.Queue(maxsize=8)
    agent = object()
    runner._pending_assistant_chats["req-4"] = _chat_entry(queue=queue2)
    runner._pending_assistant_chats["req-4"]["agent"] = agent
    runner._on_assistant_frame(agent, None)
    settled = queue2.get_nowait()
    assert settled["_settled"] is True
    assert settled["payload"].get("ok") is False
    assert queue2.get_nowait() is None
    assert runner._pending_assistant_chats["req-4"]["future"] is None
