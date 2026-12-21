# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Offline tests for multi-provider, RPM/TPM headroom-aware recommend_models (Plan 137)."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import botex.providers.benchmarks as benchmarks
import server


class _FakeLimiter:
    def __init__(
        self,
        stats_map: Optional[Dict[str, Any]] = None,
        skip_map: Optional[Dict[tuple[str, str], str]] = None,
    ) -> None:
        self._stats = stats_map or {}
        self._skip = skip_map or {}
        self.calls: List[tuple[str, str, float]] = []

    def stats(self) -> Dict[str, Any]:
        return self._stats

    def preflight_skip(self, provider: Any, model: Any, est_tokens: float = 0.0) -> Optional[str]:
        key = (str(provider).lower(), str(model).lower())
        self.calls.append((key[0], key[1], float(est_tokens)))
        return self._skip.get(key)


def _sample_catalog() -> List[Dict[str, Any]]:
    return [
        {
            "id": "nvidia/llama-3.3-70b-coder",
            "name": "NV Coder",
            "provider": "nvidia",
            "is_free": True,
            "context_length": 131072,
            "pricing": {"prompt_per_m": 0.0, "completion_per_m": 0.0},
            "supports_tools": True,
        },
        {
            "id": "groq/llama-3.3-70b-coder",
            "name": "Groq Coder",
            "provider": "groq",
            "is_free": True,
            "context_length": 131072,
            "pricing": {"prompt_per_m": 0.0, "completion_per_m": 0.0},
            "supports_tools": True,
        },
        {
            "id": "gemini-2.5-flash",
            "name": "Gemini Flash",
            "provider": "google",
            "is_free": True,
            "context_length": 1048576,
            "pricing": {"prompt_per_m": 0.0, "completion_per_m": 0.0},
            "supports_tools": True,
        },
        {
            "id": "vendor/sample:free",
            "name": "Free Sample",
            "provider": "openrouter-free",
            "is_free": True,
            "context_length": 131072,
            "pricing": {"prompt_per_m": 0.0, "completion_per_m": 0.0},
            "supports_tools": True,
        },
        {
            "id": "@cf/meta/llama-3.3-70b-instruct",
            "name": "Cloudflare Llama",
            "provider": "cloudflare",
            "is_free": True,
            "context_length": 131072,
            "pricing": {"prompt_per_m": 0.0, "completion_per_m": 0.0},
            "supports_tools": True,
        },
    ]


def _base_cfg() -> Dict[str, Any]:
    return {
        "providers": {
            "nvidia": {},
            "google": {},
            "groq": {},
            "openrouter-free": {},
            "cloudflare": {},
        }
    }


def _allow_all_filter() -> Any:
    class _AllowAll:
        def is_allowed(self, slug: str, provider: str = "", profile: Optional[str] = None) -> bool:
            return True

    return _AllowAll()


def test_auto_pulls_across_daily_providers_and_limits() -> None:
    limiter = _FakeLimiter()
    with (
        patch.object(benchmarks, "load_config", return_value=_base_cfg()),
        patch.object(benchmarks, "fetch_openrouter_benchmarks", return_value={}),
        patch("botex.providers.catalog.get_consolidated_models", return_value=_sample_catalog()),
    ):
        recs = benchmarks.get_recommended_models(
            task_type="coding",
            limit=3,
            provider="auto",
            denylist_filter=_allow_all_filter(),
            rate_limiter=limiter,
        )
    assert len(recs) == 3
    assert {r["provider"] for r in recs}.issubset({"nvidia", "groq", "google", "cloudflare"})
    assert all("rate_limit" in r for r in recs)


def test_csv_provider_restricts_candidates() -> None:
    seen_providers: List[str] = []

    def _fake_consolidated(providers=(), config=None):
        seen_providers.extend(providers)
        return [m for m in _sample_catalog() if m["provider"] in providers]

    with (
        patch.object(benchmarks, "load_config", return_value=_base_cfg()),
        patch.object(benchmarks, "fetch_openrouter_benchmarks", return_value={}),
        patch("botex.providers.catalog.get_consolidated_models", side_effect=_fake_consolidated),
    ):
        recs = benchmarks.get_recommended_models(
            task_type="coding",
            limit=10,
            provider="nvidia,groq",
            denylist_filter=_allow_all_filter(),
            rate_limiter=_FakeLimiter(),
        )
    assert seen_providers == ["nvidia", "groq"]
    assert {r["provider"] for r in recs} == {"nvidia", "groq"}


def test_headroom_ranking_prefers_higher_rpm_tpm_ratio() -> None:
    limiter = _FakeLimiter(
        stats_map={
            "nvidia": {
                "requests_available": 1,
                "requests_capacity": 10,
                "tokens_available": 1000,
                "tokens_capacity": 10000,
                "cooldown_s": 0.0,
                "wait_s": 0.0,
            },
            "groq": {
                "requests_available": 9,
                "requests_capacity": 10,
                "tokens_available": 9000,
                "tokens_capacity": 10000,
                "cooldown_s": 0.0,
                "wait_s": 0.0,
            },
        }
    )
    pair = [m for m in _sample_catalog() if m["provider"] in ("nvidia", "groq")]
    with (
        patch.object(benchmarks, "load_config", return_value=_base_cfg()),
        patch.object(benchmarks, "fetch_openrouter_benchmarks", return_value={}),
        patch("botex.providers.catalog.get_consolidated_models", return_value=pair),
    ):
        recs = benchmarks.get_recommended_models(
            task_type="coding",
            limit=5,
            provider="nvidia,groq",
            denylist_filter=_allow_all_filter(),
            rate_limiter=limiter,
        )
    assert [r["provider"] for r in recs] == ["groq", "nvidia"]
    assert recs[0]["rate_limit"]["rpm_ratio"] == 0.9
    assert recs[0]["rate_limit"]["tpm_ratio"] == 0.9
    assert recs[1]["rate_limit"]["rpm_ratio"] == 0.1


