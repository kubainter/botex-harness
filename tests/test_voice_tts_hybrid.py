"""Unit tests for local Piper TTS and the hybrid SAPI5 fallback router."""

from __future__ import annotations

import importlib.util
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from botex.voice.tts_piper import (
    DEFAULT_PIPER_VOICE,
    VALID_TTS_BACKENDS,
    HybridVoiceTTS,
    PiperVoiceTTS,
    default_piper_model_path,
    normalize_tts_backend,
    probe_piper_environment,
)


class _FakeSoundDevice:
    def __init__(self) -> None:
        self.play_calls: list[tuple[Any, int]] = []
        self.stop_calls = 0
        self.play_started = threading.Event()

    def play(self, samples: Any, samplerate: int) -> None:
        self.play_calls.append((samples, samplerate))
        self.play_started.set()

    def stop(self) -> None:
        self.stop_calls += 1


class _RawPiperVoice:
    def __init__(self, chunks: list[bytes], sample_rate: int = 22050) -> None:
        self.chunks = chunks
        self.config = SimpleNamespace(sample_rate=sample_rate)
        self.texts: list[str] = []

    def synthesize_stream_raw(self, text: str) -> Any:
        self.texts.append(text)
        return iter(self.chunks)


class _AudioChunk:
    def __init__(self, payload: bytes, sample_rate: int) -> None:
        self.audio_int16_bytes = payload
        self.sample_rate = sample_rate


class _ChunkPiperVoice:
    def __init__(self, payload: bytes, sample_rate: int = 16000) -> None:
        self.payload = payload
        self.sample_rate = sample_rate
        self.texts: list[str] = []

    def synthesize(self, text: str) -> Any:
        self.texts.append(text)
        yield _AudioChunk(self.payload, self.sample_rate)


class _FakePiperBackend:
    def __init__(
        self,
        *,
        result: Any = True,
        exc: Optional[BaseException] = None,
        available: bool = True,
    ) -> None:
        self.result = result
        self.exc = exc
        self.available = available
        self.spoken: list[str] = []
        self.cancel_count = 0
        self.shutdown_count = 0
        self.voice_notice = ""

    def is_available(self) -> bool:
        return self.available

    def speak_sync(self, text: str) -> Any:
        self.spoken.append(text)
        if self.exc is not None:
            raise self.exc
        return self.result

    def cancel(self) -> None:
        self.cancel_count += 1

    def shutdown(self) -> None:
        self.shutdown_count += 1


class _FakeSapiBackend:
    def __init__(self) -> None:
        self.spoken: list[str] = []
        self.cancel_count = 0
        self.shutdown_count = 0
        self.voice_notice = ""

    def speak(self, text: str) -> None:
        self.spoken.append(text)

    def cancel(self) -> None:
        self.cancel_count += 1

    def shutdown(self) -> None:
        self.shutdown_count += 1


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _patch_piper_spec(monkeypatch: pytest.MonkeyPatch, installed: bool) -> None:
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: object() if installed and name == "piper" else None,
    )


def test_normalize_tts_backend_accepts_valid_values_case_insensitively() -> None:
    assert VALID_TTS_BACKENDS == ("auto", "piper", "sapi5")
    assert normalize_tts_backend(None) == "auto"
    assert normalize_tts_backend("auto") == "auto"
    assert normalize_tts_backend(" PIPER ") == "piper"
    assert normalize_tts_backend("SaPi5") == "sapi5"


@pytest.mark.parametrize(
    "backend",
    ["", "unknown", "../piper", "piper/../../sapi5", "piper\x00", "AUTO/.."],
)
def test_normalize_tts_backend_rejects_invalid_and_traversal_inputs(backend: str) -> None:
    assert normalize_tts_backend(backend) == "auto"


def test_default_piper_model_path_uses_voice_basename_and_allowlist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    assert default_piper_model_path() == (
        tmp_path / ".botex" / "voices" / f"{DEFAULT_PIPER_VOICE}.onnx"
    )
    assert default_piper_model_path("../evil") == tmp_path / ".botex" / "voices" / "evil.onnx"
    assert default_piper_model_path("..\\evil voice") == (
        tmp_path / ".botex" / "voices" / "evilvoice.onnx"
    )
    assert default_piper_model_path("..") == (
        tmp_path / ".botex" / "voices" / f"{DEFAULT_PIPER_VOICE}.onnx"
    )


