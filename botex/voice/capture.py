"""In-memory 16 kHz mono audio capture ring (`botex-ears`).

Safety invariant: raw microphone PCM samples stay strictly in RAM, bounded by
`max_record_s`, and are discarded immediately after STT inference — never written
to disk.
"""

from __future__ import annotations

import array
import math
import threading
import time
from typing import Any, Callable, Iterable, Optional

SAMPLE_RATE_HZ = 16_000
CHANNELS = 1
DEFAULT_MAX_RECORD_S = 30.0
DEFAULT_LEVEL_INTERVAL_S = 1.0 / 30.0


def compute_rms_level(samples: Iterable[float]) -> float:
    total = 0.0
    count = 0
    for sample in samples:
        value = float(sample)
        if not math.isfinite(value):
            continue
        total += value * value
        count += 1
    if count == 0:
        return 0.0
    return min(1.0, max(0.0, math.sqrt(total / count)))


class AudioCaptureRing:
    """Thread-safe bounded 16 kHz mono PCM float32 ring buffer in RAM."""

    def __init__(
        self,
        *,
        sample_rate_hz: int = SAMPLE_RATE_HZ,
        max_record_s: float = DEFAULT_MAX_RECORD_S,
    ) -> None:
        if sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz must be positive")
        if max_record_s <= 0:
            raise ValueError("max_record_s must be positive")
        self.sample_rate_hz = int(sample_rate_hz)
        self.max_record_s = float(max_record_s)
        self.max_samples = max(1, int(round(self.sample_rate_hz * self.max_record_s)))
        self._lock = threading.Lock()
        self._buf = array.array("f")
        self._dropped_samples = 0

    @property
    def sample_count(self) -> int:
        with self._lock:
            return len(self._buf)

    @property
    def duration_s(self) -> float:
        return self.sample_count / float(self.sample_rate_hz)

    @property
    def dropped_samples(self) -> int:
        with self._lock:
            return self._dropped_samples

    def push_samples(self, samples: Iterable[float]) -> None:
        """Append mono float32 samples, evicting oldest samples past `max_samples`."""
        chunk = array.array("f", (float(s) for s in samples))
        if not chunk:
            return
        with self._lock:
            if len(chunk) >= self.max_samples:
                overflow = len(self._buf) + len(chunk) - self.max_samples
                self._dropped_samples += overflow
                self._buf = array.array("f", chunk[-self.max_samples :])
                return
            self._buf.extend(chunk)
            excess = len(self._buf) - self.max_samples
            if excess > 0:
                del self._buf[:excess]
                self._dropped_samples += excess

    def snapshot_samples(self) -> list[float]:
        with self._lock:
            return list(self._buf)

    def snapshot_numpy(self) -> Any:
        """Return a 1-D `numpy.float32` copy for `faster-whisper` inference."""
        import numpy as np

        with self._lock:
            return np.asarray(self._buf, dtype=np.float32)

    def clear(self) -> None:
        """Discard all raw PCM samples from RAM."""
        with self._lock:
            del self._buf[:]
            self._dropped_samples = 0


