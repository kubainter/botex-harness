"""Packaging & optional-extra isolation tests for `botex-ears` (Plan 039 Stage 3)."""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_voice_dependencies_isolated_to_optional_extra() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    base_deps = [d.lower() for d in project.get("dependencies", [])]
    voice_deps = [d.lower() for d in project.get("optional-dependencies", {}).get("voice", [])]

    assert any(d.startswith("faster-whisper") for d in voice_deps)
    assert any(d.startswith("sounddevice") for d in voice_deps)
    assert any(d.startswith("numpy") for d in voice_deps)
    assert any(d.startswith("piper-tts") for d in voice_deps)

    for forbidden in ("faster-whisper", "sounddevice", "numpy", "silero-vad", "piper-tts", "torch"):
        assert not any(d.startswith(forbidden) for d in base_deps), (
            f"{forbidden} must not leak into base dependencies"
        )
        assert not any(d.startswith(forbidden) for d in voice_deps) or forbidden in (
            "faster-whisper",
            "sounddevice",
            "numpy",
            "piper-tts",
        )


def test_botex_voice_included_in_setuptools_packages() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    packages = pyproject["tool"]["setuptools"]["packages"]
    assert "botex.voice" in packages


def test_requirements_txt_has_no_voice_extras() -> None:
    req_text = (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    for forbidden in ("faster-whisper", "sounddevice", "silero-vad", "piper-tts"):
        assert forbidden not in req_text
