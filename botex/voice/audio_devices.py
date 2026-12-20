"""In-memory local audio device discovery and resolution for BoteX Ears.

Windows exposes the same physical microphone/speaker multiple times across
MME, DirectSound, and WASAPI (plus virtual SteelSeries Sonar endpoints). We
deduplicate cleaned names preferring WASAPI, and persist identity as
``<hostapi>|<cleaned-device-name>`` rather than volatile integer indices.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")
_VALID_DIRECTIONS = {"input": "input", "output": "output"}
_DEFAULT_TOKENS = frozenset({"", "default", "system", "auto"})

# Lower rank is preferred when collapsing identical device names across APIs.
_HOSTAPI_RANK_ORDER: tuple[tuple[str, int], ...] = (
    ("wasapi", 0),
    ("directsound", 1),
    ("mme", 2),
)


def normalize_direction(direction: str) -> str:
    """Validate audio direction against the static allowlist."""
    key = _VALID_DIRECTIONS.get(str(direction or "").strip().lower())
    if key is None:
        raise ValueError(f"Unsupported audio direction: {direction!r}")
    return key


def clean_device_text(raw: Any, *, max_len: int = 0) -> str:
    """Strip embedded NUL/control characters and collapse whitespace."""
    text = _CONTROL_CHARS_RE.sub(" ", str(raw if raw is not None else ""))
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if max_len > 0 and len(text) > max_len:
        if max_len <= 1:
            return text[:max_len]
        return text[: max_len - 1].rstrip() + "\u2026"
    return text


def format_selection_key(hostapi: str, name: str) -> str:
    clean_host = clean_device_text(hostapi)
    clean_name = clean_device_text(name)
    return f"{clean_host}|{clean_name}" if clean_host else clean_name


def _hostapi_rank(hostapi: str) -> int:
    lowered = clean_device_text(hostapi).lower()
    for token, rank in _HOSTAPI_RANK_ORDER:
        if token in lowered:
            return rank
    return 3


def is_default_selection(selection: Any) -> bool:
    if selection is None:
        return True
    if isinstance(selection, bool):
        return True
    if isinstance(selection, int):
        return False
    return clean_device_text(selection).lower() in _DEFAULT_TOKENS


def _default_index(sd: Any, direction: str) -> Optional[int]:
    try:
        default_pair = getattr(getattr(sd, "default", None), "device", None)
    except Exception:
        return None
    if default_pair is None:
        return None
    slot = 0 if direction == "input" else 1
    try:
        if isinstance(default_pair, (tuple, list)):
            value = default_pair[slot] if slot < len(default_pair) else None
        else:
            value = default_pair[slot]
    except Exception:
        return None
    if value is None or isinstance(value, bool):
        return None
    try:
        idx = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return idx if idx >= 0 else None


@dataclass(frozen=True)
class AudioDeviceInfo:
    index: int
    name: str
    hostapi: str
    max_input_channels: int
    max_output_channels: int
    is_default_input: bool = False
    is_default_output: bool = False

    @property
    def selection_key(self) -> str:
        return format_selection_key(self.hostapi, self.name)

    def matches_selection(self, selection: Any) -> bool:
        if is_default_selection(selection):
            return False
        if isinstance(selection, int) and not isinstance(selection, bool):
            return self.index == selection
        target = clean_device_text(selection).lower()
        if not target:
            return False
        if target == self.selection_key.lower():
            return True
        return target == self.name.lower()


def _import_sounddevice(sounddevice_module: Any) -> Any:
    if sounddevice_module is not None:
        return sounddevice_module
    import sounddevice as sd

    return sd


def _read_raw_devices(
    direction: str,
    sounddevice_module: Any = None,
) -> list[AudioDeviceInfo]:
    dir_key = normalize_direction(direction)
    sd = _import_sounddevice(sounddevice_module)
    raw_devices = list(sd.query_devices() or [])
    try:
        raw_hostapis = list(sd.query_hostapis() or [])
    except Exception:
        raw_hostapis = []

    hostapi_names: dict[int, str] = {}
    for pos, api in enumerate(raw_hostapis):
        api_name = api.get("name", "") if isinstance(api, dict) else getattr(api, "name", "")
        hostapi_names[pos] = clean_device_text(api_name)

    default_in = _default_index(sd, "input")
    default_out = _default_index(sd, "output")

    items: list[AudioDeviceInfo] = []
    for pos, entry in enumerate(raw_devices):
        if isinstance(entry, dict):
            raw_idx = entry.get("index", pos)
            raw_name = entry.get("name", "")
            raw_hostapi = entry.get("hostapi", -1)
            max_in = int(entry.get("max_input_channels", 0) or 0)
            max_out = int(entry.get("max_output_channels", 0) or 0)
        else:
            raw_idx = getattr(entry, "index", pos)
            raw_name = getattr(entry, "name", "")
            raw_hostapi = getattr(entry, "hostapi", -1)
            max_in = int(getattr(entry, "max_input_channels", 0) or 0)
            max_out = int(getattr(entry, "max_output_channels", 0) or 0)

        if isinstance(raw_idx, bool):
            continue
        try:
            idx = int(raw_idx)
        except (TypeError, ValueError, OverflowError):
            continue
        if idx < 0:
            continue

        if dir_key == "input" and max_in <= 0:
            continue
        if dir_key == "output" and max_out <= 0:
            continue

        name = clean_device_text(raw_name)
        if not name:
            continue

        if isinstance(raw_hostapi, int) and not isinstance(raw_hostapi, bool):
            hostapi = hostapi_names.get(raw_hostapi, "")
        else:
            hostapi = clean_device_text(raw_hostapi)

        items.append(
            AudioDeviceInfo(
                index=idx,
                name=name,
                hostapi=hostapi,
                max_input_channels=max_in,
                max_output_channels=max_out,
                is_default_input=(default_in is not None and idx == default_in),
                is_default_output=(default_out is not None and idx == default_out),
            )
        )
    return items


def _is_wdm_ks(hostapi: str) -> bool:
    return "wdm-ks" in clean_device_text(hostapi).lower()


def _is_mapper_alias(name: str) -> bool:
    lowered = clean_device_text(name).lower()
    return any(
        token in lowered
        for token in (
            "microsoft sound mapper",
            "mapowanie dźwięku microsoft",
            "primary sound driver",
            "primary sound capture driver",
            "podstawowy sterownik dźwięku",
            "podstawowy sterownik przechwytywania dźwięku",
        )
    )


def _merge_device_info(a: AudioDeviceInfo, b: AudioDeviceInfo) -> AudioDeviceInfo:
    merged_def_in = a.is_default_input or b.is_default_input
    merged_def_out = a.is_default_output or b.is_default_output
    winner = b if _hostapi_rank(b.hostapi) < _hostapi_rank(a.hostapi) else a
    return AudioDeviceInfo(
        index=winner.index,
        name=winner.name,
        hostapi=winner.hostapi,
        max_input_channels=winner.max_input_channels,
        max_output_channels=winner.max_output_channels,
        is_default_input=merged_def_in,
        is_default_output=merged_def_out,
    )


def query_audio_devices(
    direction: str,
    sounddevice_module: Any = None,
) -> list[AudioDeviceInfo]:
    """Return deduplicated input or output devices, preferring WASAPI copies.

    On Windows, WDM-KS exposes raw kernel-streaming endpoints and MME truncates
    device names at 31 characters. When higher-level APIs are present we drop
    WDM-KS/mapper aliases and fold truncated MME names onto matching WASAPI entries
    while propagating default-device flags.
    """
    raw_items = _read_raw_devices(direction, sounddevice_module=sounddevice_module)
    has_non_wdm = any(not _is_wdm_ks(item.hostapi) for item in raw_items)
    if has_non_wdm:
        raw_items = [item for item in raw_items if not _is_wdm_ks(item.hostapi)]

    has_wasapi = any(_hostapi_rank(item.hostapi) == 0 for item in raw_items)
    if has_wasapi:
        raw_items = [item for item in raw_items if not _is_mapper_alias(item.name)]

    by_name: dict[str, AudioDeviceInfo] = {}
    for item in raw_items:
        norm_name = item.name.lower()
        existing = by_name.get(norm_name)
        if existing is None:
            by_name[norm_name] = item
        else:
            by_name[norm_name] = _merge_device_info(existing, item)

    # Fold MME 31-char truncated names onto longer WASAPI entries when unique/unambiguous.
    if has_wasapi:
        wasapi_keys = [k for k, v in by_name.items() if _hostapi_rank(v.hostapi) == 0]
        folded_keys: list[str] = []
        for key, item in list(by_name.items()):
            if _hostapi_rank(item.hostapi) == 0:
                continue
            matches = [wk for wk in wasapi_keys if wk.startswith(key) and len(key) >= 12]
            if len(matches) == 1:
                target_key = matches[0]
                by_name[target_key] = _merge_device_info(by_name[target_key], item)
                folded_keys.append(key)
        for key in folded_keys:
            by_name.pop(key, None)

    devices = list(by_name.values())
    devices.sort(key=lambda d: (_hostapi_rank(d.hostapi), d.name.lower(), d.index))
    return devices


def resolve_audio_device(
    selection: Any,
    direction: str,
    *,
    sounddevice_module: Any = None,
) -> Optional[int]:
    """Resolve a persisted key, name, or live index to a PortAudio device index.

    Returns ``None`` for system default or when the configured device is absent.
    """
    dir_key = normalize_direction(direction)
    if is_default_selection(selection):
        return None

    raw_items = _read_raw_devices(dir_key, sounddevice_module=sounddevice_module)
    if not raw_items:
        return None

    # Accept an integer index only if it is valid for the requested direction now.
    if isinstance(selection, int) and not isinstance(selection, bool):
        for item in raw_items:
            if item.index == selection:
                return item.index
        return None

    target = clean_device_text(selection)
    if not target:
        return None
    target_lower = target.lower()

    # Exact hostapi|name match.
    for item in sorted(raw_items, key=lambda d: (_hostapi_rank(d.hostapi), d.index)):
        if item.selection_key.lower() == target_lower:
            return item.index

    # Exact cleaned name match (prefer WASAPI). If the target carried a hostapi prefix
    # that disappeared, match against the name portion as well.
    name_target = target.split("|", 1)[1].strip() if "|" in target else target
    name_lower = name_target.lower()
    if name_lower:
        exact_name_matches = [item for item in raw_items if item.name.lower() == name_lower]
        if exact_name_matches:
            exact_name_matches.sort(key=lambda d: (_hostapi_rank(d.hostapi), d.index))
            return exact_name_matches[0].index

        # Careful partial-name fallback (prefer WASAPI, then shorter exactness).
        partial_matches = [item for item in raw_items if name_lower in item.name.lower()]
        if partial_matches:
            partial_matches.sort(key=lambda d: (_hostapi_rank(d.hostapi), len(d.name), d.index))
            return partial_matches[0].index

    return None


def device_label_for_selection(selection: Any, *, max_len: int = 28) -> str:
    """Short display label derived from a selection key without querying hardware."""
    if is_default_selection(selection):
        return "System default"
    raw = clean_device_text(selection)
    if "|" in raw:
        raw = raw.split("|", 1)[1].strip() or raw
    return clean_device_text(raw, max_len=max_len) or "System default"


def get_device_default_samplerate(sd: Any, device: Optional[int | str]) -> Optional[int]:
    """Query a PortAudio device's native default sample rate when available."""
    if device is None:
        return None
    try:
        info = sd.query_devices(device)
    except Exception:
        return None
    raw_rate = (
        info.get("default_samplerate")
        if isinstance(info, dict)
        else getattr(info, "default_samplerate", None)
    )
    if raw_rate is None or isinstance(raw_rate, bool):
        return None
    try:
        rate = int(round(float(raw_rate)))
    except (TypeError, ValueError, OverflowError):
        return None
    return rate if 8000 <= rate <= 384000 else None