def test_probe_piper_environment_missing_package_and_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_piper_spec(monkeypatch, installed=False)
    missing = tmp_path / "missing.onnx"
    probe = probe_piper_environment(model_path=str(missing), voice="test-voice")
    assert probe["piper_installed"] is False
    assert probe["model_exists"] is False
    assert probe["available"] is False
    assert probe["reason"] == "piper_not_installed"
    assert probe["model_path"] == str(missing)
    assert probe["privacy"] == "local_only"


def test_probe_piper_environment_missing_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_piper_spec(monkeypatch, installed=True)
    probe = probe_piper_environment(model_path=str(tmp_path / "missing.onnx"))
    assert probe["piper_installed"] is True
    assert probe["model_exists"] is False
    assert probe["available"] is False
    assert probe["reason"] == "model_missing"


def test_probe_piper_environment_present_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_piper_spec(monkeypatch, installed=True)
    model = tmp_path / "voice.onnx"
    model.write_bytes(b"local-test-placeholder")
    probe = probe_piper_environment(model_path=str(model), voice="../safe-voice")
    assert probe["piper_installed"] is True
    assert probe["model_exists"] is True
    assert probe["available"] is True
    assert probe["reason"] == "ok"
    assert probe["voice"] == "safe-voice"


def test_piper_speak_sync_sanitizes_text_and_plays_int16_pcm() -> None:
    np = pytest.importorskip("numpy")
    payload = b"\x01\x00" * 22050
    voice = _RawPiperVoice([payload], sample_rate=22050)
    sd = _FakeSoundDevice()
    tts = PiperVoiceTTS(
        model_path="fake-model.onnx",
        piper_voice_factory=lambda path: voice,
        sounddevice_module=sd,
    )
    try:
        assert tts.speak_sync("hello\x00\napi_key=abcdef123456") is True
    finally:
        tts.shutdown()
    assert voice.texts == ["hello [REDACTED]"]
    assert len(sd.play_calls) == 1
    samples, sample_rate = sd.play_calls[0]
    assert sample_rate == 22050
    assert samples.dtype == np.int16
    assert len(samples) == 22050


def test_piper_supports_chunk_objects_from_synthesize() -> None:
    np = pytest.importorskip("numpy")
    sample_rate = 16000
    payload = b"\x02\x00" * sample_rate
    voice = _ChunkPiperVoice(payload, sample_rate=sample_rate)
    sd = _FakeSoundDevice()
    tts = PiperVoiceTTS(
        piper_voice_factory=lambda path: voice,
        sounddevice_module=sd,
    )
    try:
        assert tts.speak_sync("chunk api") is True
    finally:
        tts.shutdown()
    assert voice.texts == ["chunk api"]
    samples, played_rate = sd.play_calls[0]
    assert played_rate == sample_rate
    assert samples.dtype == np.int16
    assert len(samples) == sample_rate


def test_piper_cancel_stops_active_playback() -> None:
    pytest.importorskip("numpy")
    payload = b"\x01\x00" * 22050
    voice = _RawPiperVoice([payload], sample_rate=22050)
    sd = _FakeSoundDevice()
    tts = PiperVoiceTTS(
        piper_voice_factory=lambda path: voice,
        sounddevice_module=sd,
    )
    try:
        assert tts.speak_sync("cancel me") is True
        assert sd.play_started.is_set()
        tts.cancel()
        assert sd.stop_calls >= 1
    finally:
        tts.shutdown()


@pytest.mark.parametrize(
    ("backend", "expected_active", "piper_count", "sapi_count"),
    [
        ("sapi5", "sapi5", 0, 1),
        ("auto", "piper", 1, 0),
        ("piper", "piper", 1, 0),
    ],
)
def test_hybrid_backend_selection(
    backend: str,
    expected_active: str,
    piper_count: int,
    sapi_count: int,
) -> None:
    piper = _FakePiperBackend()
    sapi = _FakeSapiBackend()
    tts = HybridVoiceTTS(backend=backend, piper_tts=piper, sapi_tts=sapi)
    try:
        assert tts.configured_backend == backend
        assert tts.active_backend == expected_active
        tts.speak("hello")
        assert len(piper.spoken) == piper_count
        assert len(sapi.spoken) == sapi_count
    finally:
        tts.shutdown()


