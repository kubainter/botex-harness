"""CPU `faster-whisper` STT adapter with hallucination gates (`botex-ears`).

First-run model note:
`faster-whisper` downloads the selected CTranslate2 model (~460 MB for `small`)
from Hugging Face on first run into the local HF cache. If the host is offline
without a cached model, `WhisperSTT.transcribe()` raises `STTModelUnavailableError`
with an explicit offline/download recovery hint.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence

from botex.edge.adapters import SUPPORTED_HARNESSES
from botex.voice.capture import SAMPLE_RATE_HZ
from botex.voice.types import STTResult

_ALLOWED_MODEL_SIZES = {
    "tiny": "tiny",
    "base": "base",
    "small": "small",
}

DEFAULT_NO_SPEECH_MAX = 0.6
DEFAULT_AVG_LOGPROB_MIN = -1.0
DEFAULT_COMPRESSION_RATIO_MAX = 2.4
_MAX_INITIAL_PROMPT_CHARS = 320
_SAFE_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,47}$")


class STTModelUnavailableError(RuntimeError):
    """Raised when `faster-whisper` cannot load or download the configured model."""


@dataclass(frozen=True)
class STTConfig:
    model_size: str = "small"
    compute_type: str = "int8"
    device: str = "cpu"
    vad_filter: bool = True
    beam_size: int = 1
    condition_on_previous_text: bool = False
    without_timestamps: bool = True
    cpu_threads: int = 0
    language: Optional[str] = None
    no_speech_prob_max: float = DEFAULT_NO_SPEECH_MAX
    avg_logprob_min: float = DEFAULT_AVG_LOGPROB_MIN
    compression_ratio_max: float = DEFAULT_COMPRESSION_RATIO_MAX

    def normalized_model_size(self) -> str:
        key = str(self.model_size or "small").strip().lower()
        return _ALLOWED_MODEL_SIZES.get(key, "small")


def build_initial_prompt(bot_slugs: Iterable[str] = ()) -> str:
    """Build Whisper vocabulary-bias prompt from `SUPPORTED_HARNESSES` + `bots_registry` slugs.

    Used strictly for STT recognition accuracy (vocabulary bias); never treated as
    an execution target.
    """
    tokens: list[str] = sorted(SUPPORTED_HARNESSES)
    seen = set(tokens)
    for raw in bot_slugs:
        slug = str(raw or "").strip()
        if not slug or slug in seen or not _SAFE_SLUG_RE.match(slug):
            continue
        seen.add(slug)
        tokens.append(slug)
    prompt = "BoteX swarm commands: " + ", ".join(tokens)
    if len(prompt) > _MAX_INITIAL_PROMPT_CHARS:
        prompt = prompt[:_MAX_INITIAL_PROMPT_CHARS].rstrip(", ")
    return prompt


def evaluate_hallucination_gates(
    *,
    text: str,
    no_speech_prob: float,
    avg_logprob: float,
    compression_ratio: float,
    config: STTConfig,
) -> Optional[str]:
    """Return a static rejection reason if Whisper output trips hallucination gates."""
    if not str(text or "").strip():
        return "empty_transcript"
    if no_speech_prob > config.no_speech_prob_max:
        return "no_speech_prob"
    if avg_logprob < config.avg_logprob_min:
        return "low_logprob"
    if compression_ratio > config.compression_ratio_max:
        return "high_compression_ratio"
    return None


class WhisperSTT:
    """Lazy CPU `faster-whisper` transcriber with strict hallucination filtering."""

    def __init__(
        self,
        config: Optional[STTConfig] = None,
        *,
        model: Any = None,
        bot_slugs: Sequence[str] = (),
    ) -> None:
        self.config = config or STTConfig()
        self._model = model
        self._bot_slugs = tuple(bot_slugs)

    def set_bot_slugs(self, bot_slugs: Iterable[str]) -> None:
        self._bot_slugs = tuple(bot_slugs)

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        model_size = self.config.normalized_model_size()
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise STTModelUnavailableError(
                "faster-whisper is not installed (run `pip install -e .[voice]`)"
            ) from exc
        try:
            self._model = WhisperModel(
                model_size,
                device=self.config.device,
                compute_type=self.config.compute_type,
                cpu_threads=max(0, int(self.config.cpu_threads)),
            )
        except Exception as exc:
            raise STTModelUnavailableError(
                f"Failed to load faster-whisper model '{model_size}' "
                f"(first run downloads ~460 MB from Hugging Face; check network/cache): "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        return self._model

    def transcribe(
        self,
        samples: Any,
        *,
        sample_rate_hz: int = SAMPLE_RATE_HZ,
        bot_slugs: Optional[Iterable[str]] = None,
    ) -> STTResult:
        """Transcribe float32 mono samples in RAM and apply hallucination gates."""
        if sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz must be positive")
        n_samples = len(samples) if samples is not None else 0
        duration_s = n_samples / float(sample_rate_hz)
        if n_samples == 0:
            return STTResult(
                text="",
                language=self.config.language or "pl",
                duration_s=0.0,
                confidence=0.0,
                rejected_reason="empty_audio",
            )

        audio_input = samples
        if isinstance(samples, (list, tuple)):
            try:
                import numpy as np

                audio_input = np.asarray(samples, dtype=np.float32)
            except ImportError:
                audio_input = samples

        model = self._ensure_model()
        slugs = self._bot_slugs if bot_slugs is None else tuple(bot_slugs)
        initial_prompt = build_initial_prompt(slugs)

        segments_iter, info = model.transcribe(
            audio_input,
            language=self.config.language,
            beam_size=max(1, int(self.config.beam_size)),
            vad_filter=bool(self.config.vad_filter),
            condition_on_previous_text=bool(self.config.condition_on_previous_text),
            without_timestamps=bool(self.config.without_timestamps),
            initial_prompt=initial_prompt,
        )
        segments = list(segments_iter)
        detected_lang = str(getattr(info, "language", "") or self.config.language or "pl")

        if not segments:
            return STTResult(
                text="",
                language=detected_lang,
                duration_s=duration_s,
                confidence=0.0,
                no_speech_prob=1.0,
                avg_logprob=-10.0,
                compression_ratio=0.0,
                rejected_reason="empty_transcript",
            )

        texts: list[str] = []
        no_speech_vals: list[float] = []
        logprob_vals: list[float] = []
        comp_vals: list[float] = []
        for seg in segments:
            seg_text = str(getattr(seg, "text", "") or "").strip()
            if seg_text:
                texts.append(seg_text)
            no_speech_vals.append(float(getattr(seg, "no_speech_prob", 0.0)))
            logprob_vals.append(float(getattr(seg, "avg_logprob", 0.0)))
            comp_vals.append(float(getattr(seg, "compression_ratio", 1.0)))

        joined = " ".join(texts).strip()
        max_no_speech = max(no_speech_vals) if no_speech_vals else 1.0
        avg_logprob = sum(logprob_vals) / len(logprob_vals) if logprob_vals else -10.0
        max_comp = max(comp_vals) if comp_vals else 0.0

        rejected = evaluate_hallucination_gates(
            text=joined,
            no_speech_prob=max_no_speech,
            avg_logprob=avg_logprob,
            compression_ratio=max_comp,
            config=self.config,
        )
        confidence = max(0.0, min(1.0, math.exp(avg_logprob))) if rejected is None else 0.0
        return STTResult(
            text="" if rejected is not None else joined,
            language=detected_lang,
            duration_s=duration_s,
            confidence=confidence,
            avg_logprob=avg_logprob,
            no_speech_prob=max_no_speech,
            compression_ratio=max_comp,
            rejected_reason=rejected,
        )


__all__ = [
    "DEFAULT_AVG_LOGPROB_MIN",
    "DEFAULT_COMPRESSION_RATIO_MAX",
    "DEFAULT_NO_SPEECH_MAX",
    "STTConfig",
    "STTModelUnavailableError",
    "WhisperSTT",
    "build_initial_prompt",
    "evaluate_hallucination_gates",
]
