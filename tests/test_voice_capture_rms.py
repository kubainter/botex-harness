"""Hermetic tests for real-time microphone RMS level telemetry."""

from __future__ import annotations

import math

import pytest

import botex.voice.capture as capture
from botex.voice.capture import DEFAULT_LEVEL_INTERVAL_S, MicrophoneRecorder, compute_rms_level


class _FakeClock:
    def __init__(self, now: float = 10.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _feed(recorder: MicrophoneRecorder, samples: list[float]) -> None:
    recorder._on_audio(samples, len(samples), None, None)


def test_level_telemetry_exports() -> None:
    assert DEFAULT_LEVEL_INTERVAL_S == pytest.approx(1.0 / 30.0)
    assert "DEFAULT_LEVEL_INTERVAL_S" in capture.__all__
    assert "compute_rms_level" in capture.__all__


def test_compute_rms_level_reference_levels() -> None:
    assert compute_rms_level([]) == 0.0
    assert compute_rms_level([0.0] * 160) == 0.0
    assert compute_rms_level([1.0, -1.0] * 80) == pytest.approx(1.0)
    assert compute_rms_level([0.5] * 16) == pytest.approx(0.5)


def test_compute_rms_level_non_finite_values_are_safe() -> None:
    assert compute_rms_level([math.nan]) == 0.0
    assert compute_rms_level([math.inf, -math.inf]) == 0.0
    assert compute_rms_level([math.nan, 0.5, math.inf, -0.5]) == pytest.approx(0.5)
    assert compute_rms_level([2.0, -2.0]) == 1.0


def test_level_emission_is_rate_limited_by_monotonic_clock() -> None:
    levels: list[float] = []
    clock = _FakeClock()
    recorder = MicrophoneRecorder(
        on_level=levels.append,
        level_interval_s=0.5,
        monotonic=clock,
    )
    recorder._active = True

    _feed(recorder, [0.5] * 16)
    assert len(levels) == 1
    assert levels[0] == pytest.approx(0.5)

    clock.now = 10.49
    _feed(recorder, [1.0] * 16)
    assert len(levels) == 1

    clock.now = 10.5
    _feed(recorder, [1.0] * 16)
    assert len(levels) == 2
    assert levels[1] == pytest.approx(1.0)


def test_level_callback_exception_does_not_abort_audio_capture() -> None:
    levels: list[float] = []

    def broken_callback(level: float) -> None:
        levels.append(level)
        raise RuntimeError("boom")

    recorder = MicrophoneRecorder(
        on_level=broken_callback,
        level_interval_s=0.0,
        monotonic=_FakeClock(),
    )
    recorder._active = True

    _feed(recorder, [0.25, -0.25])
    _feed(recorder, [0.5])

    assert len(levels) == 2
    assert recorder.ring.sample_count == 3
    assert recorder.ring.snapshot_samples() == [0.25, -0.25, 0.5]


def test_stop_emits_zero_level_and_resets_rate_limit_clock() -> None:
    levels: list[float] = []
    recorder = MicrophoneRecorder(
        on_level=levels.append,
        level_interval_s=0.5,
        monotonic=_FakeClock(),
    )
    recorder._active = True
    _feed(recorder, [0.5] * 16)
    assert len(levels) == 1

    samples = recorder.stop()

    assert samples == [0.5] * 16
    assert levels[-1] == 0.0
    assert len(levels) == 2
    assert recorder._last_level_ts == 0.0


def test_set_on_level_wires_and_clears_callback_dynamically() -> None:
    levels_a: list[float] = []
    levels_b: list[float] = []
    recorder = MicrophoneRecorder(level_interval_s=0.0, monotonic=_FakeClock())
    recorder._active = True

    _feed(recorder, [0.5] * 16)
    assert levels_a == []
    assert levels_b == []

    recorder.set_on_level(levels_a.append)
    _feed(recorder, [0.5] * 16)
    assert len(levels_a) == 1

    recorder.set_on_level(None)
    _feed(recorder, [0.5] * 16)
    assert len(levels_a) == 1
    assert levels_b == []

    recorder.set_on_level(levels_b.append)
    _feed(recorder, [0.5] * 16)
    assert len(levels_b) == 1
