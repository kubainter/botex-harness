"""Hermetic duplex voice primitives for `botex-ears` (Plan 073).

Provides thread-safe, dependency-free building blocks for:
- streaming LLM delta -> sentence chunking (`SentenceStreamBuffer`),
- cancellable queued TTS playback (`TTSQueuePlayer`),
- acoustic echo-loop prevention (`EchoGate`, `DuplexPolicy`),
- bounded multi-turn follow-up listening windows (`MultiTurnWindow`),
- pure-stdlib/NumPy RMS voice activity endpointing (`EnergyVAD`),
- explicit barge-in stop phrase detection (`is_barge_in_phrase`).
"""

from __future__ import annotations

import math
import os
import queue
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, List, Mapping, Optional, Sequence, Tuple

from botex.voice.types import TTSProtocol

_ABBREVIATIONS = frozenset(
    {
        "np",
        "tzn",
        "tj",
        "dr",
        "prof",
        "mgr",
        "inz",
        "inż",
        "itp",
        "itd",
        "ok",
        "godz",
        "ul",
        "nr",
        "vs",
        "eg",
        "ie",
        "mr",
        "mrs",
        "ms",
        "st",
        "pl",
        "al",
        "str",
        "pkt",
        "ust",
        "art",
        "poz",
    }
)

_BARGE_IN_PHRASES = frozenset(
    {
        "stop",
        "przestań",
        "przestan",
        "cicho",
        "cisza",
        "zatrzymaj",
        "zatrzymaj się",
        "zatrzymaj sie",
        "wystarczy",
        "dosyć",
        "dosyc",
        "anuluj",
        "cancel",
        "quiet",
        "shut up",
        "be quiet",
    }
)

_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})
_SENTENCE_BOUNDARY_RE = re.compile(r"([.!?]+)(?=\s|$)|(\n+)")
_WORD_PREFIX_RE = re.compile(r"([A-Za-zÀ-ÖØ-öø-ÿ0-9]+)$")
_NUMERIC_DOT_RE = re.compile(r"\d$")
_PUNCT_STRIP_RE = re.compile(r"[^\w\sąćęłńóśźżĄĆĘŁŃÓŚŹŻ]+")