def get_device_max_output_channels(sd: Any, device: Optional[int | str]) -> Optional[int]:
    """Query a PortAudio device's output channel count when available."""
    if device is None:
        return None
    try:
        info = sd.query_devices(device)
    except Exception:
        return None
    raw_ch = (
        info.get("max_output_channels")
        if isinstance(info, dict)
        else getattr(info, "max_output_channels", None)
    )
    if raw_ch is None or isinstance(raw_ch, bool):
        return None
    try:
        channels = int(raw_ch)
    except (TypeError, ValueError, OverflowError):
        return None
    return channels if 1 <= channels <= 32 else None


def _is_sample_rate_error(exc: BaseException) -> bool:
    msg = str(exc or "").lower()
    return "invalid sample rate" in msg or "-9997" in msg or "sample rate" in msg


def _is_channel_error(exc: BaseException) -> bool:
    msg = str(exc or "").lower()
    return "invalid number of channels" in msg or "-9998" in msg


def _upmix_mono_to_channels(samples: list[float], channels: int) -> list[list[float]]:
    """Duplicate mono samples onto L/R front channels and zero remaining surround lanes."""
    ch = max(1, int(channels))
    if ch == 1:
        return [[float(x)] for x in samples]
    zeros = [0.0] * max(0, ch - 2)
    return [[float(x), float(x), *zeros] for x in samples]


