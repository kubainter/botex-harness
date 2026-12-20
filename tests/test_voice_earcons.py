"""Hermetic tests for JARVIS earcons, audio preprocessing, and instant local voice actions."""

from __future__ import annotations

import math
from typing import List, Tuple

import pytest

from botex.voice.app import BotexEarsApp
from botex.voice.capture import compute_rms_level, preprocess_audio_for_stt
from botex.voice.earcons import (
    EARCON_NAMES,
    EarconPlayer,
    earcons_enabled_from_env,
    normalize_earcon_name,
    synthesize_earcon_pcm,
)
from botex.voice.intent_router import LOCAL_VOICE_COMMANDS, VoiceIntentRouter, parse_voice_intent
from botex.voice.types import (
    IntentKind,
    OSDContractCard,
    STTResult,
    TriggerEvent,
    TriggerKind,
)


def _stt(text: str) -> STTResult:
    return STTResult(
        text=text,
        language="pl",
        duration_s=0.8,
        confidence=0.95,
        avg_logprob=-0.1,
        no_speech_prob=0.01,
    )


def test_earcon_allowlist_and_synthesis():
    for name in EARCON_NAMES:
        assert normalize_earcon_name(name.upper()) == name
        pcm = synthesize_earcon_pcm(name, sample_rate_hz=16_000)
        assert len(pcm) > 500
        assert all(-1.0 <= s <= 1.0 for s in pcm)
    assert normalize_earcon_name("unknown_cue") is None
    assert synthesize_earcon_pcm("unknown_cue") == []


def test_earcon_player_dispatches_and_fails_silent():
    played: List[Tuple[int, int]] = []
    player = EarconPlayer(
        enabled=True,
        sample_rate_hz=16_000,
        play_fn=lambda pcm, sr: played.append((len(pcm), sr)),
    )
    assert player.play("listen_start") is True
    assert player.play("nonexistent") is False
    assert len(played) == 1

    disabled = EarconPlayer(enabled=False, play_fn=lambda pcm, sr: played.append((len(pcm), sr)))
    assert disabled.play("success") is False

    def _boom(_pcm, _sr):
        raise RuntimeError("audio device busy")

    faulty = EarconPlayer(enabled=True, play_fn=_boom)
    assert faulty.play("error") is False


def test_earcons_enabled_from_env(monkeypatch):
    monkeypatch.delenv("BOTEX_EARS_EARCONS", raising=False)
    assert earcons_enabled_from_env() is True
    monkeypatch.setenv("BOTEX_EARS_EARCONS", "0")
    assert earcons_enabled_from_env() is False
    monkeypatch.setenv("BOTEX_EARS_EARCONS", "false")
    assert earcons_enabled_from_env() is False


def test_preprocess_audio_trims_silence_and_normalizes_quiet_speech():
    sr = 16_000
    silence = [0.0] * int(sr * 0.6)
    quiet_speech = [0.025 * math.sin(2.0 * math.pi * 300.0 * i / sr) for i in range(int(sr * 0.4))]
    raw = silence + quiet_speech + silence

    processed = preprocess_audio_for_stt(raw, sample_rate_hz=sr)
    assert len(processed) < len(raw)
    assert len(processed) >= len(quiet_speech)
    assert compute_rms_level(processed) > compute_rms_level(quiet_speech)
    assert max(abs(s) for s in processed) <= 0.95 + 1e-6


def test_preprocess_audio_handles_empty_and_pure_silence():
    assert preprocess_audio_for_stt([]) == []
    assert preprocess_audio_for_stt([math.nan, math.inf]) == []
    silent = preprocess_audio_for_stt([0.0] * 1600)
    assert len(silent) == 1600
    assert compute_rms_level(silent) == 0.0


def test_local_voice_commands_parse_and_route(tmp_path):
    assert "stop" in LOCAL_VOICE_COMMANDS
    assert "nowa rozmowa" in LOCAL_VOICE_COMMANDS

    stop_intent = parse_voice_intent(_stt("Stop!"))
    assert stop_intent.kind is IntentKind.LOCAL_ACTION
    assert stop_intent.local_action == "cancel_tts"

    reset_intent = parse_voice_intent(_stt("Nowa rozmowa"))
    assert reset_intent.kind is IntentKind.LOCAL_ACTION
    assert reset_intent.local_action == "reset_conversation"

    router = VoiceIntentRouter(swarm_home=tmp_path)
    router._conversation_session_id = "vs_old"
    intent, out = router.process(_stt("resetuj rozmowę"))
    assert intent.kind is IntentKind.LOCAL_ACTION
    assert out.status == "answered"
    assert router._conversation_session_id == ""


def test_app_wires_earcons_and_stop_local_action(tmp_path):
    cues: List[str] = []

    class _StubEarcons(EarconPlayer):
        def play(self, name: str) -> bool:
            cues.append(name)
            return True

    class _StubRecorder:
        is_recording = False

        def start(self) -> None:
            self.is_recording = True

        def stop(self) -> list[float]:
            self.is_recording = False
            return [0.1, -0.1] * 20

    class _StubSTT:
        def transcribe(self, _samples) -> STTResult:
            return _stt("cisza")

    class _StubOSD:
        def __init__(self) -> None:
            self.hidden = False
            self.cards: List[OSDContractCard] = []

        def post_card(self, card: OSDContractCard) -> None:
            self.cards.append(card)

        def post_hide(self) -> None:
            self.hidden = True

        def post_shutdown(self) -> None:
            pass

    class _StubTTS:
        def __init__(self) -> None:
            self.cancelled = 0

        def speak(self, _text: str) -> None:
            pass

        def cancel(self) -> None:
            self.cancelled += 1

        def shutdown(self) -> None:
            pass

    osd = _StubOSD()
    tts = _StubTTS()
    app = BotexEarsApp(
        swarm_home=tmp_path,
        recorder=_StubRecorder(),  # type: ignore[arg-type]
        stt=_StubSTT(),  # type: ignore[arg-type]
        router=VoiceIntentRouter(swarm_home=tmp_path),
        osd=osd,  # type: ignore[arg-type]
        tts=tts,
        earcons=_StubEarcons(enabled=True),
    )

    app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_PRESS, timestamp_s=1.0))
    out = app.handle_trigger_event(
        TriggerEvent(kind=TriggerKind.PTT_RELEASE, timestamp_s=1.5, hold_duration_s=0.5)
    )
    assert out is not None
    assert out.status == "answered"
    assert cues == ["listen_start", "processing"]
    assert osd.hidden is True
    assert tts.cancelled >= 2


def test_earcon_player_passes_device_only_when_selected() -> None:
    calls: list[tuple[tuple, dict]] = []

    class _FakeSD:
        def play(self, *args, **kwargs) -> None:
            calls.append((args, kwargs))

    player = EarconPlayer(enabled=True, sample_rate_hz=16_000, sounddevice_module=_FakeSD())
    assert player.play("listen_start") is True
    assert "device" not in calls[-1][1]

    player.set_output_device(4)
    assert player.play("success") is True
    assert calls[-1][1]["device"] == 4

    player.set_output_device(None)
    assert player.play("processing") is True
    assert "device" not in calls[-1][1]
