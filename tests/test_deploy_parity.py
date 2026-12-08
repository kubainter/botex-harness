# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""
BoteX Deploy Provisioning Parity Test Suite
===========================================
Enforces 1:1 parity between deploy/oracle-vps/models-preset.ini and
deploy/oracle-vps/install.sh so fresh `--with-bielik` installs provision
every GGUF referenced by the llama.cpp router preset without downloading
dead/unreferenced model files.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import List, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
MODELS_PRESET = REPO_ROOT / "deploy" / "oracle-vps" / "models-preset.ini"
INSTALL_SH = REPO_ROOT / "deploy" / "oracle-vps" / "install.sh"

_PROVISIONED_GGUF_RE = re.compile(r"\$BIELIK_DIR/models/([A-Za-z0-9][A-Za-z0-9._-]*\.gguf)")


def _parse_preset_models() -> List[Tuple[str, str, bool]]:
    """Return (section, gguf_basename, load_on_startup) for each model section."""
    entries: List[Tuple[str, str, bool]] = []
    current_section: str | None = None
    current_model: str | None = None
    current_autoload = False

    def _flush() -> None:
        if current_section is not None and current_model is not None:
            entries.append((current_section, Path(current_model).name, current_autoload))

    for raw_line in MODELS_PRESET.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            _flush()
            current_section = line[1:-1].strip()
            current_model = None
            current_autoload = False
            continue
        if "=" not in line or current_section is None:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if key == "model":
            current_model = value
        elif key == "load-on-startup":
            current_autoload = value.lower() == "true"

    _flush()
    return entries


def _install_sh_ggufs() -> Set[str]:
    """Extract all local GGUF targets provisioned into $BIELIK_DIR/models/ by install.sh."""
    found: Set[str] = set()
    for raw_line in INSTALL_SH.read_text(encoding="utf-8").splitlines():
        code = raw_line.split("#", 1)[0]
        for match in _PROVISIONED_GGUF_RE.finditer(code):
            found.add(match.group(1))
    return found


def test_preset_models_all_provisioned_by_install_sh() -> None:
    preset_entries = _parse_preset_models()
    assert preset_entries, "models-preset.ini must declare at least one model section"
    provisioned = _install_sh_ggufs()

    missing = [
        (section, basename)
        for section, basename, _ in preset_entries
        if basename not in provisioned
    ]
    assert not missing, (
        f"models-preset.ini references GGUF(s) not downloaded by install.sh: {missing}"
    )


def test_warm_autoload_slots_provisioned_by_install_sh() -> None:
    preset_entries = _parse_preset_models()
    warm_slots = [(s, b) for s, b, autoload in preset_entries if autoload]
    assert warm_slots, "models-preset.ini must declare at least one load-on-startup=true slot"
    provisioned = _install_sh_ggufs()

    missing_warm = [(s, b) for s, b in warm_slots if b not in provisioned]
    assert not missing_warm, (
        f"Warm load-on-startup=true slot(s) missing from install.sh: {missing_warm}"
    )


def test_install_sh_downloads_no_unreferenced_ggufs() -> None:
    preset_basenames = {basename for _, basename, _ in _parse_preset_models()}
    provisioned = _install_sh_ggufs()

    extra = sorted(provisioned - preset_basenames)
    assert not extra, f"install.sh downloads GGUF(s) not referenced by models-preset.ini: {extra}"