def test_cooldown_demotes_or_excludes() -> None:
    limiter = _FakeLimiter(
        stats_map={
            "nvidia": {"cooldown_s": 60.0, "wait_s": 0.0},
            "groq": {"cooldown_s": 0.0, "wait_s": 0.0},
        }
    )
    pair = [m for m in _sample_catalog() if m["provider"] in ("nvidia", "groq")]
    with (
        patch.object(benchmarks, "load_config", return_value=_base_cfg()),
        patch.object(benchmarks, "fetch_openrouter_benchmarks", return_value={}),
        patch("botex.providers.catalog.get_consolidated_models", return_value=pair),
    ):
        demoted = benchmarks.get_recommended_models(
            task_type="coding",
            limit=5,
            provider="nvidia,groq",
            exclude_throttled=False,
            denylist_filter=_allow_all_filter(),
            rate_limiter=limiter,
        )
        excluded = benchmarks.get_recommended_models(
            task_type="coding",
            limit=5,
            provider="nvidia,groq",
            exclude_throttled=True,
            denylist_filter=_allow_all_filter(),
            rate_limiter=limiter,
        )
    assert [r["provider"] for r in demoted] == ["groq", "nvidia"]
    assert [r["provider"] for r in excluded] == ["groq"]


def test_preflight_skip_per_model_with_est_tokens() -> None:
    models = [
        {
            "id": "llama-3.3-70b",
            "name": "Big",
            "provider": "groq",
            "context_length": 131072,
            "pricing": {"prompt_per_m": 0.0, "completion_per_m": 0.0},
            "supports_tools": True,
        },
        {
            "id": "qwen3-coder-32b",
            "name": "Alt",
            "provider": "groq",
            "context_length": 131072,
            "pricing": {"prompt_per_m": 0.0, "completion_per_m": 0.0},
            "supports_tools": True,
        },
    ]
    limiter = _FakeLimiter(skip_map={("groq", "llama-3.3-70b"): "budget"})
    with (
        patch.object(benchmarks, "load_config", return_value=_base_cfg()),
        patch.object(benchmarks, "fetch_openrouter_benchmarks", return_value={}),
        patch("botex.providers.catalog.get_consolidated_models", return_value=models),
    ):
        recs = benchmarks.get_recommended_models(
            task_type="coding",
            limit=5,
            provider="groq,nvidia",
            est_tokens=50000,
            exclude_throttled=True,
            denylist_filter=_allow_all_filter(),
            rate_limiter=limiter,
        )
    assert [r["id"] for r in recs] == ["qwen3-coder-32b"]
    assert ("groq", "llama-3.3-70b", 50000.0) in limiter.calls


def test_openrouter_benchmark_outage_does_not_fail_auto() -> None:
    with (
        patch.object(benchmarks, "load_config", return_value=_base_cfg()),
        patch.object(
            benchmarks, "fetch_openrouter_benchmarks", side_effect=RuntimeError("network down")
        ),
        patch("botex.providers.catalog.get_consolidated_models", return_value=_sample_catalog()),
    ):
        recs = benchmarks.get_recommended_models(
            task_type="coding",
            limit=5,
            provider="auto",
            denylist_filter=_allow_all_filter(),
            rate_limiter=_FakeLimiter(),
        )
    assert recs
    assert "error" not in recs[0]


def test_zdr_gate_preserved_in_all_mode() -> None:
    with (
        patch.object(benchmarks, "load_config", return_value=_base_cfg()),
        patch.object(benchmarks, "fetch_openrouter_benchmarks", return_value={}),
        patch("botex.providers.catalog.get_consolidated_models", return_value=_sample_catalog()),
    ):
        no_free = benchmarks.get_recommended_models(
            task_type="coding",
            limit=10,
            include_free=False,
            provider="all",
            denylist_filter=_allow_all_filter(),
            rate_limiter=_FakeLimiter(),
        )
        with_free = benchmarks.get_recommended_models(
            task_type="coding",
            limit=10,
            include_free=True,
            provider="all",
            denylist_filter=_allow_all_filter(),
            rate_limiter=_FakeLimiter(),
        )
    assert "vendor/sample:free" not in [r["id"] for r in no_free]
    assert "vendor/sample:free" in [r["id"] for r in with_free]


def test_mcp_wrapper_forwards_new_arguments() -> None:
    with patch.object(server, "get_recommended_models", return_value=[{"id": "ok"}]) as mock_fn:
        raw = asyncio.run(
            server.recommend_models(
                "coding",
                5,
                provider="auto",
                est_tokens=1000,
                exclude_throttled=True,
            )
        )
    assert json.loads(raw) == [{"id": "ok"}]
    mock_fn.assert_called_once_with(
        "coding",
        5,
        include_free=False,
        provider="auto",
        profile=None,
        tier="auto",
        recipe=None,
        est_tokens=1000,
        exclude_throttled=True,
    )