def resample_mono_pcm(samples: Any, src_rate_hz: int, dst_rate_hz: int) -> list[float]:
    """Linearly resample mono PCM samples without requiring numpy (CI-safe)."""
    src = int(src_rate_hz)
    dst = int(dst_rate_hz)
    data = samples.tolist() if hasattr(samples, "tolist") else list(samples or [])
    n_in = len(data)
    if n_in == 0 or src <= 0 or dst <= 0:
        return []
    if src == dst:
        return [float(x) for x in data]
    n_out = max(1, int(round(n_in * (float(dst) / float(src)))))
    if n_in == 1:
        val = float(data[0])
        return [val] * n_out
    scale = float(n_in - 1) / float(max(1, n_out - 1)) if n_out > 1 else 0.0
    out: list[float] = []
    for i in range(n_out):
        pos = i * scale
        lo = int(pos)
        hi = min(lo + 1, n_in - 1)
        frac = pos - lo
        val = float(data[lo]) * (1.0 - frac) + float(data[hi]) * frac
        out.append(val)
    return out


def open_input_stream_with_fallback(
    sd: Any,
    *,
    device: Optional[int | str],
    preferred_rate_hz: int,
    channels: int,
    callback: Any,
) -> tuple[Any, int]:
    """Open `sd.InputStream`, retrying at device native rate on WASAPI `-9997`."""
    try:
        stream = sd.InputStream(
            samplerate=preferred_rate_hz,
            channels=channels,
            dtype="float32",
            device=device,
            callback=callback,
        )
        return stream, int(preferred_rate_hz)
    except Exception as exc:
        native_rate = get_device_default_samplerate(sd, device)
        if (
            device is None
            or not _is_sample_rate_error(exc)
            or native_rate is None
            or native_rate == int(preferred_rate_hz)
        ):
            raise
        stream = sd.InputStream(
            samplerate=native_rate,
            channels=channels,
            dtype="float32",
            device=device,
            callback=callback,
        )
        return stream, native_rate


