"""Windows 11 voice assistant package (`botex-ears`, ADR-SWARM-02 Phase 3.0).

Voice dependencies (`faster-whisper`, `sounddevice`, `numpy`) are optional extras
(`pip install -e .[voice]`) and are never imported eagerly so core CLI/server/tests
remain dependency-free on all platforms.
"""

from __future__ import annotations

import importlib.util
import sys
from typing import Dict, List

VOICE_INSTALL_HINT = "pip install -e .[voice]"
VOICE_REQUIRED_MODULES = ("faster_whisper", "sounddevice", "numpy")


class VoiceEnvironmentError(RuntimeError):
    """Raised when `botex ears` runs on an unsupported OS or without voice extras."""


def check_voice_environment(*, require_win32: bool = True) -> Dict[str, object]:
    """Probe platform and optional voice extras without importing heavy backends."""
    platform_ok = (sys.platform == "win32") if require_win32 else True
    missing: List[str] = [
        mod for mod in VOICE_REQUIRED_MODULES if importlib.util.find_spec(mod) is None
    ]
    ok = platform_ok and not missing
    reasons: List[str] = []
    if not platform_ok:
        reasons.append(f"botex-ears requires Windows 11 (current platform: {sys.platform})")
    if missing:
        reasons.append(
            f"missing optional voice dependencies: {', '.join(missing)} "
            f"(install with `{VOICE_INSTALL_HINT}`)"
        )
    return {
        "ok": ok,
        "platform": sys.platform,
        "platform_ok": platform_ok,
        "missing_modules": missing,
        "install_hint": VOICE_INSTALL_HINT,
        "reason": "; ".join(reasons),
    }


def require_voice_environment(*, require_win32: bool = True) -> None:
    """Fail closed with an actionable hint when platform or voice extras are missing."""
    probe = check_voice_environment(require_win32=require_win32)
    if not probe["ok"]:
        raise VoiceEnvironmentError(str(probe["reason"]))


__all__ = [
    "VOICE_INSTALL_HINT",
    "VOICE_REQUIRED_MODULES",
    "VoiceEnvironmentError",
    "check_voice_environment",
    "require_voice_environment",
]
