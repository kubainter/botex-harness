"""Unit tests for Stage 1B of Plan 039 (`botex.voice` guards, types, triggers, capture, STT)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Optional

import pytest

from botex.voice import (
    VOICE_INSTALL_HINT,
    VoiceEnvironmentError,
    check_voice_environment,
    require_voice_environment,
)
from botex.voice.capture import AudioCaptureRing, MicrophoneRecorder
from botex.voice.stt import (
    STTConfig,
    WhisperSTT,
    build_initial_prompt,
    evaluate_hallucination_gates,
    normalize_stt_languages,
)
from botex.voice.triggers import (
    ERROR_HOTKEY_ALREADY_REGISTERED,
    HOTKEY_ID_CANCEL,
    HOTKEY_ID_CONFIRM,
    HOTKEY_ID_PTT,
    HotkeyRegistrationError,
    HotkeyTrigger,
    WakeWordTrigger,
)
from botex.voice.types import (
    ALLOWED_VOICE_MODES,
    STTResult,
    TriggerEvent,
    TriggerKind,
)


class _FakeWin32API:
    def __init__(
        self,
        *,
        fail_hotkey_id: Optional[int] = None,
        fail_code: int = ERROR_HOTKEY_ALREADY_REGISTERED,
    ) -> None:
        self.fail_hotkey_id = fail_hotkey_id
        self.fail_code = fail_code
        self.registered: list[int] = []
        self.unregistered: list[int] = []
        self.key_down = False
        self._queue: list[Optional[int]] = []
        self._cv = threading.Condition()

    def register_hotkey(self, hotkey_id: int, modifiers: int, vk_code: int) -> tuple[bool, int]:
        del modifiers, vk_code
        if self.fail_hotkey_id == hotkey_id:
            return False, self.fail_code
        self.registered.append(hotkey_id)
        return True, 0

    def unregister_hotkey(self, hotkey_id: int) -> bool:
        self.unregistered.append(hotkey_id)
        return True

    def get_async_key_state(self, vk_code: int) -> int:
        del vk_code
        return 0x8000 if self.key_down else 0

    def get_current_thread_id(self) -> int:
        return 42

    def post_quit(self, thread_id: int) -> bool:
        del thread_id
        with self._cv:
            self._queue.append(None)
            self._cv.notify_all()
        return True

    def push_hotkey(self, hotkey_id: int) -> None:
        with self._cv:
            self._queue.append(hotkey_id)
            self._cv.notify_all()

    def poll_hotkey_id(self) -> Optional[int]:
        with self._cv:
            while not self._queue:
                self._cv.wait(timeout=1.0)
            return self._queue.pop(0)


@dataclass
class _FakeSegment:
    text: str
    no_speech_prob: float = 0.05
    avg_logprob: float = -0.25
    compression_ratio: float = 1.2


@dataclass
class _FakeInfo:
    language: str = "pl"
    language_probability: float = 0.0
    all_language_probs: object = None


class _FakeWhisperModel:
    def __init__(self, segments: list[_FakeSegment], language: str = "pl") -> None:
        self.segments = segments
        self.language = language
        self.last_kwargs: dict = {}

    def transcribe(self, audio, **kwargs):
        del audio
        self.last_kwargs = dict(kwargs)
        return iter(self.segments), _FakeInfo(language=self.language)


def test_voice_env_guard_non_win32_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr("botex.voice.sys.platform", "linux")
    monkeypatch.setattr("botex.voice.importlib.util.find_spec", lambda name: object())
    probe = check_voice_environment(require_win32=True)
    assert probe["ok"] is False
    assert probe["platform_ok"] is False
    with pytest.raises(VoiceEnvironmentError, match="Windows 11"):
        require_voice_environment(require_win32=True)


def test_voice_env_guard_missing_extras_shows_install_hint(monkeypatch) -> None:
    monkeypatch.setattr("botex.voice.sys.platform", "win32")
    monkeypatch.setattr(
        "botex.voice.importlib.util.find_spec",
        lambda name: None if name == "faster_whisper" else object(),
    )
    probe = check_voice_environment(require_win32=True)
    assert probe["ok"] is False
    assert probe["missing_modules"] == ["faster_whisper"]
    with pytest.raises(VoiceEnvironmentError, match=r"pip install -e \.\[voice\]"):
        require_voice_environment(require_win32=True)
    assert VOICE_INSTALL_HINT == "pip install -e .[voice]"


def test_allowed_voice_modes_strict_allowlist() -> None:
    assert ALLOWED_VOICE_MODES == ("readonly", "plan", "edit")
    assert "destructive" not in ALLOWED_VOICE_MODES
    assert "full" not in ALLOWED_VOICE_MODES


def test_hotkey_trigger_error_1409_raises_actionable_error() -> None:
    api = _FakeWin32API(fail_hotkey_id=HOTKEY_ID_PTT, fail_code=ERROR_HOTKEY_ALREADY_REGISTERED)
    trigger = HotkeyTrigger(win32_api=api)
    with pytest.raises(HotkeyRegistrationError) as exc_info:
        trigger.start()
    assert exc_info.value.error_code == ERROR_HOTKEY_ALREADY_REGISTERED
    assert "already registered" in str(exc_info.value)


def test_hotkey_trigger_ptt_hold_gate_and_confirm_cancel() -> None:
    api = _FakeWin32API()
    events: list[TriggerEvent] = []
    trigger = HotkeyTrigger(
        win32_api=api,
        min_hold_s=0.05,
        release_poll_interval_s=0.005,
        register_confirm=True,
    )
    trigger.register_handlers(on_trigger=events.append)
    trigger.start()
    try:
        # Short tap (< min_hold_s): must NOT emit PTT_PRESS or PTT_RELEASE
        api.key_down = False
        trigger.handle_hotkey_id(HOTKEY_ID_PTT)
        time.sleep(0.03)
        assert events == []

        # Sustained hold (>= min_hold_s): emits PTT_PRESS then PTT_RELEASE
        api.key_down = True
        trigger.handle_hotkey_id(HOTKEY_ID_PTT)
        time.sleep(0.08)
        api.key_down = False
        time.sleep(0.04)

        kinds = [e.kind for e in events]
        assert kinds[:2] == [TriggerKind.PTT_PRESS, TriggerKind.PTT_RELEASE]
        assert events[1].hold_duration_s >= 0.05

        # Confirm and Cancel hotkeys emit immediately
        trigger.handle_hotkey_id(HOTKEY_ID_CONFIRM)
        trigger.handle_hotkey_id(HOTKEY_ID_CANCEL)
        assert [e.kind for e in events[2:]] == [TriggerKind.CONFIRM, TriggerKind.CANCEL]
    finally:
        trigger.stop()
    assert set(api.unregistered) == {HOTKEY_ID_PTT, HOTKEY_ID_CONFIRM, HOTKEY_ID_CANCEL}


def test_wake_word_trigger_slot_reserved() -> None:
    ww = WakeWordTrigger("BoteX")
    ww.register_handlers(on_trigger=lambda e: None)
    # Plan 073: WakeWordTrigger is opt-in (disabled by default); start() returns False safely.
    assert ww.enabled is False
    assert ww.start() is False
    assert ww.is_running is False
    assert ww.stop() is None


def test_audio_capture_ring_bounded_and_wiped_in_ram() -> None:
    ring = AudioCaptureRing(sample_rate_hz=100, max_record_s=0.1)  # max 10 samples
    assert ring.max_samples == 10
    ring.push_samples([float(i) for i in range(6)])
    assert ring.sample_count == 6
    assert ring.dropped_samples == 0

    ring.push_samples([float(i) for i in range(6, 15)])
    assert ring.sample_count == 10
    assert ring.dropped_samples == 5
    assert ring.snapshot_samples() == [float(i) for i in range(5, 15)]

    ring.clear()
    assert ring.sample_count == 0
    assert ring.snapshot_samples() == []


def test_microphone_recorder_clears_ring_on_stop() -> None:
    class _FakeStream:
        def __init__(self, **kwargs):
            self.cb = kwargs["callback"]
            self.started = False
            self.stopped = False
            self.closed = False

        def start(self):
            self.started = True
            self.cb([[0.25], [0.5]], 2, None, None)

        def stop(self):
            self.stopped = True

        def close(self):
            self.closed = True

    class _FakeSD:
        InputStream = _FakeStream

    rec = MicrophoneRecorder(sounddevice_module=_FakeSD())
    rec.start()
    samples = rec.stop()
    assert samples == [pytest.approx(0.25), pytest.approx(0.5)]
    assert rec.ring.sample_count == 0


def test_stt_initial_prompt_and_model_size_allowlist() -> None:
    prompt = build_initial_prompt(["docs-updater", "bad slug; rm -rf", "security-checker"])
    assert "botex" in prompt
    assert "docs-updater" in prompt
    assert "security-checker" in prompt
    assert "rm -rf" not in prompt

    assert STTConfig(model_size="tiny").normalized_model_size() == "tiny"
    assert STTConfig(model_size="BASE").normalized_model_size() == "base"
    assert STTConfig(model_size="large-v3-arbitrary").normalized_model_size() == "small"


def test_stt_hallucination_gates_and_transcribe() -> None:
    cfg = STTConfig()
    assert (
        evaluate_hallucination_gates(
            text="test", no_speech_prob=0.7, avg_logprob=-0.2, compression_ratio=1.1, config=cfg
        )
        == "no_speech_prob"
    )
    assert (
        evaluate_hallucination_gates(
            text="test", no_speech_prob=0.1, avg_logprob=-1.5, compression_ratio=1.1, config=cfg
        )
        == "low_logprob"
    )
    assert (
        evaluate_hallucination_gates(
            text="test", no_speech_prob=0.1, avg_logprob=-0.2, compression_ratio=2.8, config=cfg
        )
        == "high_compression_ratio"
    )

    good_model = _FakeWhisperModel([_FakeSegment(text="Sprawdź testy w harness")], language="pl")
    stt = WhisperSTT(config=cfg, model=good_model, bot_slugs=("docs-updater",))
    res = stt.transcribe([0.1] * 1600)
    assert isinstance(res, STTResult)
    assert res.accepted is True
    assert res.text == "Sprawdź testy w harness"
    assert res.language == "pl"
    assert good_model.last_kwargs["vad_filter"] is True
    assert good_model.last_kwargs["beam_size"] == 1
    assert good_model.last_kwargs["condition_on_previous_text"] is False
    assert good_model.last_kwargs["without_timestamps"] is True
    assert "docs-updater" in good_model.last_kwargs["initial_prompt"]

    bad_model = _FakeWhisperModel([_FakeSegment(text="hallucination", no_speech_prob=0.85)])
    stt_bad = WhisperSTT(config=cfg, model=bad_model)
    res_bad = stt_bad.transcribe([0.1] * 1600)
    assert res_bad.accepted is False
    assert res_bad.text == ""
    assert res_bad.rejected_reason == "no_speech_prob"


def test_stt_language_normalization_defaults_to_pl_en_and_supports_auto() -> None:
    assert normalize_stt_languages(None) == ("pl", "en")
    assert normalize_stt_languages("pl, en xx pl") == ("pl", "en")
    assert normalize_stt_languages(["EN", "pl"]) == ("en", "pl")
    assert normalize_stt_languages("auto") == ()
    assert normalize_stt_languages(()) == ()


def test_stt_redecodes_in_best_allowed_language_when_detection_is_outside_allowlist() -> None:
    class _DetectingModel:
        def __init__(self) -> None:
            self.language_calls: list[object] = []

        def transcribe(self, audio, **kwargs):
            del audio
            language = kwargs["language"]
            self.language_calls.append(language)
            if language is None:
                return iter([]), _FakeInfo(
                    language="xx",
                    language_probability=0.40,
                    all_language_probs=[("xx", 0.40), ("en", 0.35), ("pl", 0.25)],
                )
            return iter([_FakeSegment(text="run tests")]), _FakeInfo(
                language=language,
                language_probability=1.0,
            )

    model = _DetectingModel()
    stt = WhisperSTT(config=STTConfig(allowed_languages=("pl", "en")), model=model)
    res = stt.transcribe([0.1] * 1600)

    assert model.language_calls == [None, "en"]
    assert res.language == "en"
    assert res.language_probability == pytest.approx(0.35)


def test_stt_allowed_detected_language_reuses_initial_transcription() -> None:
    class _DetectingModel:
        def __init__(self) -> None:
            self.language_calls: list[object] = []

        def transcribe(self, audio, **kwargs):
            del audio
            language = kwargs["language"]
            self.language_calls.append(language)
            return iter([_FakeSegment(text="uruchom testy")]), _FakeInfo(
                language="pl",
                language_probability=0.40,
                all_language_probs=[("pl", 0.40), ("en", 0.35), ("xx", 0.25)],
            )

    model = _DetectingModel()
    stt = WhisperSTT(config=STTConfig(allowed_languages=("pl", "en")), model=model)
    res = stt.transcribe([0.1] * 1600)

    assert model.language_calls == [None]
    assert res.language == "pl"
    assert res.text == "uruchom testy"
    assert res.language_probability == pytest.approx(0.40)


def test_stt_disallowed_language_without_probability_list_uses_first_allowed_fallback() -> None:
    class _DetectingModel:
        def __init__(self) -> None:
            self.language_calls: list[object] = []

        def transcribe(self, audio, **kwargs):
            del audio
            language = kwargs["language"]
            self.language_calls.append(language)
            if language is None:
                return iter([]), _FakeInfo(language="xx", language_probability=0.40)
            return iter([_FakeSegment(text="fallback")]), _FakeInfo(
                language=language,
                language_probability=1.0,
            )

    model = _DetectingModel()
    stt = WhisperSTT(config=STTConfig(allowed_languages=("pl", "en")), model=model)
    res = stt.transcribe([0.1] * 1600)

    assert model.language_calls == [None, "pl"]
    assert res.language == "pl"
    assert res.language_probability == 0.0


def test_stt_fixed_language_still_forces_whisper_language() -> None:
    model = _FakeWhisperModel([_FakeSegment(text="hello")], language="en")
    stt = WhisperSTT(config=STTConfig(language="en", allowed_languages=("pl", "en")), model=model)
    res = stt.transcribe([0.1] * 1600)

    assert model.last_kwargs["language"] == "en"
    assert res.accepted is True
    assert res.language_probability == 1.0


def test_stt_explicit_auto_language_remains_unrestricted() -> None:
    model = _FakeWhisperModel([_FakeSegment(text="hello")], language="en")
    stt = WhisperSTT(config=STTConfig(allowed_languages=()), model=model)
    res = stt.transcribe([0.1] * 1600)

    assert model.last_kwargs["language"] is None
    assert res.accepted is True
    assert res.language == "en"
