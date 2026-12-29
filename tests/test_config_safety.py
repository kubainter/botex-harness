from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re

from botex.config import (
    _dotenv_is_disabled,
    normalize_provider_name,
    resolve_model,
    resolve_provider,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
DEPLOY_DIR = REPO_ROOT / "deploy"
GUARDED_DIRS = ("deploy", "docs", "botex", "skills", "web/src")
GUARDED_FILES = (
    "README.md",
    "ROADMAP.md",
    "botex.config.json",
    "botex.config.example.json",
    "server.py",
    "glama.json",
)

_IPV4_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
_SECRET_FALLBACK_RE = re.compile(r"\$\{\{\s*secrets\.[A-Za-z0-9_]+\s*\|\|")
_SSH_USER_HOST_RE = re.compile(
    r"\b(?:ubuntu|opc|root|admin|botex|deploy|debian|ec2-user)@[A-Za-z0-9_.-]+"
)
_SSH_CMD_TARGET_RE = re.compile(
    r"(?:^|[\s;|&])(?:ssh|scp|rsync|sftp)[ \t]+[^\n]*?[ \t\"'=]([A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+)"
)


def test_test_harness_disables_dotenv_loading():
    assert os.environ["BOTEX_DISABLE_DOTENV"] == "1"
    assert _dotenv_is_disabled()


def test_normalize_provider_aliases():
    assert normalize_provider_name("nvmi") == "nvidia"
    assert normalize_provider_name("NIM") == "nvidia"
    assert normalize_provider_name("or-free") == "openrouter-free"
    assert normalize_provider_name("openrouter:free") == "openrouter-free"
    assert normalize_provider_name("gemini") == "google"
    assert normalize_provider_name("bielik") == "ollama"
    prov_name, prov_cfg = resolve_provider("nvmi")
    assert prov_name == "nvidia"
    assert isinstance(prov_cfg, dict) and prov_cfg


def test_resolve_model_provider_binding():
    assert (
        resolve_model("meta-llama/llama-3.3-70b-instruct", provider="openrouter-free")
        == "meta-llama/llama-3.3-70b-instruct:free"
    )
    assert (
        resolve_model("meta-llama/llama-3.3-70b-instruct:free", provider="nvmi")
        == "meta/llama-3.3-70b-instruct"
    )
    assert (
        resolve_model("meta-llama/llama-3.3-70b-instruct", provider="openrouter")
        == "meta-llama/llama-3.3-70b-instruct"
    )


def _find_public_ips(text: str) -> list[str]:
    found: list[str] = []
    for candidate in _IPV4_RE.findall(text):
        try:
            addr = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if addr.is_global:
            found.append(candidate)
    return found


def _find_ssh_targets(text: str) -> list[str]:
    targets = _SSH_USER_HOST_RE.findall(text)
    for match in _SSH_CMD_TARGET_RE.findall(text):
        if match not in targets:
            targets.append(match)
    return targets


def _find_jobs_missing_timeout(content: str) -> list[str]:
    in_jobs = False
    jobs_without_timeout: list[str] = []
    current_job: str | None = None
    has_timeout = False
    job_indent: int | None = None

    for line in content.splitlines():
        if re.match(r"^jobs:\s*(?:#.*)?$", line):
            in_jobs = True
            continue
        if in_jobs and line and not line[0].isspace() and not line.startswith("#"):
            in_jobs = False
            if current_job and not has_timeout:
                jobs_without_timeout.append(current_job)
            current_job = None
        if not in_jobs or not line.strip() or line.lstrip().startswith("#"):
            continue

        indent = len(line) - len(line.lstrip(" "))
        stripped = line.lstrip(" ")
        if (
            job_indent is None
            and indent > 0
            and re.match(r"^[A-Za-z0-9_-]+:\s*(?:#.*)?$", stripped)
        ):
            job_indent = indent

        if job_indent is not None and indent == job_indent:
            m = re.match(r"^([A-Za-z0-9_-]+):\s*(?:#.*)?$", stripped)
            if m:
                if current_job and not has_timeout:
                    jobs_without_timeout.append(current_job)
                current_job = m.group(1)
                has_timeout = False
        elif current_job and job_indent is not None and indent > job_indent:
            if re.match(r"^timeout-minutes:\s*\d+", stripped):
                has_timeout = True

    if current_job and not has_timeout:
        jobs_without_timeout.append(current_job)
    return jobs_without_timeout


def test_workflows_have_no_exposed_vps_data_or_secret_fallbacks():
    workflow_files = sorted(list(WORKFLOWS_DIR.glob("*.yml")) + list(WORKFLOWS_DIR.glob("*.yaml")))
    assert workflow_files, "Expected at least one GitHub workflow file"

    for wf in workflow_files:
        content = wf.read_text(encoding="utf-8")
        rel = wf.relative_to(REPO_ROOT).as_posix()
        assert not _SECRET_FALLBACK_RE.search(content), (
            f"{rel} must not define fallback literals for GitHub secrets"
        )
        public_ips = _find_public_ips(content)
        assert not public_ips, f"{rel} contains public IPv4 literal(s): {public_ips}"
        ssh_targets = _find_ssh_targets(content)
        assert not ssh_targets, f"{rel} contains hardcoded SSH user@host: {ssh_targets}"

        jobs_without_timeout = _find_jobs_missing_timeout(content)
        assert not jobs_without_timeout, (
            f"{rel} job(s) missing timeout-minutes: {jobs_without_timeout}"
        )

    deploy_wf = (WORKFLOWS_DIR / "deploy.yml").read_text(encoding="utf-8")
    assert "BatchMode=yes" in deploy_wf, (
        "deploy.yml must enable SSH/SCP BatchMode=yes to avoid hangs"
    )


def test_security_guard_regexes_catch_leaks():
    assert _find_public_ips("VPS_HOST: '203.0.113.10'") == []
    assert _find_public_ips("http://127.0.0.1:8000 and 10.0.0.1 and 999.0.0.1") == []
    assert _find_public_ips("host=8.8.4.4") == ["8.8.4.4"]
    assert _SECRET_FALLBACK_RE.search("${{ secrets.VPS_HOST || '1.2.3.4' }}")
    assert _find_ssh_targets("ssh ubuntu@example.org") == ["ubuntu@example.org"]
    assert _find_ssh_targets("ssh -p 2222 customuser@my-vps.internal") == [
        "customuser@my-vps.internal"
    ]
    assert _find_ssh_targets('ssh "${VPS_USER}@${VPS_HOST}"') == []
    assert _find_ssh_targets("ssh <vps-user>@<adres-ip-serwera>") == []
    assert _find_ssh_targets("uses: webfactory/ssh-agent@v0.9.0") == []


def test_deploy_configs_and_docs_have_no_public_ips_or_hardcoded_ssh_targets():
    assert DEPLOY_DIR.is_dir()
    paths: list[Path] = []
    for rel_dir in GUARDED_DIRS:
        target = REPO_ROOT / rel_dir
        if target.is_dir():
            paths.extend(p for p in sorted(target.rglob("*")) if p.is_file())
    for rel_file in GUARDED_FILES:
        target = REPO_ROOT / rel_file
        if target.is_file():
            paths.append(target)

    for path in paths:
        if "__pycache__" in path.parts or path.suffix.lower() in {
            ".pyc",
            ".pyo",
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".svg",
            ".ico",
            ".woff2",
            ".db",
        }:
            continue
        content = path.read_text(encoding="utf-8")
        rel = path.relative_to(REPO_ROOT).as_posix()
        assert not _SECRET_FALLBACK_RE.search(content), (
            f"{rel} must not contain GitHub secret fallback literals"
        )
        public_ips = _find_public_ips(content)
        assert not public_ips, f"{rel} contains public IPv4 literal(s): {public_ips}"
        ssh_targets = _find_ssh_targets(content)
        assert not ssh_targets, f"{rel} contains hardcoded SSH user@host: {ssh_targets}"


def test_committed_json_configs_have_no_duplicate_keys_or_tabs():
    """Committed JSON configs must have unique keys and zero literal tabs (OPS-01)."""

    def _no_duplicate_keys(pairs):
        keys = [k for k, _ in pairs]
        assert len(keys) == len(set(keys)), f"duplicate JSON keys: {keys}"
        return dict(pairs)

    for rel_file in ("botex.config.json", "botex.config.example.json"):
        target = REPO_ROOT / rel_file
        assert target.is_file(), f"missing guarded config: {rel_file}"
        text = target.read_text(encoding="utf-8")
        assert "\t" not in text, f"{rel_file} must not contain literal tab characters"
        json.loads(text, object_pairs_hook=_no_duplicate_keys)


def test_set_local_config_restricts_permissions_on_posix(tmp_path, monkeypatch):
    """set_local_config must chmod 0o600 the local secrets file on POSIX (SEC-07)."""
    from unittest.mock import patch as _patch

    import botex.server.config as server_config

    target = tmp_path / "botex.config.local.json"
    monkeypatch.setattr(server_config, "LOCAL_CONFIG_FILE", target)
    monkeypatch.setattr(server_config.os, "name", "posix")
    with _patch.object(server_config.os, "chmod") as mock_chmod:
        server_config.set_local_config("ui.language", "pl")
    mock_chmod.assert_called_once_with(target, 0o600)


def _write_openrouter_catalog(cache_path: Path, models: dict, fetched_at: float) -> None:
    import time

    payload = {
        "catalogs": {
            "https://openrouter.ai/api/v1": {
                "fetched_at": fetched_at if fetched_at else time.time(),
                "catalog": models,
            }
        }
    }
    cache_path.write_text(json.dumps(payload), encoding="utf-8")


def _patch_openrouter_free_provider(monkeypatch, tmp_path: Path, fetched_at: float = 0.0):
    """Point the catalog cache at a tmp file and pin a minimal openrouter-free provider."""
    import copy

    import botex.server.config as server_config

    cache = tmp_path / "catalog.json"
    _write_openrouter_catalog(
        cache,
        {
            "live/kept:free": {
                "id": "live/kept:free",
                "pricing": {"prompt": "0", "completion": "0"},
            },
            "openrouter/free": {
                "id": "openrouter/free",
                "pricing": {"prompt": "0", "completion": "0"},
            },
        },
        fetched_at,
    )
    monkeypatch.setattr(server_config, "catalog_cache_file", lambda: cache)
    base = copy.deepcopy(server_config.load_config())
    base["providers"] = {
        "openrouter-free": {
            "base_url": "https://openrouter.ai/api/v1",
            "models": {"default": "live/kept:free"},
            "model_fallbacks": {
                "default": ["dead/absent:free", "live/kept:free", "openrouter/free"]
            },
        }
    }
    monkeypatch.setattr(server_config, "load_config", lambda reload=False: base)
    return server_config


def test_openrouter_free_zero_price_slug_not_mangled(monkeypatch, tmp_path):
    """A $0 non-:free slug known to the cached catalog keeps its exact id."""
    import time

    import botex.server.config as server_config

    cache = tmp_path / "catalog.json"
    cache.write_text(
        json.dumps(
            {
                "catalogs": {
                    "https://openrouter.ai/api/v1": {
                        "fetched_at": time.time(),
                        "catalog": {
                            "vendor/zero-price-model": {
                                "id": "vendor/zero-price-model",
                                "pricing": {"prompt": "0", "completion": "0"},
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(server_config, "catalog_cache_file", lambda: cache)

    assert (
        server_config.resolve_model("vendor/zero-price-model", provider="openrouter-free")
        == "vendor/zero-price-model"
    )
    # Unknown/bare slugs still get :free normalization under openrouter-free.
    assert (
        server_config.resolve_model("vendor/unknown-model", provider="openrouter-free")
        == "vendor/unknown-model:free"
    )
    # The meta-router slug is never suffixed.
    assert (
        server_config.resolve_model("openrouter/free", provider="openrouter-free")
        == "openrouter/free"
    )


def test_openrouter_free_prunes_catalog_absent_fallbacks(monkeypatch, tmp_path):
    """Fresh catalog: absent configured fallbacks are skipped; router tail kept."""
    server_config = _patch_openrouter_free_provider(monkeypatch, tmp_path)

    cands = server_config.resolve_model_candidates("", "default", "openrouter-free")
    assert cands == ["live/kept:free", "openrouter/free"]


def test_openrouter_free_stale_catalog_keeps_fallbacks(monkeypatch, tmp_path):
    """A stale catalog must not prune configured fallbacks (fail static)."""
    import time

    server_config = _patch_openrouter_free_provider(
        monkeypatch, tmp_path, fetched_at=time.time() - 20000.0
    )

    cands = server_config.resolve_model_candidates("", "default", "openrouter-free")
    assert cands == ["live/kept:free", "dead/absent:free", "openrouter/free"]


def test_openrouter_free_missing_catalog_keeps_fallbacks(monkeypatch, tmp_path):
    """A missing catalog cache must not prune configured fallbacks (fail static)."""
    import copy

    import botex.server.config as server_config

    monkeypatch.setattr(
        server_config, "catalog_cache_file", lambda: tmp_path / "does-not-exist.json"
    )
    base = copy.deepcopy(server_config.load_config())
    base["providers"] = {
        "openrouter-free": {
            "base_url": "https://openrouter.ai/api/v1",
            "models": {"default": "live/kept:free"},
            "model_fallbacks": {
                "default": ["dead/absent:free", "live/kept:free", "openrouter/free"]
            },
        }
    }
    monkeypatch.setattr(server_config, "load_config", lambda reload=False: base)

    cands = server_config.resolve_model_candidates("", "default", "openrouter-free")
    assert cands == ["live/kept:free", "dead/absent:free", "openrouter/free"]


def test_config_has_no_retired_cf_nvidia_openrouter_slugs():
    """Retired upstream slugs stay out of active model and fallback config."""
    from botex.server.config import DEFAULTS

    retired = {
        "@cf/qwen/qwen2.5-coder-32b-instruct",
        "mistralai/mistral-large-4-1t-a52b",
        "moonshotai/kimi-k2",
    }
    committed = json.loads((REPO_ROOT / "botex.config.json").read_text(encoding="utf-8"))

    def active_slugs(providers: dict) -> list[str]:
        slugs: list[str] = []
        for section in providers.values():
            if not isinstance(section, dict):
                continue
            models = section.get("models")
            if isinstance(models, dict):
                slugs.extend(str(v) for v in models.values())
            fallbacks = section.get("model_fallbacks")
            if not isinstance(fallbacks, dict):
                continue
            for chain in fallbacks.values():
                if isinstance(chain, str):
                    slugs.append(chain)
                elif isinstance(chain, list):
                    slugs.extend(str(v) for v in chain)
        return slugs

    for label, providers in (
        ("botex.config.json", committed["providers"]),
        ("DEFAULTS", DEFAULTS["providers"]),
    ):
        slugs = active_slugs(providers)
        for dead in retired:
            assert dead not in slugs, f"{label} still configures retired slug {dead}"

    assert "@cf/qwen/qwen2.5-coder-32b-instruct" in DEFAULTS["providers"]["cloudflare"]["denylist"]
