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


class _FakeSoundDevice:
    def __init__(self, devices, hostapis, default_device=(0, 1)) -> None:
        self._devices = devices
        self._hostapis = hostapis
        self.default = type("_Default", (), {"device": default_device})()
        self.stream_devices: list[object] = []

    def query_devices(self):
        return self._devices

    def query_hostapis(self):
        return self._hostapis

    def InputStream(self, **kwargs):
        self.stream_devices.append(kwargs.get("device"))

        class _Stream:
            def start(self) -> None:
                pass

            def stop(self) -> None:
                pass

            def close(self) -> None:
                pass

        return _Stream()


def test_audio_devices_dedupe_prefer_wasapi_and_clean_controls() -> None:
    from botex.voice.audio_devices import query_audio_devices, resolve_audio_device

    hostapis = [{"name": "MME"}, {"name": "Windows DirectSound"}, {"name": "Windows WASAPI"}]
    devices = [
        {
            "name": "SteelSeries Sonar - Mic\x00\x01",
            "hostapi": 0,
            "max_input_channels": 2,
            "max_output_channels": 0,
        },
        {
            "name": "SteelSeries Sonar - Mic",
            "hostapi": 2,
            "max_input_channels": 2,
            "max_output_channels": 0,
        },
        {
            "name": "Speakers (Realtek)",
            "hostapi": 0,
            "max_input_channels": 0,
            "max_output_channels": 2,
        },
    ]
    sd = _FakeSoundDevice(devices, hostapis, default_device=(0, 2))

    inputs = query_audio_devices("input", sounddevice_module=sd)
    assert len(inputs) == 1
    assert inputs[0].name == "SteelSeries Sonar - Mic"
    assert inputs[0].hostapi == "Windows WASAPI"
    assert inputs[0].index == 1
    assert inputs[0].is_default_input is True
    assert inputs[0].selection_key == "Windows WASAPI|SteelSeries Sonar - Mic"

    assert resolve_audio_device("", "input", sounddevice_module=sd) is None
    assert resolve_audio_device("default", "input", sounddevice_module=sd) is None
    assert resolve_audio_device(inputs[0].selection_key, "input", sounddevice_module=sd) == 1
    assert resolve_audio_device("SteelSeries Sonar - Mic", "input", sounddevice_module=sd) == 1
    assert resolve_audio_device("Sonar", "input", sounddevice_module=sd) == 1
    assert resolve_audio_device(0, "input", sounddevice_module=sd) == 0
    assert resolve_audio_device(99, "input", sounddevice_module=sd) is None
    assert resolve_audio_device("Missing Mic", "input", sounddevice_module=sd) is None


def test_recorder_set_device_applies_to_next_start() -> None:
    sd = _FakeSoundDevice([], [])
    recorder = MicrophoneRecorder(device=1, sounddevice_module=sd)
    recorder.start()
    recorder.stop()

    recorder.set_device(3)
    recorder.start()
    recorder.stop()

    recorder.set_device(None)
    recorder.start()
    recorder.stop()

    assert sd.stream_devices == [1, 3, None]


def test_audio_devices_drops_wdm_ks_and_folds_truncated_mme() -> None:
    from botex.voice.audio_devices import query_audio_devices

    hostapis = [{"name": "MME"}, {"name": "Windows WASAPI"}, {"name": "Windows WDM-KS"}]
    devices = [
        {
            "name": "Mikrofon (4 — Arctis Nova Pro W",
            "hostapi": 0,
            "max_input_channels": 2,
            "max_output_channels": 0,
        },
        {
            "name": "Mapowanie dźwięku Microsoft - Input",
            "hostapi": 0,
            "max_input_channels": 2,
            "max_output_channels": 0,
        },
        {
            "name": "Mikrofon (4 — Arctis Nova Pro Wireless)",
            "hostapi": 1,
            "max_input_channels": 2,
            "max_output_channels": 0,
        },
        {
            "name": "Input ()",
            "hostapi": 2,
            "max_input_channels": 2,
            "max_output_channels": 0,
        },
    ]
    sd = _FakeSoundDevice(devices, hostapis, default_device=(0, -1))
    inputs = query_audio_devices("input", sounddevice_module=sd)
    assert len(inputs) == 1
    assert inputs[0].hostapi == "Windows WASAPI"
    assert inputs[0].name == "Mikrofon (4 — Arctis Nova Pro Wireless)"
    assert inputs[0].is_default_input is True