class MicrophoneRecorder:
    """Lazy `sounddevice.InputStream` feeder writing mono 16 kHz frames into `AudioCaptureRing`."""

    def __init__(
        self,
        ring: Optional[AudioCaptureRing] = None,
        *,
        sample_rate_hz: int = SAMPLE_RATE_HZ,
        max_record_s: float = DEFAULT_MAX_RECORD_S,
        device: Optional[int | str] = None,
        sounddevice_module: Any = None,
        on_level: Optional[Callable[[float], None]] = None,
        level_interval_s: float = DEFAULT_LEVEL_INTERVAL_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ring = ring or AudioCaptureRing(
            sample_rate_hz=sample_rate_hz,
            max_record_s=max_record_s,
        )
        self._device = device
        self._sd = sounddevice_module
        self._stream: Any = None
        self._active = False
        self._capture_rate_hz = int(sample_rate_hz)
        self._on_level = on_level
        self._level_interval_s = float(level_interval_s)
        self._monotonic = monotonic
        self._last_level_ts = 0.0

    @property
    def is_recording(self) -> bool:
        return self._active

    def set_on_level(self, callback: Optional[Callable[[float], None]]) -> None:
        self._on_level = callback

    def set_device(self, device: Optional[int | str]) -> None:
        """Select input device for subsequent `start()` calls without touching an active stream."""
        self._device = device

    def _emit_level(self, level: float) -> None:
        callback = self._on_level
        if callback is None:
            return
        try:
            callback(level)
        except Exception:
            pass

    def _get_sounddevice(self) -> Any:
        if self._sd is None:
            import sounddevice as sd

            self._sd = sd
        return self._sd

    def _on_audio(self, indata: Any, frames: int, time_info: Any, status: Any) -> None:
        del frames, time_info, status
        if not self._active:
            return
        if hasattr(indata, "reshape"):
            flat = indata.reshape(-1).tolist()
        else:
            flat = [row[0] if isinstance(row, (list, tuple)) else row for row in indata]
        self.ring.push_samples(flat)
        if self._on_level is not None:
            now = self._monotonic()
            if now - self._last_level_ts >= self._level_interval_s:
                self._last_level_ts = now
                self._emit_level(compute_rms_level(flat))

    def start(self) -> None:
        if self._active:
            return
        from botex.voice.audio_devices import open_input_stream_with_fallback

        self.ring.clear()
        sd = self._get_sounddevice()
        self._active = True
        try:
            self._stream, self._capture_rate_hz = open_input_stream_with_fallback(
                sd,
                device=self._device,
                preferred_rate_hz=self.ring.sample_rate_hz,
                channels=CHANNELS,
                callback=self._on_audio,
            )
            self._stream.start()
        except Exception:
            self._active = False
            self._stream = None
            raise

    def stop(self) -> list[float]:
        """Stop capturing, return samples copy, and wipe the internal ring."""
        self._active = False
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()
        samples = self.ring.snapshot_samples()
        self.ring.clear()
        if self._capture_rate_hz != self.ring.sample_rate_hz and samples:
            from botex.voice.audio_devices import resample_mono_pcm

            samples = resample_mono_pcm(samples, self._capture_rate_hz, self.ring.sample_rate_hz)
        self._capture_rate_hz = self.ring.sample_rate_hz
        self._emit_level(0.0)
        self._last_level_ts = 0.0
        return samples


def preprocess_audio_for_stt(
    samples: Iterable[float],
    *,
    sample_rate_hz: int = SAMPLE_RATE_HZ,
    silence_rms_threshold: float = 0.012,
    pad_ms: float = 120.0,
    target_rms: float = 0.12,
    max_gain: float = 8.0,
) -> list[float]:
    """Remove DC offset, trim leading/trailing silence (with speech pad), and normalize gain."""
    cleaned = [float(s) for s in samples if math.isfinite(float(s))]
    if not cleaned:
        return []

    # 1. Remove DC offset
    mean = sum(cleaned) / float(len(cleaned))
    centered = [s - mean for s in cleaned]

    # 2. Energy-based VAD-lite leading/trailing silence trim (20 ms frames)
    sr = max(8_000, int(sample_rate_hz))
    frame_len = max(1, int(round(sr * 0.02)))
    if len(centered) >= frame_len:
        active_frames: list[int] = []
        n_frames = (len(centered) + frame_len - 1) // frame_len
        for idx in range(n_frames):
            chunk = centered[idx * frame_len : (idx + 1) * frame_len]
            if compute_rms_level(chunk) >= silence_rms_threshold:
                active_frames.append(idx)
        if active_frames:
            pad_samples = max(0, int(round(sr * (pad_ms / 1000.0))))
            start_i = max(0, active_frames[0] * frame_len - pad_samples)
            end_i = min(len(centered), (active_frames[-1] + 1) * frame_len + pad_samples)
            trimmed = centered[start_i:end_i]
        else:
            trimmed = centered
    else:
        trimmed = centered

    # 3. Safe RMS gain normalization (never amplifies pure silence or clips >0.95)
    rms = compute_rms_level(trimmed)
    if rms < 1e-4:
        return [max(-1.0, min(1.0, s)) for s in trimmed]
    peak = max(abs(s) for s in trimmed) or 1.0
    gain = min(max_gain, target_rms / rms, 0.95 / peak)
    if gain <= 1.05:
        return [max(-1.0, min(1.0, s)) for s in trimmed]
    return [max(-1.0, min(1.0, s * gain)) for s in trimmed]


__all__ = [
    "AudioCaptureRing",
    "CHANNELS",
    "DEFAULT_LEVEL_INTERVAL_S",
    "DEFAULT_MAX_RECORD_S",
    "MicrophoneRecorder",
    "SAMPLE_RATE_HZ",
    "compute_rms_level",
    "preprocess_audio_for_stt",
]