def _parse_bool_env(environ: Mapping[str, str], key: str, default: bool) -> bool:
    raw = environ.get(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _TRUTHY_ENV


def _parse_float_env(
    environ: Mapping[str, str],
    key: str,
    default: float,
    low: float,
    high: float,
) -> float:
    raw = environ.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        return default
    if not math.isfinite(val):
        return default
    return max(low, min(high, val))


def _parse_int_env(
    environ: Mapping[str, str],
    key: str,
    default: int,
    low: int,
    high: int,
) -> int:
    raw = environ.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return max(low, min(high, val))


def is_barge_in_phrase(text: str) -> bool:
    """Return True when transcript is an explicit stop/barge-in command."""
    if not text or not text.strip():
        return False
    cleaned = _PUNCT_STRIP_RE.sub(" ", text.lower()).strip()
    cleaned = " ".join(cleaned.split())
    if cleaned.startswith("botex "):
        cleaned = cleaned[6:].strip()
    elif cleaned.startswith("boteks "):
        cleaned = cleaned[7:].strip()
    return cleaned in _BARGE_IN_PHRASES


@dataclass(frozen=True)
class DuplexPolicy:
    """Runtime safety and ergonomics policy for duplex voice UX.

    All hands-free / echo-gate-bypassing features default to OFF (opt-in) so
    PTT remains the safe baseline without TTS->STT acoustic feedback loops.
    """

    streaming_tts: bool = True
    multi_turn_enabled: bool = False
    multi_turn_window_s: float = 6.0
    max_auto_turns: int = 3
    headphone_mode: bool = False
    aec_verified: bool = False
    wake_word_enabled: bool = False
    wake_word_phrase: str = "BoteX"
    min_sentence_chars: int = 18
    max_sentence_chars: int = 240

    def __post_init__(self) -> None:
        window = max(3.0, min(12.0, float(self.multi_turn_window_s)))
        turns = max(1, min(10, int(self.max_auto_turns)))
        min_chars = max(4, min(120, int(self.min_sentence_chars)))
        max_chars = max(min_chars + 20, min(600, int(self.max_sentence_chars)))
        phrase = (self.wake_word_phrase or "BoteX").strip() or "BoteX"
        object.__setattr__(self, "multi_turn_window_s", window)
        object.__setattr__(self, "max_auto_turns", turns)
        object.__setattr__(self, "min_sentence_chars", min_chars)
        object.__setattr__(self, "max_sentence_chars", max_chars)
        object.__setattr__(self, "wake_word_phrase", phrase)

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "DuplexPolicy":
        env = os.environ if environ is None else environ
        return cls(
            streaming_tts=_parse_bool_env(env, "BOTEX_VOICE_STREAMING_TTS", True),
            multi_turn_enabled=_parse_bool_env(env, "BOTEX_VOICE_MULTI_TURN", False),
            multi_turn_window_s=_parse_float_env(
                env, "BOTEX_VOICE_MULTI_TURN_WINDOW_S", 6.0, 3.0, 12.0
            ),
            max_auto_turns=_parse_int_env(env, "BOTEX_VOICE_MAX_AUTO_TURNS", 3, 1, 10),
            headphone_mode=_parse_bool_env(env, "BOTEX_VOICE_HEADPHONE_MODE", False),
            aec_verified=_parse_bool_env(env, "BOTEX_VOICE_AEC_VERIFIED", False),
            wake_word_enabled=_parse_bool_env(env, "BOTEX_VOICE_WAKE_WORD", False),
            wake_word_phrase=(env.get("BOTEX_VOICE_WAKE_PHRASE") or "BoteX").strip() or "BoteX",
        )


class SentenceStreamBuffer:
    """Incrementally converts streamed LLM token deltas into speakable sentences."""

    def __init__(self, *, min_chars: int = 18, max_chars: int = 240) -> None:
        self._min_chars = max(4, int(min_chars))
        self._max_chars = max(self._min_chars + 20, int(max_chars))
        self._buf = ""

    @property
    def pending_text(self) -> str:
        return self._buf

    def reset(self) -> None:
        self._buf = ""

    def _is_false_boundary(self, text: str, end_idx: int, punct: str) -> bool:
        if punct != ".":
            return False
        before = text[: end_idx - 1]
        after = text[end_idx:]
        # Decimal / version numbers like 3.14 or v2.2
        if _NUMERIC_DOT_RE.search(before) and after and after[0].isdigit():
            return True
        m = _WORD_PREFIX_RE.search(before)
        if m:
            token = m.group(1).lower()
            if token in _ABBREVIATIONS:
                return True
            # Single-letter initials like "J. Kowalski"
            if len(token) == 1 and token.isalpha():
                return True
        return False

    def _split_oversized(self) -> List[str]:
        out: List[str] = []
        while len(self._buf) > self._max_chars:
            window = self._buf[: self._max_chars]
            cut = max(window.rfind(", "), window.rfind("; "), window.rfind(" "))
            if cut < self._min_chars:
                cut = self._max_chars
            chunk = self._buf[:cut].strip()
            if chunk:
                out.append(chunk)
            self._buf = self._buf[cut:].lstrip()
        return out

    def feed(self, delta: str) -> List[str]:
        if not delta:
            return []
        self._buf += delta
        emitted: List[str] = []

        while True:
            cut_pos: Optional[int] = None
            for match in _SENTENCE_BOUNDARY_RE.finditer(self._buf):
                punct = match.group(1)
                newline = match.group(2)
                end_idx = match.end()
                if newline is not None:
                    candidate = self._buf[: match.start()].strip()
                    if candidate:
                        cut_pos = end_idx
                        break
                    # Strip leading blank lines
                    self._buf = self._buf[end_idx:]
                    cut_pos = -1
                    break
                if punct is not None:
                    # Wait for following whitespace before deciding on "." at buffer tail
                    if end_idx == len(self._buf):
                        continue
                    if self._is_false_boundary(self._buf, end_idx, punct):
                        continue
                    candidate = self._buf[:end_idx].strip()
                    if len(candidate) >= self._min_chars:
                        cut_pos = end_idx
                        break

            if cut_pos == -1:
                continue
            if cut_pos is None:
                break
            chunk = self._buf[:cut_pos].strip()
            self._buf = self._buf[cut_pos:].lstrip()
            if chunk:
                emitted.append(chunk)

        if len(self._buf) > self._max_chars:
            emitted.extend(self._split_oversized())
        return emitted

    def flush(self) -> List[str]:
        tail = self._buf.strip()
        self._buf = ""
        if not tail:
            return []
        if len(tail) <= self._max_chars:
            return [tail]
        self._buf = tail
        out = self._split_oversized()
        rem = self._buf.strip()
        self._buf = ""
        if rem:
            out.append(rem)
        return out


class EchoGate:
    """Thread-safe acoustic echo-loop gate blocking mic capture during TTS playback."""

    def __init__(
        self,
        *,
        headphone_mode: bool = False,
        aec_verified: bool = False,
    ) -> None:
        self._lock = threading.Lock()
        self._speaking = False
        self._headphone_mode = bool(headphone_mode)
        self._aec_verified = bool(aec_verified)

    @property
    def is_speaking(self) -> bool:
        with self._lock:
            return self._speaking

    @property
    def headphone_mode(self) -> bool:
        with self._lock:
            return self._headphone_mode

    @property
    def aec_verified(self) -> bool:
        with self._lock:
            return self._aec_verified

    def set_speaking(self, active: bool) -> None:
        with self._lock:
            self._speaking = bool(active)

    def set_headphone_mode(self, enabled: bool) -> None:
        with self._lock:
            self._headphone_mode = bool(enabled)

    def set_aec_verified(self, verified: bool) -> None:
        with self._lock:
            self._aec_verified = bool(verified)

    def allow_mic_capture(self) -> bool:
        with self._lock:
            if not self._speaking:
                return True
            return self._headphone_mode or self._aec_verified

    def gate_reason(self) -> str:
        with self._lock:
            if not self._speaking:
                return "open"
            if self._headphone_mode:
                return "headphone_mode"
            if self._aec_verified:
                return "aec_verified"
            return "tts_playback_active"


class TTSQueuePlayer:
    """Sentence-chunked TTS playback queue with instant barge-in cancellation.

    Wraps any `TTSProtocol` backend (`PiperVoiceTTS`, `HybridVoiceTTS`,
    `Win32SapiTTS`) without modifying its wire contract.
    """

    def __init__(
        self,
        tts: TTSProtocol,
        *,
        echo_gate: Optional[EchoGate] = None,
        max_queue_size: int = 32,
        on_playback_start: Optional[Callable[[], None]] = None,
        on_playback_done: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self._tts = tts
        self._echo_gate = echo_gate
        self._max_queue_size = max(2, int(max_queue_size))
        self._on_playback_start = on_playback_start
        self._on_playback_done = on_playback_done

        self._lock = threading.Lock()
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._queue: "queue.Queue[Optional[Tuple[int, str]]]" = queue.Queue(
            maxsize=self._max_queue_size
        )
        self._generation = 0
        self._speaking = False
        self._stream_open_gen: Optional[int] = None
        self._closed = False
        self._worker = threading.Thread(
            target=self._worker_loop,
            name="botex-tts-queue",
            daemon=True,
        )
        self._worker.start()

    @property
    def is_speaking(self) -> bool:
        with self._lock:
            return self._speaking

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def pending_count(self) -> int:
        return self._queue.qsize()

    def _set_speaking_locked(self, active: bool) -> bool:
        changed = self._speaking != active
        self._speaking = active
        if active:
            self._idle_event.clear()
        else:
            self._idle_event.set()
        if self._echo_gate is not None:
            self._echo_gate.set_speaking(active)
        return changed

    def _drain_queue_nowait(self) -> int:
        drained = 0
        while True:
            try:
                self._queue.get_nowait()
                self._queue.task_done()
                drained += 1
            except queue.Empty:
                break
        return drained

    def _put_bounded(self, item: Tuple[int, str]) -> None:
        while True:
            try:
                self._queue.put_nowait(item)
                return
            except queue.Full:
                try:
                    self._queue.get_nowait()
                    self._queue.task_done()
                except queue.Empty:
                    return

    def start_stream(self) -> int:
        """Cancel any stale playback and open a fresh streaming generation."""
        self.cancel()
        with self._lock:
            self._generation += 1
            gen = self._generation
            self._stream_open_gen = gen
            return gen

    def enqueue(self, text: str, *, generation: Optional[int] = None) -> bool:
        cleaned = (text or "").strip()
        if not cleaned:
            return False
        notify_start = False
        with self._lock:
            if self._closed:
                return False
            if generation is not None and generation != self._generation:
                return False
            gen = self._generation
            if not self._speaking:
                notify_start = self._set_speaking_locked(True)
            self._put_bounded((gen, cleaned))
        if notify_start and self._on_playback_start is not None:
            try:
                self._on_playback_start()
            except Exception:
                pass
        return True

    def finish_stream(self, generation: int) -> None:
        notify_done = False
        with self._lock:
            if self._stream_open_gen == generation:
                self._stream_open_gen = None
                if self._speaking and self._queue.empty():
                    # Worker may still be speaking the current chunk; if not, mark idle.
                    pass
                elif not self._speaking:
                    self._idle_event.set()
            if (
                self._stream_open_gen is None
                and self._speaking
                and self._queue.empty()
                and not self._in_speak_call
            ):
                notify_done = self._set_speaking_locked(False)
        if notify_done and self._on_playback_done is not None:
            try:
                self._on_playback_done(False)
            except Exception:
                pass

    _in_speak_call: bool = False

    def speak(self, text: str) -> None:
        """TTSProtocol-compatible single-utterance speak (cancels prior speech)."""
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self.cancel()
        with self._lock:
            if self._closed:
                return
            self._generation += 1
            gen = self._generation
            self._stream_open_gen = None
            notify_start = self._set_speaking_locked(True)
            self._put_bounded((gen, cleaned))
        if notify_start and self._on_playback_start is not None:
            try:
                self._on_playback_start()
            except Exception:
                pass

    def cancel(self) -> None:
        """Immediately drain pending sentences and interrupt active TTS playback."""
        notify_done = False
        with self._lock:
            self._generation += 1
            self._stream_open_gen = None
            self._drain_queue_nowait()
            notify_done = self._set_speaking_locked(False)
        try:
            self._tts.cancel()
        except Exception:
            pass
        if notify_done and self._on_playback_done is not None:
            try:
                self._on_playback_done(True)
            except Exception:
                pass

    def wait_idle(self, timeout_s: float = 5.0) -> bool:
        return self._idle_event.wait(timeout=max(0.0, float(timeout_s)))

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._generation += 1
            self._stream_open_gen = None
            self._drain_queue_nowait()
            self._set_speaking_locked(False)
        try:
            self._tts.cancel()
        except Exception:
            pass
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            self._drain_queue_nowait()
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
        if self._worker.is_alive():
            self._worker.join(timeout=1.5)
        try:
            self._tts.shutdown()
        except Exception:
            pass

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                gen, sentence = item
                with self._lock:
                    if self._closed or gen != self._generation:
                        continue
                    self._in_speak_call = True
                try:
                    self._tts.speak(sentence)
                except Exception:
                    pass
                finally:
                    notify_done = False
                    with self._lock:
                        self._in_speak_call = False
                        if (
                            gen == self._generation
                            and self._queue.empty()
                            and self._stream_open_gen != gen
                            and self._speaking
                        ):
                            notify_done = self._set_speaking_locked(False)
                    if notify_done and self._on_playback_done is not None:
                        try:
                            self._on_playback_done(False)
                        except Exception:
                            pass
            finally:
                self._queue.task_done()


class MultiTurnWindow:
    """Bounded follow-up listening window opened after clean TTS completion."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        window_s: float = 6.0,
        max_auto_turns: int = 3,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._enabled = bool(enabled)
        self._window_s = max(3.0, min(12.0, float(window_s)))
        self._max_auto_turns = max(1, min(10, int(max_auto_turns)))
        self._clock = clock
        self._deadline_s: Optional[float] = None
        self._auto_turns_used = 0

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def window_s(self) -> float:
        return self._window_s

    @property
    def max_auto_turns(self) -> int:
        return self._max_auto_turns

    @property
    def auto_turns_used(self) -> int:
        with self._lock:
            return self._auto_turns_used

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._enabled = bool(enabled)
            if not self._enabled:
                self._deadline_s = None

    def open(self, now_s: Optional[float] = None) -> bool:
        now = self._clock() if now_s is None else float(now_s)
        with self._lock:
            if not self._enabled or self._auto_turns_used >= self._max_auto_turns:
                self._deadline_s = None
                return False
            self._deadline_s = now + self._window_s
            return True

    def is_open(self, now_s: Optional[float] = None) -> bool:
        now = self._clock() if now_s is None else float(now_s)
        with self._lock:
            if not self._enabled or self._deadline_s is None:
                return False
            if now >= self._deadline_s:
                self._deadline_s = None
                return False
            return True

    def remaining_s(self, now_s: Optional[float] = None) -> float:
        now = self._clock() if now_s is None else float(now_s)
        with self._lock:
            if not self._enabled or self._deadline_s is None:
                return 0.0
            rem = self._deadline_s - now
            if rem <= 0.0:
                self._deadline_s = None
                return 0.0
            return rem

    def consume_turn(self, now_s: Optional[float] = None) -> bool:
        now = self._clock() if now_s is None else float(now_s)
        with self._lock:
            if not self._enabled or self._deadline_s is None or now >= self._deadline_s:
                self._deadline_s = None
                return False
            if self._auto_turns_used >= self._max_auto_turns:
                self._deadline_s = None
                return False
            self._auto_turns_used += 1
            self._deadline_s = None
            return True

    def close(self, *, reset_turns: bool = False) -> None:
        with self._lock:
            self._deadline_s = None
            if reset_turns:
                self._auto_turns_used = 0

    def reset_session(self) -> None:
        self.close(reset_turns=True)


@dataclass(frozen=True)
class VADDecision:
    state: str  # "waiting" | "speaking" | "endpoint" | "no_speech_timeout" | "max_duration"
    rms: float
    speech_detected: bool
    speech_duration_s: float
    silence_duration_s: float
    total_duration_s: float


class EnergyVAD:
    """Lightweight RMS voice-activity endpointer with zero native dependencies."""

    def __init__(
        self,
        *,
        speech_threshold: float = 0.015,
        min_speech_s: float = 0.25,
        silence_hangover_s: float = 0.9,
        no_speech_timeout_s: float = 6.0,
        max_utterance_s: float = 12.0,
    ) -> None:
        self._speech_threshold = max(0.001, float(speech_threshold))
        self._min_speech_s = max(0.05, float(min_speech_s))
        self._silence_hangover_s = max(0.2, float(silence_hangover_s))
        self._no_speech_timeout_s = max(1.0, float(no_speech_timeout_s))
        self._max_utterance_s = max(2.0, float(max_utterance_s))
        self.reset()

    def reset(self) -> None:
        self._speech_detected = False
        self._speech_duration_s = 0.0
        self._silence_duration_s = 0.0
        self._total_duration_s = 0.0

    @staticmethod
    def compute_rms(samples: Sequence[float] | Any) -> float:
        if samples is None:
            return 0.0
        try:
            length = len(samples)
        except TypeError:
            return 0.0
        if length == 0:
            return 0.0
        # Fast path when NumPy array is passed
        if hasattr(samples, "dtype") and hasattr(samples, "mean"):
            try:
                val = float((samples.astype("float64") ** 2).mean() ** 0.5)
                return val if math.isfinite(val) else 0.0
            except Exception:
                pass
        acc = 0.0
        count = 0
        for s in samples:
            fv = float(s)
            if math.isfinite(fv):
                acc += fv * fv
                count += 1
        return math.sqrt(acc / count) if count else 0.0

    def feed_chunk(self, samples: Sequence[float] | Any, *, duration_s: float) -> VADDecision:
        dt = max(0.0, float(duration_s))
        rms = self.compute_rms(samples)
        self._total_duration_s += dt

        if rms >= self._speech_threshold:
            self._speech_detected = True
            self._speech_duration_s += dt
            self._silence_duration_s = 0.0
        elif self._speech_detected:
            self._silence_duration_s += dt

        if self._total_duration_s >= self._max_utterance_s:
            state = "max_duration"
        elif (
            self._speech_detected
            and self._speech_duration_s >= self._min_speech_s
            and self._silence_duration_s >= self._silence_hangover_s
        ):
            state = "endpoint"
        elif not self._speech_detected and self._total_duration_s >= self._no_speech_timeout_s:
            state = "no_speech_timeout"
        elif self._speech_detected:
            state = "speaking"
        else:
            state = "waiting"

        return VADDecision(
            state=state,
            rms=rms,
            speech_detected=self._speech_detected,
            speech_duration_s=self._speech_duration_s,
            silence_duration_s=self._silence_duration_s,
            total_duration_s=self._total_duration_s,
        )


__all__ = [
    "DuplexPolicy",
    "EchoGate",
    "EnergyVAD",
    "MultiTurnWindow",
    "SentenceStreamBuffer",
    "TTSQueuePlayer",
    "VADDecision",
    "is_barge_in_phrase",
]
