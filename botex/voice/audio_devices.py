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


def query_audio_devices(
    direction: str,
    sounddevice_module: Any = None,
) -> list[AudioDeviceInfo]:
    """Return deduplicated input or output devices, preferring WASAPI copies."""
    raw_items = _read_raw_devices(direction, sounddevice_module=sounddevice_module)
    by_name: dict[str, AudioDeviceInfo] = {}
    for item in raw_items:
        norm_name = item.name.lower()
        existing = by_name.get(norm_name)
        if existing is None:
            by_name[norm_name] = item
            continue
        merged_def_in = existing.is_default_input or item.is_default_input
        merged_def_out = existing.is_default_output or item.is_default_output
        # Pick lower hostapi rank (WASAPI < DirectSound < MME < other); keep earlier on tie.
        if _hostapi_rank(item.hostapi) < _hostapi_rank(existing.hostapi):
            winner = item
        else:
            winner = existing
        by_name[norm_name] = AudioDeviceInfo(
            index=winner.index,
            name=winner.name,
            hostapi=winner.hostapi,
            max_input_channels=winner.max_input_channels,
            max_output_channels=winner.max_output_channels,
            is_default_input=merged_def_in,
            is_default_output=merged_def_out,
        )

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


__all__ = [
    "AudioDeviceInfo",
    "clean_device_text",
    "device_label_for_selection",
    "format_selection_key",
    "is_default_selection",
    "normalize_direction",
    "query_audio_devices",
    "resolve_audio_device",
]
