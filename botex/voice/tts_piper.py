"""Local-only Piper neural TTS with a SAPI5 hybrid fallback."""

from __future__ import annotations

import importlib.util
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from botex.tools.security import mask_secrets, sanitize_error_text
from botex.voice.tts_win32 import Win32SapiTTS, _sanitize_tts_text

DEFAULT_PIPER_VOICE = "pl_PL-gosia-medium"
VALID_TTS_BACKENDS = ("auto", "piper", "sapi5")
_BACKEND_MAP = {"auto": "auto", "piper": "piper", "sapi5": "sapi5"}
_VOICE_CHAR_MAP = {
    c: c for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
}
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_AUDIO_PAYLOAD_NAMES = (
    "audio_int16_bytes",
    "audio_bytes",
    "audio_float_array",
    "pcm_bytes",
    "samples",
    "audio",
    "data",
)
_RATE_NAMES = ("sample_rate", "samplerate", "sample_rate_hz", "rate")
_DEFAULT_SAMPLE_RATE = 22050


class _PiperCancelled(Exception):
    pass


def normalize_tts_backend(backend: Optional[str]) -> str:
    if not isinstance(backend, str):
        return "auto"
    normalized = backend.strip().lower()
    return _BACKEND_MAP.get(normalized, "auto")


def _sanitize_voice_name(voice: str) -> str:
    raw = str(voice or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    chars: list[str] = []
    for ch in raw:
        mapped = _VOICE_CHAR_MAP.get(ch)
        if mapped is not None:
            chars.append(mapped)
    safe = "".join(chars)
    if not safe or not safe.strip("."):
        return DEFAULT_PIPER_VOICE
    return safe


def default_piper_model_path(voice: str = DEFAULT_PIPER_VOICE) -> Path:
    safe_voice = _sanitize_voice_name(voice)
    return Path.home() / ".botex" / "voices" / f"{safe_voice}.onnx"


def probe_piper_environment(
    *,
    model_path: Optional[str] = None,
    voice: str = DEFAULT_PIPER_VOICE,
) -> dict[str, object]:
    safe_voice = _sanitize_voice_name(voice)
    try:
        resolved = (
            Path(model_path).expanduser() if model_path else default_piper_model_path(safe_voice)
        )
    except Exception:
        resolved = default_piper_model_path(DEFAULT_PIPER_VOICE)
    try:
        piper_installed = importlib.util.find_spec("piper") is not None
    except Exception:
        piper_installed = False
    try:
        model_exists = resolved.is_file()
    except OSError:
        model_exists = False
    available = piper_installed and model_exists
    if available:
        reason = "ok"
    elif not piper_installed:
        reason = "piper_not_installed"
    else:
        reason = "model_missing"
    return {
        "piper_installed": piper_installed,
        "model_path": str(resolved),
        "model_exists": model_exists,
        "voice": safe_voice,
        "available": available,
        "reason": reason,
        "privacy": "local_only",
    }


def _coerce_rate(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        rate = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if 0 < rate <= 768000:
        return rate
    return None


class PiperVoiceTTS:
    """Non-blocking local neural TTS speaker implementing `TTSProtocol`."""

    def __init__(
        self,
        *,
        voice: str = DEFAULT_PIPER_VOICE,
        model_path: Optional[str] = None,
        output_device: Optional[int | str] = None,
        piper_voice_factory: Optional[Callable[[str], Any]] = None,
        sounddevice_module: Any = None,
        synthesis_timeout_s: float = 4.0,
    ) -> None:
        self.voice = _sanitize_voice_name(voice)
        self.model_path = (
            Path(model_path).expanduser() if model_path else default_piper_model_path(self.voice)
        )
        self._output_device = output_device
        self.synthesis_timeout_s = max(0.01, float(synthesis_timeout_s))
        self._piper_voice_factory = piper_voice_factory
        self._sounddevice_module = sounddevice_module
        self._voice_obj: Any = None
        self._voice_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._shutdown = False
        self._generation = 0
        self._active_abort: Optional[threading.Event] = None
        self._active_sd: Any = None
        self._threads: set[threading.Thread] = set()
        self._last_error: Optional[str] = None

    def set_output_device(self, device: Optional[int | str]) -> None:
        """Select output device for subsequent Piper playback calls."""
        with self._state_lock:
            self._output_device = device

    @property
    def last_error(self) -> Optional[str]:
        with self._state_lock:
            return self._last_error

    @property
    def voice_notice(self) -> str:
        return "" if self.is_available() else "Piper neural voice is unavailable"

    def is_available(self) -> bool:
        if self._piper_voice_factory is not None:
            return True
        probe = probe_piper_environment(model_path=str(self.model_path), voice=self.voice)
        return bool(probe["available"])

    def _set_last_error(self, value: Optional[str]) -> None:
        with self._state_lock:
            self._last_error = value

    @staticmethod
    def _numpy() -> Any:
        import numpy as np

        return np

    @staticmethod
    def _clean_text(text: str) -> str:
        masked = mask_secrets(str(text or ""))
        return _sanitize_tts_text(_CONTROL_CHARS.sub("", masked))

    def _load_voice(self) -> Any:
        with self._voice_lock:
            if self._voice_obj is not None:
                return self._voice_obj
            if self._piper_voice_factory is not None:
                voice_obj = self._piper_voice_factory(str(self.model_path))
            else:
                import piper

                voice_obj = piper.PiperVoice.load(str(self.model_path))
            if voice_obj is None:
                raise RuntimeError("piper voice factory returned no voice")
            self._voice_obj = voice_obj
            return voice_obj

    def _get_sounddevice(self) -> Any:
        if self._sounddevice_module is None:
            import sounddevice as sd

            self._sounddevice_module = sd
        return self._sounddevice_module

    def _claim_generation(self) -> Optional[int]:
        with self._state_lock:
            if self._shutdown:
                return None
            self._generation += 1
            generation = self._generation
            abort = self._active_abort
            sd = self._active_sd
        if abort is not None:
            abort.set()
        if sd is not None:
            self._stop_sounddevice(sd)
        return generation

    def _is_current(self, generation: int) -> bool:
        with self._state_lock:
            return not self._shutdown and generation == self._generation

    def _register_abort(self, generation: int, abort: threading.Event) -> bool:
        with self._state_lock:
            if self._shutdown or generation != self._generation:
                return False
            self._active_abort = abort
            return True

    @staticmethod
    def _stop_sounddevice(sd: Any) -> None:
        try:
            sd.stop()
        except Exception:
            pass

    def speak(self, text: str) -> None:
        cleaned = self._clean_text(text)
        if not cleaned:
            return
        generation = self._claim_generation()
        if generation is None:
            return
        worker = threading.Thread(
            target=self._speak_worker,
            args=(cleaned, generation),
            name="botex-ears-piper-tts",
            daemon=True,
        )
        with self._state_lock:
            if self._shutdown:
                return
            self._threads.add(worker)
        try:
            worker.start()
        except Exception:
            with self._state_lock:
                self._threads.discard(worker)

    def _speak_worker(self, text: str, generation: int) -> None:
        try:
            self._perform_speak(text, generation)
        finally:
            with self._state_lock:
                self._threads.discard(threading.current_thread())

    def speak_sync(self, text: str) -> bool:
        cleaned = self._clean_text(text)
        if not cleaned:
            return False
        generation = self._claim_generation()
        if generation is None:
            return False
        return self._perform_speak(cleaned, generation)

    def _perform_speak(self, text: str, generation: int) -> bool:
        abort = threading.Event()
        if not self._register_abort(generation, abort):
            return False
        playback_started = False
        try:
            if abort.is_set() or not self._is_current(generation):
                raise _PiperCancelled
            voice_obj = self._load_voice()
            chunks = self._synthesize_with_timeout(voice_obj, text, abort)
            if abort.is_set() or not self._is_current(generation):
                raise _PiperCancelled
            samples, sample_rate = self._combine_chunks(chunks)
            sd = self._get_sounddevice()
            playback_started = self._start_playback(
                sd,
                samples,
                sample_rate,
                generation,
                abort,
            )
            if not playback_started:
                raise _PiperCancelled
            self._set_last_error(None)
            return True
        except _PiperCancelled:
            return False
        except Exception as exc:
            self._set_last_error(sanitize_error_text(exc))
            return False
        finally:
            if not playback_started:
                with self._state_lock:
                    if self._active_abort is abort:
                        self._active_abort = None

    def _synthesize_with_timeout(
        self,
        voice_obj: Any,
        text: str,
        abort: threading.Event,
    ) -> list[tuple[Any, int]]:
        result: list[list[tuple[Any, int]]] = []
        failures: list[Exception] = []

        def target() -> None:
            try:
                result.append(self._synthesize_chunks(voice_obj, text, abort))
            except Exception as exc:
                failures.append(exc)

        worker = threading.Thread(
            target=target,
            name="botex-ears-piper-synthesis",
            daemon=True,
        )
        worker.start()
        worker.join(timeout=self.synthesis_timeout_s)
        if worker.is_alive():
            abort.set()
            raise TimeoutError("piper synthesis timed out")
        if failures:
            raise failures[0]
        return result[0] if result else []

    def _synthesize_chunks(
        self,
        voice_obj: Any,
        text: str,
        abort: threading.Event,
    ) -> list[tuple[Any, int]]:
        synth = getattr(voice_obj, "synthesize_stream_raw", None)
        if not callable(synth):
            synth = getattr(voice_obj, "synthesize", None)
        if not callable(synth):
            raise RuntimeError("piper voice exposes no supported synthesis API")
        produced = synth(text)
        np = self._numpy()
        chunks: list[tuple[Any, int]] = []
        for chunk in self._iter_chunks(produced):
            if abort.is_set():
                raise _PiperCancelled
            chunks.append(self._normalise_chunk(chunk, voice_obj, np))
        return chunks

    @staticmethod
    def _iter_chunks(produced: Any) -> Any:
        if produced is None:
            return
        single = isinstance(produced, (bytes, bytearray, memoryview, dict)) or (
            hasattr(produced, "dtype") and hasattr(produced, "shape")
        )
        if not single and isinstance(produced, tuple) and len(produced) == 2:
            single = _coerce_rate(produced[1]) is not None
        if not single:
            single = any(hasattr(produced, name) for name in _AUDIO_PAYLOAD_NAMES)
        if single:
            yield produced
            return
        try:
            iterator = iter(produced)
        except TypeError:
            yield produced
            return
        yield from iterator

    @staticmethod
    def _rate_from_container(container: Any) -> Optional[int]:
        if isinstance(container, dict):
            for name in _RATE_NAMES:
                rate = _coerce_rate(container.get(name))
                if rate is not None:
                    return rate
            return None
        if isinstance(container, tuple) and len(container) == 2:
            return _coerce_rate(container[1])
        for name in _RATE_NAMES:
            rate = _coerce_rate(getattr(container, name, None))
            if rate is not None:
                return rate
        return None

    @staticmethod
    def _voice_rate(voice_obj: Any) -> Optional[int]:
        for container in (voice_obj, getattr(voice_obj, "config", None)):
            if container is None:
                continue
            for name in _RATE_NAMES:
                rate = _coerce_rate(getattr(container, name, None))
                if rate is not None:
                    return rate
        return None

    @staticmethod
    def _payload_from_chunk(chunk: Any) -> Any:
        if isinstance(chunk, (bytes, bytearray, memoryview)):
            return chunk
        if isinstance(chunk, tuple) and len(chunk) == 2 and _coerce_rate(chunk[1]) is not None:
            return chunk[0]
        if isinstance(chunk, dict):
            for name in _AUDIO_PAYLOAD_NAMES:
                if name in chunk:
                    return chunk[name]
            return chunk
        if hasattr(chunk, "dtype") and hasattr(chunk, "shape"):
            return chunk
        for name in _AUDIO_PAYLOAD_NAMES:
            if hasattr(chunk, name):
                return getattr(chunk, name)
        return chunk

    def _normalise_chunk(self, chunk: Any, voice_obj: Any, np: Any) -> tuple[Any, int]:
        payload = self._payload_from_chunk(chunk)
        rate = self._rate_from_container(chunk)
        if rate is None:
            rate = self._voice_rate(voice_obj) or _DEFAULT_SAMPLE_RATE
        return self._coerce_samples(payload, np), rate

    @staticmethod
    def _coerce_samples(payload: Any, np: Any) -> Any:
        if isinstance(payload, (bytes, bytearray, memoryview)):
            raw = bytes(payload)
            if len(raw) % 2:
                raw = raw[:-1]
            if not raw:
                raise ValueError("piper emitted an empty PCM chunk")
            arr = np.frombuffer(raw, dtype=np.int16).astype(np.int16, copy=False)
        else:
            arr = np.asarray(payload)
        if arr.size == 0:
            raise ValueError("piper emitted an empty audio chunk")
        if arr.dtype.kind not in ("f", "i", "u"):
            raise TypeError("piper emitted non-numeric audio")
        if arr.dtype.kind == "f":
            arr = arr.astype(np.float32, copy=False)
        elif arr.dtype.itemsize <= 2:
            arr = arr.astype(np.int16, copy=False)
        else:
            info = np.iinfo(arr.dtype)
            scale = float(max(abs(info.min), int(info.max)))
            arr = (arr.astype(np.float32) / scale).astype(np.float32, copy=False)
        arr = np.squeeze(arr)
        if arr.ndim == 0:
            arr = arr.reshape(1)
        elif arr.ndim > 1:
            arr = arr.reshape(-1)
        return arr

    def _combine_chunks(self, chunks: list[tuple[Any, int]]) -> tuple[Any, int]:
        np = self._numpy()
        arrays = [arr for arr, _rate in chunks if getattr(arr, "size", 0)]
        if not arrays:
            raise ValueError("piper synthesis produced no audio")
        sample_rate = chunks[0][1] if chunks else _DEFAULT_SAMPLE_RATE
        has_float = any(arr.dtype.kind == "f" for arr in arrays)
        if has_float:
            converted = []
            for arr in arrays:
                if arr.dtype.kind == "f":
                    converted.append(arr.astype(np.float32, copy=False))
                else:
                    converted.append(arr.astype(np.float32) / 32768.0)
            samples = np.concatenate(converted).astype(np.float32, copy=False)
        else:
            samples = np.concatenate([arr.astype(np.int16, copy=False) for arr in arrays])
        return np.ascontiguousarray(samples), int(sample_rate)

    def _start_playback(
        self,
        sd: Any,
        samples: Any,
        sample_rate: int,
        generation: int,
        abort: threading.Event,
    ) -> bool:
        with self._state_lock:
            if self._shutdown or generation != self._generation or abort.is_set():
                return False
            device = self._output_device
            self._active_sd = sd
            try:
                from botex.voice.audio_devices import play_with_resample_fallback

                play_with_resample_fallback(
                    sd,
                    samples,
                    sample_rate,
                    device=device,
                )
            except Exception:
                if self._active_sd is sd:
                    self._active_sd = None
                raise
        try:
            duration_s = max(0.01, float(len(samples)) / float(sample_rate))
        except Exception:
            duration_s = 0.5
        monitor = threading.Thread(
            target=self._monitor_playback,
            args=(abort, sd, duration_s),
            name="botex-ears-piper-playback",
            daemon=True,
        )
        monitor.start()
        return True

    def _monitor_playback(self, abort: threading.Event, sd: Any, duration_s: float) -> None:
        abort.wait(timeout=duration_s)
        with self._state_lock:
            if self._active_abort is abort:
                self._active_abort = None
                if self._active_sd is sd:
                    self._active_sd = None

    def cancel(self) -> None:
        with self._state_lock:
            if self._shutdown:
                return
            self._generation += 1
            abort = self._active_abort
            sd = self._active_sd
        if abort is not None:
            abort.set()
        if sd is not None:
            self._stop_sounddevice(sd)

    def shutdown(self) -> None:
        with self._state_lock:
            if self._shutdown:
                return
            self._shutdown = True
            self._generation += 1
            abort = self._active_abort
            sd = self._active_sd
            threads = list(self._threads)
        if abort is not None:
            abort.set()
        if sd is not None:
            self._stop_sounddevice(sd)
        current = threading.current_thread()
        for worker in threads:
            if worker is not current:
                worker.join(timeout=0.75)


class HybridVoiceTTS:
    """TTS router: local Piper first, immediate Win32 SAPI5 fallback, circuit breaker."""

    def __init__(
        self,
        *,
        backend: str = "auto",
        voice: str = DEFAULT_PIPER_VOICE,
        model_path: Optional[str] = None,
        output_device: Optional[int | str] = None,
        piper_tts: Optional[Any] = None,
        sapi_tts: Optional[Any] = None,
        failure_threshold: int = 3,
        cooldown_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        enabled: bool = True,
    ) -> None:
        self._configured_backend = normalize_tts_backend(backend)
        self._voice = _sanitize_voice_name(voice)
        self._model_path = (
            str(Path(model_path).expanduser())
            if model_path
            else str(default_piper_model_path(self._voice))
        )
        self._output_device = output_device
        self._piper_tts = piper_tts
        if self._piper_tts is None and self._configured_backend != "sapi5":
            self._piper_tts = PiperVoiceTTS(
                voice=self._voice,
                model_path=self._model_path,
                output_device=output_device,
            )
        self._sapi_tts = sapi_tts
        self._failure_threshold = max(1, int(failure_threshold))
        self._cooldown_s = max(0.0, float(cooldown_s))
        self._clock = clock
        self._enabled = bool(enabled)
        self._shutdown = False
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._circuit_opened_at: Optional[float] = None
        self._last_error: Optional[str] = None

    def set_output_device(self, device: Optional[int | str]) -> None:
        """Delegate output selection to Piper when supported; SAPI5 uses Windows default."""
        self._output_device = device
        setter = getattr(self._piper_tts, "set_output_device", None)
        if callable(setter):
            setter(device)

    @property
    def configured_backend(self) -> str:
        return self._configured_backend

    @property
    def active_backend(self) -> str:
        if self._use_piper_route():
            return "piper"
        return "sapi5"

    @property
    def last_error(self) -> Optional[str]:
        with self._lock:
            return self._last_error

    @property
    def circuit_open(self) -> bool:
        return self._circuit_open_at(float(self._clock()))

    @property
    def voice_notice(self) -> str:
        speaker = self._piper_tts if self.active_backend == "piper" else self._sapi_tts
        return str(getattr(speaker, "voice_notice", "") or "")

    def _circuit_open_at(self, now: float) -> bool:
        with self._lock:
            opened_at = self._circuit_opened_at
        if opened_at is None:
            return False
        return (now - opened_at) < self._cooldown_s

    def _piper_available(self) -> bool:
        speaker = self._piper_tts
        if speaker is None:
            return False
        checker = getattr(speaker, "is_available", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:
                return False
        try:
            available = getattr(speaker, "available", True)
            return bool(available() if callable(available) else available)
        except Exception:
            return False

    def _use_piper_route(self) -> bool:
        if self._configured_backend == "sapi5":
            return False
        if not self._piper_available():
            return False
        return not self._circuit_open_at(float(self._clock()))

    def _get_sapi_tts(self) -> Any:
        if self._sapi_tts is not None:
            return self._sapi_tts
        with self._lock:
            if self._sapi_tts is None:
                self._sapi_tts = Win32SapiTTS(enabled=True)
            return self._sapi_tts

    def _record_piper_failure(self, exc: Any) -> None:
        now = float(self._clock())
        detail = sanitize_error_text(exc)
        if not detail:
            detail = "piper speech synthesis failed"
        with self._lock:
            self._consecutive_failures += 1
            self._last_error = detail
            if self._consecutive_failures >= self._failure_threshold:
                self._circuit_opened_at = now

    def _record_piper_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._circuit_opened_at = None
            self._last_error = None

    def _speak_sapi(self, text: str) -> None:
        try:
            self._get_sapi_tts().speak(text)
        except Exception as exc:
            detail = sanitize_error_text(exc)
            with self._lock:
                if self._last_error is None:
                    self._last_error = detail or "sapi5 speech synthesis failed"

    def speak(self, text: str) -> None:
        if not self._enabled or self._shutdown:
            return
        if self._use_piper_route() and self._piper_tts is not None:
            try:
                speak_sync = getattr(self._piper_tts, "speak_sync", None)
                if callable(speak_sync):
                    result = speak_sync(text)
                else:
                    result = self._piper_tts.speak(text)
            except Exception as exc:
                self._record_piper_failure(exc)
                self._speak_sapi(text)
                return
            if result is False:
                self._record_piper_failure(RuntimeError("piper speech synthesis returned False"))
                self._speak_sapi(text)
                return
            self._record_piper_success()
            return
        self._speak_sapi(text)

    def cancel(self) -> None:
        speakers = (self._piper_tts, self._sapi_tts)
        for speaker in speakers:
            cancel = getattr(speaker, "cancel", None)
            if not callable(cancel):
                continue
            try:
                cancel()
            except Exception:
                pass

    def shutdown(self) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
        speakers = (self._piper_tts, self._sapi_tts)
        for speaker in speakers:
            shutdown = getattr(speaker, "shutdown", None)
            if not callable(shutdown):
                continue
            try:
                shutdown()
            except Exception:
                pass

    def status_dict(self) -> dict[str, object]:
        with self._lock:
            failures = self._consecutive_failures
            last_error = self._last_error
        return {
            "configured_backend": self.configured_backend,
            "active_backend": self.active_backend,
            "piper_available": self._piper_available(),
            "circuit_open": self.circuit_open,
            "consecutive_failures": failures,
            "last_error": last_error,
            "privacy": "local_only",
        }


__all__ = [
    "DEFAULT_PIPER_VOICE",
    "VALID_TTS_BACKENDS",
    "HybridVoiceTTS",
    "PiperVoiceTTS",
    "default_piper_model_path",
    "normalize_tts_backend",
    "probe_piper_environment",
]
