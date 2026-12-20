"""Synthesized RAM-only JARVIS earcons (micro sound cues) for `botex-ears`.

Zero binary audio assets in git, zero network calls, zero extra dependencies:
short harmonic tones are synthesized once into float32 PCM buffers in RAM and
played non-blockingly via `sounddevice` (~10 ms latency). Every failure is
fail-silent so audio-device glitches never disrupt voice capture or TTS.
"""

from __future__ import annotations

import logging
import math
import os
from typing import Any, Callable, Dict, Optional, Tuple

log = logging.getLogger(__name__)

EARCON_SAMPLE_RATE_HZ = 24_000

# Static allowlist of supported cue names -> sequence of (freq_hz, duration_ms, gain).
_CUE_SPECS: Dict[str, Tuple[Tuple[float, float, float], ...]] = {
    "listen_start": ((523.25, 45.0, 0.18), (659.25, 55.0, 0.20)),
    "processing": ((440.0, 65.0, 0.14),),
    "success": ((587.33, 50.0, 0.16), (880.0, 75.0, 0.18)),
    "offline": ((440.0, 70.0, 0.16), (329.63, 95.0, 0.16)),
    "error": ((261.63, 60.0, 0.18), (220.0, 80.0, 0.18)),
}
EARCON_NAMES: Tuple[str, ...] = tuple(_CUE_SPECS.keys())
_EARCON_NAME_MAP: Dict[str, str] = {name: name for name in EARCON_NAMES}


def normalize_earcon_name(name: str) -> Optional[str]:
    """Resolve cue name against static allowlist (CodeQL-safe)."""
    return _EARCON_NAME_MAP.get(str(name or "").strip().lower())


def synthesize_earcon_pcm(
    name: str,
    *,
    sample_rate_hz: int = EARCON_SAMPLE_RATE_HZ,
) -> list[float]:
    """Synthesize a smooth-envelope harmonic tone sequence into mono float32 PCM."""
    canonical = normalize_earcon_name(name)
    if canonical is None:
        return []
    sr = max(8_000, int(sample_rate_hz))
    pcm: list[float] = []
    two_pi = 2.0 * math.pi
    for freq_hz, duration_ms, gain in _CUE_SPECS[canonical]:
        n_samples = max(1, int(round(sr * (duration_ms / 1000.0))))
        fade = max(1, min(n_samples // 4, int(sr * 0.008)))
        for i in range(n_samples):
            t = i / float(sr)
            # Fundamental + gentle 2nd harmonic for a warm sci-fi chime.
            wave = 0.82 * math.sin(two_pi * freq_hz * t) + 0.18 * math.sin(
                two_pi * (freq_hz * 2.0) * t
            )
            env = 1.0
            if i < fade:
                env = i / float(fade)
            elif i >= n_samples - fade:
                env = (n_samples - 1 - i) / float(fade)
            pcm.append(max(-1.0, min(1.0, wave * env * gain)))
    return pcm


def earcons_enabled_from_env() -> bool:
    raw = str(os.environ.get("BOTEX_EARS_EARCONS", "1") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


class EarconPlayer:
    """Non-blocking RAM-cached earcon player with fail-silent audio fallback."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        sample_rate_hz: int = EARCON_SAMPLE_RATE_HZ,
        output_device: Optional[int | str] = None,
        sounddevice_module: Any = None,
        play_fn: Optional[Callable[[list[float], int], None]] = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.sample_rate_hz = max(8_000, int(sample_rate_hz))
        self._output_device = output_device
        self._sd = sounddevice_module
        self._play_fn = play_fn
        self._cache: Dict[str, list[float]] = {
            cue: synthesize_earcon_pcm(cue, sample_rate_hz=self.sample_rate_hz)
            for cue in EARCON_NAMES
        }

    def set_output_device(self, device: Optional[int | str]) -> None:
        """Select output device for subsequent earcon playback."""
        self._output_device = device

    def _get_sounddevice(self) -> Any:
        if self._sd is None:
            import sounddevice as sd

            self._sd = sd
        return self._sd

    def play(self, name: str) -> bool:
        """Play a cached cue non-blockingly. Returns True if playback was dispatched."""
        if not self.enabled:
            return False
        canonical = normalize_earcon_name(name)
        if canonical is None:
            return False
        pcm = self._cache.get(canonical)
        if not pcm:
            return False
        try:
            if self._play_fn is not None:
                self._play_fn(pcm, self.sample_rate_hz)
                return True
            sd = self._get_sounddevice()
            try:
                import numpy as np

                buf: Any = np.asarray(pcm, dtype=np.float32)
            except Exception:
                buf = pcm
            if self._output_device is None:
                sd.play(buf, samplerate=self.sample_rate_hz, blocking=False)
            else:
                sd.play(
                    buf,
                    samplerate=self.sample_rate_hz,
                    blocking=False,
                    device=self._output_device,
                )
            return True
        except Exception:
            log.debug("earcon playback failed for %s", canonical, exc_info=True)
            return False


__all__ = [
    "EARCON_NAMES",
    "EARCON_SAMPLE_RATE_HZ",
    "EarconPlayer",
    "earcons_enabled_from_env",
    "normalize_earcon_name",
    "synthesize_earcon_pcm",
]