def test_hybrid_falls_back_immediately_when_piper_raises() -> None:
    piper = _FakePiperBackend(exc=RuntimeError("boom"))
    sapi = _FakeSapiBackend()
    clock = _Clock()
    tts = HybridVoiceTTS(
        backend="auto",
        piper_tts=piper,
        sapi_tts=sapi,
        failure_threshold=3,
        clock=clock,
    )
    try:
        tts.speak("fallback now")
        assert piper.spoken == ["fallback now"]
        assert sapi.spoken == ["fallback now"]
        status = tts.status_dict()
        assert status["consecutive_failures"] == 1
        assert status["circuit_open"] is False
        assert "boom" in str(status["last_error"])
    finally:
        tts.shutdown()


def test_hybrid_falls_back_when_piper_returns_false() -> None:
    piper = _FakePiperBackend(result=False)
    sapi = _FakeSapiBackend()
    tts = HybridVoiceTTS(backend="piper", piper_tts=piper, sapi_tts=sapi)
    try:
        tts.speak("false means failure")
        assert piper.spoken == ["false means failure"]
        assert sapi.spoken == ["false means failure"]
        assert tts.last_error is not None
    finally:
        tts.shutdown()


def test_hybrid_circuit_breaker_trips_and_recovers_after_cooldown() -> None:
    clock = _Clock()
    piper = _FakePiperBackend(result=False)
    sapi = _FakeSapiBackend()
    tts = HybridVoiceTTS(
        backend="auto",
        piper_tts=piper,
        sapi_tts=sapi,
        failure_threshold=2,
        cooldown_s=100.0,
        clock=clock,
    )
    try:
        tts.speak("first")
        assert tts.circuit_open is False
        clock.now = 1.0
        tts.speak("second")
        assert tts.circuit_open is True
        assert tts.active_backend == "sapi5"
        assert len(piper.spoken) == 2
        assert len(sapi.spoken) == 2
        tts.speak("while open")
        assert len(piper.spoken) == 2
        assert len(sapi.spoken) == 3
        piper.result = True
        clock.now = 101.0
        tts.speak("recovered")
        assert len(piper.spoken) == 3
        assert len(sapi.spoken) == 3
        status = tts.status_dict()
        assert status["circuit_open"] is False
        assert status["consecutive_failures"] == 0
        assert status["last_error"] is None
        assert status["active_backend"] == "piper"
    finally:
        tts.shutdown()


def test_hybrid_cancel_and_shutdown_propagate_to_both_backends() -> None:
    piper = _FakePiperBackend()
    sapi = _FakeSapiBackend()
    tts = HybridVoiceTTS(backend="auto", piper_tts=piper, sapi_tts=sapi)
    tts.cancel()
    tts.shutdown()
    assert piper.cancel_count == 1
    assert sapi.cancel_count == 1
    assert piper.shutdown_count == 1
    assert sapi.shutdown_count == 1


def test_hybrid_status_dict_shape() -> None:
    piper = _FakePiperBackend()
    sapi = _FakeSapiBackend()
    tts = HybridVoiceTTS(backend="auto", piper_tts=piper, sapi_tts=sapi)
    try:
        status = tts.status_dict()
        assert status == {
            "configured_backend": "auto",
            "active_backend": "piper",
            "piper_available": True,
            "circuit_open": False,
            "consecutive_failures": 0,
            "last_error": None,
            "privacy": "local_only",
        }
    finally:
        tts.shutdown()


def test_piper_and_hybrid_tts_output_device_routing() -> None:
    import numpy as np

    calls: list[dict] = []

    class _FakeSD:
        def play(self, samples, sample_rate, **kwargs) -> None:
            del samples, sample_rate
            calls.append(dict(kwargs))

        def stop(self) -> None:
            pass

    class _FakeVoice:
        config = type("_Cfg", (), {"sample_rate": 22050})()

        def synthesize(self, text: str):
            del text
            return [np.zeros(220, dtype=np.float32)]

    piper = PiperVoiceTTS(
        piper_voice_factory=lambda _path: _FakeVoice(),
        sounddevice_module=_FakeSD(),
    )
    hybrid = HybridVoiceTTS(backend="piper", piper_tts=piper)
    try:
        assert piper.speak_sync("Cześć") is True
        assert "device" not in calls[-1]

        hybrid.set_output_device(5)
        assert piper.speak_sync("Test") is True
        assert calls[-1]["device"] == 5

        hybrid.set_output_device(None)
        assert piper.speak_sync("Domyślne") is True
        assert "device" not in calls[-1]
    finally:
        hybrid.shutdown()
