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


class _FakePoolResponse:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        return self._payload


class _FakePoolClient:
    """Stand-in for the shared httpx2 pool client; records every GET."""

    def __init__(self, payload: Any = None, exc: Optional[Exception] = None) -> None:
        self._payload = payload
        self._exc = exc
        self.calls: List[Dict[str, Any]] = []

    def get(self, url: str, headers: Any = None, timeout: Any = None) -> Any:
        self.calls.append({"url": url, "headers": headers, "timeout": timeout})
        if self._exc is not None:
            raise self._exc
        return _FakePoolResponse(self._payload)


def test_single_provider_fetch_uses_shared_http_pool() -> None:
    """Single-provider /models fetch must go through get_sync_client (no urllib)."""
    client = _FakePoolClient(
        payload={
            "data": [
                {
                    "id": "vendor/coder",
                    "context_length": 128000,
                    "pricing": {"prompt": "0.000001", "completion": "0.000002"},
                    "supported_parameters": ["tools"],
                }
            ]
        }
    )
    with (
        patch("botex.providers.http_pool.get_sync_client", return_value=client),
    ):
        recs = benchmarks.get_recommended_models(
            task_type="coding",
            provider="openrouter",
            api_key="sk-test-key",
            denylist_filter=_allow_all_filter(),
            rate_limiter=_FakeLimiter(),
        )
    assert recs and recs[0]["id"] == "vendor/coder"
    assert client.calls
    first = client.calls[0]
    assert first["url"].endswith("/models")
    assert first["headers"]["Authorization"] == "Bearer sk-test-key"
    assert first["timeout"] == 10.0


def test_single_provider_http_error_returns_masked_error() -> None:
    """A failing pooled fetch returns the masked structured error contract."""
    client = _FakePoolClient(exc=RuntimeError("boom sk-0123456789abcdefghij leak"))
    with patch("botex.providers.http_pool.get_sync_client", return_value=client):
        recs = benchmarks.get_recommended_models(
            task_type="coding",
            provider="openrouter",
            denylist_filter=_allow_all_filter(),
            rate_limiter=_FakeLimiter(),
        )
    assert len(recs) == 1
    assert "error" in recs[0]
    assert "sk-0123456789abcdefghij" not in recs[0]["error"]
    assert "[REDACTED]" in recs[0]["error"]


def test_single_provider_non_2xx_triggers_raise_for_status() -> None:
    """Non-2xx responses must surface through raise_for_status error handling."""

    class _ErrResponse:
        def raise_for_status(self) -> None:
            raise RuntimeError("HTTP 503")

        def json(self) -> Any:
            return {}

    class _ErrClient:
        def get(self, url: str, headers: Any = None, timeout: Any = None) -> Any:
            return _ErrResponse()

    with patch("botex.providers.http_pool.get_sync_client", return_value=_ErrClient()):
        recs = benchmarks.get_recommended_models(
            task_type="coding",
            provider="openrouter",
            denylist_filter=_allow_all_filter(),
            rate_limiter=_FakeLimiter(),
        )
    assert len(recs) == 1
    assert "Failed to fetch models from" in recs[0]["error"]
