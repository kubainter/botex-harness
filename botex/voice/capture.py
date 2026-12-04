"""In-memory 16 kHz mono audio capture ring (`botex-ears`).

Safety invariant: raw microphone PCM samples stay strictly in RAM, bounded by
`max_record_s`, and are discarded immediately after STT inference — never written
to disk.
"""

from __future__ import annotations

import array
import threading
from typing import Any, Iterable, Optional

SAMPLE_RATE_HZ = 16_000
CHANNELS = 1
DEFAULT_MAX_RECORD_S = 30.0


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
    ) -> None:
        self.ring = ring or AudioCaptureRing(
            sample_rate_hz=sample_rate_hz,
            max_record_s=max_record_s,
        )
        self._device = device
        self._sd = sounddevice_module
        self._stream: Any = None
        self._active = False

    @property
    def is_recording(self) -> bool:
        return self._active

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

    def start(self) -> None:
        if self._active:
            return
        self.ring.clear()
        sd = self._get_sounddevice()
        self._active = True
        self._stream = sd.InputStream(
            samplerate=self.ring.sample_rate_hz,
            channels=CHANNELS,
            dtype="float32",
            device=self._device,
            callback=self._on_audio,
        )
        self._stream.start()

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
        return samples


__all__ = [
    "AudioCaptureRing",
    "CHANNELS",
    "DEFAULT_MAX_RECORD_S",
    "MicrophoneRecorder",
    "SAMPLE_RATE_HZ",
]