def test_wasapi_samplerate_fallback_and_resampling() -> None:
    from botex.voice.audio_devices import (
        open_input_stream_with_fallback,
        play_with_resample_fallback,
        resample_mono_pcm,
    )

    assert resample_mono_pcm([], 48000, 16000) == []
    assert resample_mono_pcm([0.0, 1.0, 0.0], 16000, 16000) == [0.0, 1.0, 0.0]
    down = resample_mono_pcm([float(i) / 47.0 for i in range(48)], 48000, 16000)
    assert len(down) == 16
    assert down[0] == pytest.approx(0.0)
    assert down[-1] == pytest.approx(1.0)

    class _WasapiSD:
        def __init__(self) -> None:
            self.input_rates: list[int] = []
            self.play_calls: list[tuple[int, int, dict]] = []

        def query_devices(self, device=None):
            if device == 48:
                return {"default_samplerate": 48000.0}
            return []

        def InputStream(self, **kwargs):
            rate = int(kwargs["samplerate"])
            self.input_rates.append(rate)
            if rate == 16000:
                raise RuntimeError("Invalid sample rate [PaErrorCode -9997]")

            class _Stream:
                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

            return _Stream()

        def play(self, samples, samplerate, **kwargs) -> None:
            rate = int(samplerate)
            self.play_calls.append((len(samples), rate, dict(kwargs)))
            if rate == 24000:
                raise RuntimeError("Invalid sample rate [PaErrorCode -9997]")

    sd = _WasapiSD()
    stream, actual_rate = open_input_stream_with_fallback(
        sd,
        device=48,
        preferred_rate_hz=16000,
        channels=1,
        callback=lambda *_a: None,
    )
    assert stream is not None
    assert actual_rate == 48000
    assert sd.input_rates == [16000, 48000]

    played_rate = play_with_resample_fallback(
        sd,
        [0.0] * 24,
        24000,
        device=48,
        blocking=False,
    )
    assert played_rate == 48000
    assert sd.play_calls[0][1] == 24000
    assert sd.play_calls[1][0] == 48
    assert sd.play_calls[1][1] == 48000
    assert sd.play_calls[1][2]["device"] == 48

    recorder = MicrophoneRecorder(device=48, sample_rate_hz=16000, sounddevice_module=sd)
    recorder.start()
    recorder.ring.push_samples([0.25] * 48)
    samples = recorder.stop()
    assert len(samples) == 16


def test_play_with_resample_fallback_upmixes_spatial_8ch_sonar() -> None:
    from botex.voice.audio_devices import play_with_resample_fallback

    class _Sonar8ChSD:
        def __init__(self) -> None:
            self.calls: list[tuple[int, int, int]] = []

        def query_devices(self, device=None):
            if device == 45:
                return {"default_samplerate": 96000.0, "max_output_channels": 8}
            return []

        def play(self, samples, samplerate, **kwargs) -> None:
            del kwargs
            rate = int(samplerate)
            ch = len(samples[0]) if len(samples) > 0 and hasattr(samples[0], "__len__") else 1
            self.calls.append((len(samples), rate, ch))
            if ch != 8:
                raise RuntimeError("Invalid number of channels [PaErrorCode -9998]")
            if rate != 96000:
                raise RuntimeError("Invalid sample rate [PaErrorCode -9997]")

    sd = _Sonar8ChSD()
    rate = play_with_resample_fallback(sd, [0.5] * 24, 24000, device=45, blocking=False)
    assert rate == 96000
    assert sd.calls[-1] == (96, 96000, 8)