def play_with_resample_fallback(
    sd: Any,
    samples: Any,
    sample_rate_hz: int,
    *,
    device: Optional[int | str] = None,
    blocking: Optional[bool] = None,
) -> int:
    """Call `sd.play`, adapting rate (`-9997`) and channel count (`-9998`) for WASAPI."""
    kwargs: dict[str, Any] = {}
    if blocking is not None:
        kwargs["blocking"] = blocking
    if device is not None:
        kwargs["device"] = device
    try:
        if kwargs:
            sd.play(samples, sample_rate_hz, **kwargs)
        else:
            sd.play(samples, sample_rate_hz)
        return int(sample_rate_hz)
    except Exception as exc:
        if device is None or not (_is_sample_rate_error(exc) or _is_channel_error(exc)):
            raise
        native_rate = get_device_default_samplerate(sd, device)
        target_rate = native_rate if native_rate is not None else int(sample_rate_hz)
        target_channels = (
            get_device_max_output_channels(sd, device) if _is_channel_error(exc) else 1
        )
        if target_channels is None:
            target_channels = 1
        if target_rate == int(sample_rate_hz) and target_channels <= 1:
            raise
        adapted_list = resample_mono_pcm(samples, sample_rate_hz, target_rate)
        payload: Any = (
            _upmix_mono_to_channels(adapted_list, target_channels)
            if target_channels > 1
            else adapted_list
        )
        try:
            import numpy as np

            payload = np.asarray(payload, dtype=np.float32)
        except Exception:
            pass
        try:
            sd.play(payload, target_rate, **kwargs)
            return target_rate
        except Exception as retry_exc:
            # Some spatial devices (e.g. SteelSeries Sonar 8ch 96kHz) raise -9998 first
            # and then -9997 when retried at the original sample rate, or vice versa.
            if not _is_channel_error(retry_exc):
                raise
            retry_ch = get_device_max_output_channels(sd, device)
            if retry_ch is None or retry_ch <= 1 or retry_ch == target_channels:
                raise
            payload_ch: Any = _upmix_mono_to_channels(adapted_list, retry_ch)
            try:
                import numpy as np

                payload_ch = np.asarray(payload_ch, dtype=np.float32)
            except Exception:
                pass
            sd.play(payload_ch, target_rate, **kwargs)
            return target_rate


__all__ = [
    "AudioDeviceInfo",
    "clean_device_text",
    "device_label_for_selection",
    "format_selection_key",
    "get_device_default_samplerate",
    "get_device_max_output_channels",
    "is_default_selection",
    "normalize_direction",
    "open_input_stream_with_fallback",
    "play_with_resample_fallback",
    "query_audio_devices",
    "resample_mono_pcm",
    "resolve_audio_device",
]
