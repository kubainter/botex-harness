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

import ast
from pathlib import Path
import re
from typing import Dict, List, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPLOY_DIR = REPO_ROOT / "deploy" / "oracle-vps"
MODELS_PRESET = DEPLOY_DIR / "models-preset.ini"
INSTALL_SH = DEPLOY_DIR / "install.sh"
LLAMA_REBUILD_SH = DEPLOY_DIR / "llama-rebuild.sh"
BIELIK_BENCH_SH = DEPLOY_DIR / "bielik-bench.sh"
BIELIK_SERVICE = DEPLOY_DIR / "bielik.service"
BOTEX_CLOUD_SERVICE = DEPLOY_DIR / "botex-cloud.service"
NIGHTLY_CURATOR_TIMER = DEPLOY_DIR / "botex-nightly-curator.timer"
BOTEX_CURATOR_SH = DEPLOY_DIR / "botex-curator.sh"
DEPLOY_YML = REPO_ROOT / ".github" / "workflows" / "deploy.yml"

_PROVISIONED_GGUF_RE = re.compile(r"\$BIELIK_DIR/models/([A-Za-z0-9][A-Za-z0-9._-]*\.gguf)")
_REQUIRED_CMAKE_FLAGS = (
    "-DCMAKE_BUILD_TYPE=Release",
    "-DGGML_NATIVE=ON",
    "-DGGML_CPU_REPACK=ON",
    "-DGGML_CPU_KLEIDIAI=",
    "--target llama-server llama-bench",
)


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


def _parse_preset_sections() -> Dict[str, Dict[str, str]]:
    """Parse models-preset.ini into {section_name: {key: value}}."""
    sections: Dict[str, Dict[str, str]] = {}
    current_section: str | None = None

    for raw_line in MODELS_PRESET.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current_section = line[1:-1].strip()
            sections.setdefault(current_section, {})
            continue
        if "=" not in line or current_section is None:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        sections[current_section][key] = value

    return sections


def test_llamacpp_build_flags_in_install_and_rebuild_scripts() -> None:
    for script in (INSTALL_SH, LLAMA_REBUILD_SH):
        assert script.is_file(), f"Missing script: {script}"
        raw = script.read_bytes()
        assert b"\r\n" not in raw, f"{script.name} must use LF line endings, not CRLF"
        text = raw.decode("utf-8")
        assert text.startswith("#!/usr/bin/env bash\n"), (
            f"{script.name} must start with #!/usr/bin/env bash"
        )
        missing_flags = [flag for flag in _REQUIRED_CMAKE_FLAGS if flag not in text]
        assert not missing_flags, f"{script.name} missing required CMake flags: {missing_flags}"


def test_models_preset_arm64_tuning_invariants() -> None:
    sections = _parse_preset_sections()
    defaults = sections.get("*", {})
    assert defaults.get("threads") == "4"
    assert defaults.get("threads-batch") == "4"
    assert "batch-size" in defaults
    assert "ubatch-size" in defaults
    assert defaults.get("flash-attn") == "on"
    assert defaults.get("load-mode") == "mmap"

    qwen = sections.get("Qwen3.5-9B-OBLITERATED.i1-Q4_K_M", {})
    assert qwen.get("reasoning-budget") == "0"
    assert qwen.get("cache-type-k") == "q4_0"
    assert qwen.get("cache-type-v") == "q4_0"

    bielik_chat = sections.get("Bielik-4.5B-v3.0-Instruct.Q4_K_M", {})
    assert "reasoning-budget" not in bielik_chat
    assert bielik_chat.get("load-on-startup") == "true"


def test_bielik_bench_embedded_python_is_valid_and_supports_model_arg() -> None:
    raw = BIELIK_BENCH_SH.read_bytes()
    assert b"\r\n" not in raw, "bielik-bench.sh must use LF line endings, not CRLF"
    text = raw.decode("utf-8")
    assert 'MODEL="${3:-${MODEL:-}}"' in text
    assert 'MODEL="$MODEL"' in text

    match = re.search(r"<<'EOF'\n(.*?)\nEOF", text, flags=re.DOTALL)
    assert match is not None, "Could not locate embedded Python block in bielik-bench.sh"
    py_source = match.group(1)
    ast.parse(py_source, filename="bielik-bench.sh")
    assert '"model"' in py_source
    assert 'os.environ.get("MODEL"' in py_source


def test_systemd_ram_caps_and_lf_endings() -> None:
    bielik_raw = BIELIK_SERVICE.read_bytes()
    assert b"\r\n" not in bielik_raw, "bielik.service must use LF line endings, not CRLF"
    bielik_text = bielik_raw.decode("utf-8")
    assert "MemoryHigh=14G" in bielik_text
    assert "MemoryMax=16G" in bielik_text
    assert "MemoryMax=12G" not in bielik_text

    cloud_raw = BOTEX_CLOUD_SERVICE.read_bytes()
    assert b"\r\n" not in cloud_raw, "botex-cloud.service must use LF line endings, not CRLF"
    cloud_text = cloud_raw.decode("utf-8")
    assert "MemoryMax=4G" in cloud_text
    assert "MemoryMax=6G" not in cloud_text


def test_nightly_curator_timer_schedule_and_lf_endings() -> None:
    raw = NIGHTLY_CURATOR_TIMER.read_bytes()
    assert b"\r\n" not in raw, "botex-nightly-curator.timer must use LF line endings, not CRLF"
    text = raw.decode("utf-8")
    assert "OnCalendar=*-*-* 00:00:00" in text
    assert "RandomizedDelaySec=180" in text
    assert "Persistent=true" in text


def test_botex_curator_script_window_model_defer_and_warmup() -> None:
    raw = BOTEX_CURATOR_SH.read_bytes()
    assert b"\r\n" not in raw, "botex-curator.sh must use LF line endings, not CRLF"
    text = raw.decode("utf-8")
    assert "--window-end 07:00" in text
    assert "--window-end 05:30" not in text
    assert 'CURATOR_LOCAL_MODEL="${CURATOR_LOCAL_MODEL:-Bielik-4.5B-v3.0-Instruct.Q4_K_M}"' in text
    assert "export CURATOR_LOCAL_MODEL" in text
    # Bounded busy-task defer: 15m sleeps, capped retries, 05:00 hard cutoff.
    assert "sleep 900" in text
    assert "-ge 500" in text
    # Best-effort 1-token warm-up against the llama.cpp OpenAI endpoint.
    assert "127.0.0.1:8080/v1/chat/completions" in text
    assert "max_tokens" in text
    assert "Local model warm-up skipped" in text


def test_deploy_yml_syncs_curator_units_without_service_restart() -> None:
    text = DEPLOY_YML.read_text(encoding="utf-8")
    assert "botex-nightly-curator.service" in text
    assert "botex-nightly-curator.timer" in text
    assert "enable --now botex-nightly-curator.timer" in text
    assert "restart botex-nightly-curator.timer" in text
    assert "restart botex-nightly-curator.service" not in text
