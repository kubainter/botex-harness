# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Hermetic tests for the Vertex AI ADC provider adapter."""

from __future__ import annotations

import asyncio
import sys
import types
from typing import Any, Dict, List, Optional

import pytest

import botex.providers.http_pool as http_pool
from botex.providers.providers import ProviderRegistry, VertexAIProvider


class FakeAdcCredentials:
    def __init__(self, token: str = "ya29.initialtoken123456789", valid: bool = True) -> None:
        self.token = token
        self.valid = valid
        self.expired = False
        self.refresh_count = 0
        self.refresh_requests: List[Any] = []

    def refresh(self, request: Any) -> None:
        self.refresh_count += 1
        self.refresh_requests.append(request)
        self.token = "ya29.refreshedtoken123456789"
        self.valid = True
        self.expired = False


def install_fake_adc(
    monkeypatch: pytest.MonkeyPatch,
    credentials: Optional[FakeAdcCredentials] = None,
    detected_project: Optional[str] = "adc-project",
    fail: bool = False,
) -> FakeAdcCredentials:
    creds = credentials or FakeAdcCredentials()
    scopes_seen: List[Any] = []
    google_mod = types.ModuleType("google")
    auth_mod = types.ModuleType("google.auth")
    exceptions_mod = types.ModuleType("google.auth.exceptions")
    transport_mod = types.ModuleType("google.auth.transport")
    requests_mod = types.ModuleType("google.auth.transport.requests")

    class DefaultCredentialsError(Exception):
        pass

    class Request:
        pass

    def default(scopes: Optional[List[str]] = None) -> Any:
        scopes_seen.append(scopes)
        if fail:
            raise DefaultCredentialsError("no adc")
        return creds, detected_project

    auth_mod.default = default
    exceptions_mod.DefaultCredentialsError = DefaultCredentialsError
    requests_mod.Request = Request
    transport_mod.requests = requests_mod
    auth_mod.exceptions = exceptions_mod
    auth_mod.transport = transport_mod
    google_mod.auth = auth_mod
    monkeypatch.setitem(sys.modules, "google", google_mod)
    monkeypatch.setitem(sys.modules, "google.auth", auth_mod)
    monkeypatch.setitem(sys.modules, "google.auth.exceptions", exceptions_mod)
    monkeypatch.setitem(sys.modules, "google.auth.transport", transport_mod)
    monkeypatch.setitem(sys.modules, "google.auth.transport.requests", requests_mod)
    creds.scopes_seen = scopes_seen
    return creds


@pytest.fixture(autouse=True)
def _reset_vertex_caches(monkeypatch: pytest.MonkeyPatch) -> Any:
    VertexAIProvider._clear_billing_caches()
    monkeypatch.delenv("VERTEX_BILLING_EXPORT_TABLE", raising=False)
    yield
    VertexAIProvider._clear_billing_caches()


def make_provider(config: Optional[Dict[str, Any]] = None) -> VertexAIProvider:
    return VertexAIProvider(name="vertex", config=config or {})


def test_vertex_registry_aliases() -> None:
    for alias in ("vertex", "vertexai", "vertex-ai"):
        assert ProviderRegistry.get_provider_class(alias) is VertexAIProvider
        assert isinstance(
            ProviderRegistry.get(alias, {"project_id": "test-project"}), VertexAIProvider
        )


def test_vertex_ssrf_safe_base_urls() -> None:
    global_provider = make_provider({"project_id": "test-project", "location": "global"})
    assert global_provider.base_url == (
        "https://aiplatform.googleapis.com/v1/projects/test-project/"
        "locations/global/endpoints/openapi"
    )
    regional = make_provider({"project_id": "test-project", "location": "us-central1"})
    assert regional.base_url == (
        "https://us-central1-aiplatform.googleapis.com/v1/projects/test-project/"
        "locations/us-central1/endpoints/openapi"
    )


@pytest.mark.parametrize("project_id", ["BadProject", "a-project$/evil", "x" * 31, "-badproj"])
def test_vertex_rejects_invalid_project_id(project_id: str) -> None:
    with pytest.raises(ValueError, match="project id"):
        make_provider()._validate_project_id(project_id)


@pytest.mark.parametrize(
    "location", ["US-CENTRAL1", "us_central1", "global.evil.example", "../../x"]
)
def test_vertex_rejects_invalid_location(location: str) -> None:
    with pytest.raises(ValueError, match="location"):
        make_provider()._validate_location(location)


def test_vertex_project_and_location_resolution_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_adc(monkeypatch, detected_project="adc-project")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "gcp-project")
    monkeypatch.setenv("VERTEX_PROJECT_ID", "vertex-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "europe-west4")
    monkeypatch.setenv("VERTEX_LOCATION", "asia-east1")
    provider = make_provider({"project_id": "cfg-project", "location": "us-central1"})
    assert provider._project_id() == "cfg-project"
    assert provider._location() == "us-central1"
    env_provider = make_provider()
    assert env_provider._project_id() == "gcp-project"
    assert env_provider._location() == "europe-west4"
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT")
    monkeypatch.delenv("VERTEX_PROJECT_ID")
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION")
    monkeypatch.delenv("VERTEX_LOCATION")
    adc_provider = make_provider()
    assert adc_provider._project_id() == "adc-project"
    assert adc_provider._location() == "global"


def test_vertex_adc_token_refresh_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    creds = install_fake_adc(monkeypatch)
    provider = make_provider({"project_id": "test-project"})
    assert provider._get_adc_token() == "ya29.initialtoken123456789"
    assert creds.refresh_count == 0
    assert provider._get_adc_token(force_refresh=True) == "ya29.refreshedtoken123456789"
    assert creds.refresh_count == 1
    assert creds.scopes_seen == [["https://www.googleapis.com/auth/cloud-platform"]]


def test_vertex_adc_invalid_credentials_are_refreshed(monkeypatch: pytest.MonkeyPatch) -> None:
    creds = install_fake_adc(monkeypatch, credentials=FakeAdcCredentials(valid=False))
    provider = make_provider({"project_id": "test-project"})
    assert provider._get_adc_token() == "ya29.refreshedtoken123456789"
    assert creds.refresh_count == 1


def test_vertex_missing_adc_is_cleanly_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_adc(monkeypatch, fail=True)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("VERTEX_PROJECT_ID", raising=False)
    provider = make_provider()
    assert provider.resolve_api_key() == ""
    info = provider.get_credits()
    assert info.supported is False
    assert info.label == "Google Cloud Vertex AI (ADC not configured)"
    assert info.error == "Set GOOGLE_APPLICATION_CREDENTIALS and GOOGLE_CLOUD_PROJECT"


def test_vertex_get_client_uses_async_adc_callable_and_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creds = install_fake_adc(monkeypatch)
    sentinel_http = object()
    captured: Dict[str, Any] = {}

    def factory(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(http_pool, "get_async_client", lambda: sentinel_http)
    provider = make_provider({"project_id": "test-project", "location": "global"})
    client = provider.get_client(client_factory=factory)
    assert client is not None
    assert captured["base_url"] == (
        "https://aiplatform.googleapis.com/v1/projects/test-project/"
        "locations/global/endpoints/openapi"
    )
    assert callable(captured["api_key"])
    assert asyncio.run(captured["api_key"]()) == "ya29.initialtoken123456789"
    assert captured["max_retries"] == 0
    assert captured["http_client"] is sentinel_http
    assert creds.refresh_count == 0


def test_vertex_get_client_preserves_explicit_string_key(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: Dict[str, Any] = {}

    def factory(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(http_pool, "get_async_client", lambda: object())
    provider = make_provider({"project_id": "test-project"})
    provider.get_client(api_key="unit-test-key", client_factory=factory)
    assert captured["api_key"] == "unit-test-key"


def test_vertex_extra_body_strips_openrouter_only_keys() -> None:
    provider = make_provider(
        {
            "extra_body": {
                "provider": {"order": ["google"]},
                "models": ["openrouter/auto"],
                "transforms": ["middle-out"],
                "usage": {"include": True},
                "reasoning": {"effort": "high"},
                "plugins": [],
                "reasoning_effort": "low",
                "google": {"safety_settings": []},
            }
        }
    )
    assert provider.get_extra_body() == {
        "reasoning_effort": "low",
        "google": {"safety_settings": []},
    }


def test_vertex_prepares_canonical_google_model_slug() -> None:
    provider = make_provider()
    payload = provider.prepare_request_payload(
        "gemini-2.5-flash", [{"role": "user", "content": "hi"}]
    )
    assert payload["model"] == "google/gemini-2.5-flash"


def test_vertex_is_retryable_for_503_overload() -> None:
    class Overloaded(Exception):
        status_code = 503

        def __str__(self) -> str:
            return "503 model is overloaded"

    class Plain503(Exception):
        status_code = 503

    provider = make_provider()
    assert provider.is_retryable(Overloaded()) is True
    assert provider.is_retryable(Plain503()) is False


def test_vertex_fetch_catalog_uses_configured_models_capabilities_and_pricing() -> None:
    provider = make_provider(
        {
            "models": ["gemini-2.5-flash"],
            "model_fallbacks": ["google/gemini-2.5-pro"],
            "capabilities": {
                "google/gemini-2.5-flash": {
                    "context_length": 1048576,
                    "supports_tools": True,
                    "supports_vision": True,
                }
            },
            "pricing_overrides": {
                "google/gemini-2.5-flash": {"input": 0.3, "output": 2.5},
                "google/gemini-2.5-pro": {"input": 1.25, "output": 10.0},
            },
        }
    )
    entries = provider.fetch_catalog(api_key="ignored")
    by_id = {entry["id"]: entry for entry in entries}
    assert list(by_id) == ["google/gemini-2.5-flash", "google/gemini-2.5-pro"]
    flash = by_id["google/gemini-2.5-flash"]
    assert flash["context_length"] == 1048576
    assert flash["supports_tools"] is True
    assert flash["supports_vision"] is True
    assert flash["pricing"] == {"prompt": 0.3, "completion": 2.5}
    assert by_id["google/gemini-2.5-pro"]["pricing"] == {"prompt": 1.25, "completion": 10.0}


def test_vertex_wallet_cache_identity_is_project_location(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_adc(monkeypatch, detected_project="adc-project")
    provider = make_provider({"project_id": "test-project", "location": "europe-west4"})
    assert provider.wallet_cache_identity() == "test-project:europe-west4"
    assert provider.wallet_cache_identity({"project_id": "cfg-project", "location": "global"}) == (
        "cfg-project:global"
    )


class _QuotaResponse:
    def __init__(self, payload: Dict[str, Any], status_code: int = 200) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Dict[str, Any]:
        return self._payload


def make_quota_payload(count: int = 1) -> Dict[str, Any]:
    metrics = []
    for idx in range(count):
        suffix = f"_{idx}" if idx else ""
        metrics.append(
            {
                "metric": f"aiplatform.googleapis.com/generate_content_requests{suffix}",
                "displayName": f"Generate content requests {idx}",
                "consumerQuotaLimits": [
                    {
                        "quotaBuckets": [
                            {
                                "effectiveLimit": str(100 + idx),
                                "dimensions": {
                                    "region": "global",
                                    "base_model": "gemini-2.5-flash",
                                },
                            }
                        ]
                    }
                ],
            }
        )
    return {"metrics": metrics}


def install_quota_client(
    monkeypatch: pytest.MonkeyPatch, response: _QuotaResponse
) -> Dict[str, Any]:
    captured: Dict[str, Any] = {}

    class FakeSyncClient:
        def get(
            self, url: str, headers: Any = None, params: Any = None, timeout: Any = None
        ) -> Any:
            captured["url"] = url
            captured["headers"] = headers
            captured["params"] = params
            captured["timeout"] = timeout
            return response

    monkeypatch.setattr(http_pool, "get_sync_client", lambda: FakeSyncClient())
    return captured


def test_vertex_quota_windows_from_service_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_adc(monkeypatch)
    captured = install_quota_client(monkeypatch, _QuotaResponse(make_quota_payload(count=8)))
    provider = make_provider({"project_id": "test-project", "models": ["gemini-2.5-flash"]})
    windows, error = provider._fetch_quota_windows("test-project", "ya29.unittesttoken123456")
    assert error == ""
    assert 0 < len(windows) <= 6
    assert windows[0]["limit"] >= 100
    assert windows[0]["current_usage"] == 0.0
    assert windows[0]["percentage"] == 0.0
    assert windows[0]["unit"] == "requests"
    assert captured["timeout"] == 8.0
    assert captured["url"].startswith(
        "https://serviceusage.googleapis.com/v1beta1/projects/test-project/services/"
    )
    assert captured["headers"]["Authorization"].startswith("Bearer ya29.")


def test_vertex_quota_403_degrades_gracefully(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_adc(monkeypatch)
    install_quota_client(monkeypatch, _QuotaResponse({}, status_code=403))
    provider = make_provider({"project_id": "test-project"})
    windows, error = provider._fetch_quota_windows("test-project", "ya29.unittesttoken123456")
    assert windows == ()
    assert "HTTP 403" in error


def test_vertex_quota_timeout_degrades_gracefully(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_adc(monkeypatch)

    class TimeoutClient:
        def get(self, *args: Any, **kwargs: Any) -> Any:
            raise TimeoutError("quota endpoint timeout")

    monkeypatch.setattr(http_pool, "get_sync_client", lambda: TimeoutClient())
    provider = make_provider({"project_id": "test-project"})
    windows, error = provider._fetch_quota_windows("test-project", "ya29.unittesttoken123456")
    assert windows == ()
    assert "unavailable" in error


def test_vertex_hybrid_get_credits_with_grant_and_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_adc(monkeypatch)
    install_quota_client(monkeypatch, _QuotaResponse(make_quota_payload()))
    import botex.providers.analytics as analytics

    monkeypatch.setattr(
        analytics,
        "load_analytics",
        lambda: [
            {"provider": "vertex", "cost_usd": 1.25, "timestamp": "2026-02-10T12:00:00"},
            {"provider": "vertex", "cost_usd": 2.75, "timestamp": "2026-02-12T12:00:00"},
            {"provider": "openrouter", "cost_usd": 99.0, "timestamp": "2026-02-12T12:00:00"},
        ],
    )
    provider = make_provider(
        {
            "project_id": "test-project",
            "location": "global",
            "credit_grant_usd": 10.0,
            "credit_grant_expires_at": "2026-05-01",
            "credit_grant_since": "2026-02-01",
        }
    )
    info = provider.get_credits()
    assert info.supported is True
    assert info.provider == "vertex"
    assert info.usage_usd == 4.0
    assert info.spend_usd == 4.0
    assert info.limit_usd == 10.0
    assert info.limit_remaining_usd == 6.0
    assert info.resets_at == "2026-05-01"
    assert info.units == "usd"
    assert len(info.quota_windows) == 1
    assert info.error is None
    assert "Vertex AI (test-project · global)" == info.label


def test_vertex_credit_grant_since_filters_old_ledger_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_adc(monkeypatch)
    install_quota_client(monkeypatch, _QuotaResponse({}, status_code=403))
    import botex.providers.analytics as analytics

    monkeypatch.setattr(
        analytics,
        "load_analytics",
        lambda: [
            {"provider": "vertex", "cost_usd": 7.0, "timestamp": "2026-01-31T23:59:59"},
            {"provider": "vertex", "cost_usd": 2.0, "timestamp": "2026-02-01T00:00:00"},
        ],
    )
    provider = make_provider(
        {
            "project_id": "test-project",
            "credit_grant_usd": 10.0,
            "credit_grant_since": "2026-02-01",
        }
    )
    info = provider.get_credits()
    assert info.usage_usd == 2.0
    assert info.limit_remaining_usd == 8.0
    assert info.supported is True
    assert info.error is not None and "HTTP 403" in info.error


def test_vertex_get_credits_ignores_malformed_ledger_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_adc(monkeypatch)
    install_quota_client(monkeypatch, _QuotaResponse({}, status_code=403))
    import botex.providers.analytics as analytics

    monkeypatch.setattr(
        analytics,
        "load_analytics",
        lambda: [
            {"provider": "vertex", "cost_usd": "not-a-number", "timestamp": "bad"},
            {"provider": "vertex", "cost_usd": -5.0, "timestamp": "2026-02-01T00:00:00"},
        ],
    )
    provider = make_provider({"project_id": "test-project"})
    info = provider.get_credits()
    assert info.usage_usd == 0.0
    assert info.supported is False


def test_configured_catalog_slugs_handles_dict_models_and_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_fake_adc(monkeypatch, fail=True)
    provider = make_provider(
        {
            "models": {
                "default": "google/gemini-3-flash-preview",
                "coding": "google/gemini-3.1-pro-preview",
                "fast": "gemini-3-flash-preview",
                "ignored_int": 123,
                "ignored_bool": True,
                "ignored_none": None,
                "ignored_empty": "   ",
            },
            "model_fallbacks": {
                "default": ["google/gemini-3.1-pro-preview", "gemini-2.5-flash-lite"],
                "coding": ["google/gemini-3-flash-preview"],
                "fast": "gemini-2.5-pro",
            },
        }
    )
    slugs = provider._configured_catalog_slugs()
    assert slugs == [
        "google/gemini-3-flash-preview",
        "google/gemini-3.1-pro-preview",
        "google/gemini-2.5-flash-lite",
        "google/gemini-2.5-pro",
    ]
    entries = provider.fetch_catalog(api_key="")
    by_id = {entry["id"]: entry for entry in entries}
    assert list(by_id) == slugs
    assert by_id["google/gemini-3-flash-preview"]["pricing"] == {
        "prompt": 0.5,
        "completion": 3.0,
    }
    assert by_id["google/gemini-3.1-pro-preview"]["pricing"] == {
        "prompt": 2.0,
        "completion": 12.0,
    }
    assert by_id["google/gemini-2.5-flash-lite"]["pricing"] == {
        "prompt": 0.1,
        "completion": 0.4,
    }
    assert by_id["google/gemini-2.5-pro"]["pricing"] == {
        "prompt": 1.25,
        "completion": 5.0,
    }


def _make_sku(
    description: str,
    units: str = "0",
    nanos: int = 0,
    *,
    factor: Optional[int] = None,
    unit_desc: str = "",
    currency: str = "USD",
    regions: Optional[List[str]] = None,
) -> Dict[str, Any]:
    expr: Dict[str, Any] = {
        "tieredRates": [
            {
                "startUsageAmount": 0,
                "unitPrice": {
                    "currencyCode": currency,
                    "units": units,
                    "nanos": nanos,
                },
            }
        ]
    }
    if factor is not None:
        expr["baseUnitConversionFactor"] = factor
    if unit_desc:
        expr["usageUnitDescription"] = unit_desc
    sku: Dict[str, Any] = {
        "description": description,
        "pricingInfo": [{"pricingExpression": expr}],
    }
    if regions is not None:
        sku["serviceRegions"] = regions
    return sku


def test_fetch_catalog_uses_billing_catalog_api_with_override_and_fallback_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_fake_adc(monkeypatch)
    calls: List[Dict[str, Any]] = []
    page1_skus = [
        _make_sku(
            "Gemini 3.0 Pro / 3.1 Pro / 3 Pro Image - Text Input - Predictions",
            units="0",
            nanos=2_250_000,
            factor=1000,
        ),
        _make_sku(
            "Gemini 3 Flash Text Input - Predictions",
            units="0",
            nanos=450_000,
            unit_desc="1000 tokens",
        ),
        _make_sku(
            "Gemini 2.5 Flash Lite Text Input - Predictions",
            units="0",
            nanos=120_000,
            factor=1000,
        ),
        # Excluded SKU variants must not pollute standard text prediction pricing
        _make_sku(
            "Gemini 3 Flash Context Caching - Text Input - Predictions",
            units="0",
            nanos=45_000,
            factor=1000,
        ),
        _make_sku(
            "Gemini 3 Flash Batch Text Input - Predictions",
            units="0",
            nanos=225_000,
            factor=1000,
        ),
        _make_sku(
            "Gemini 3.0 Pro / 3.1 Pro Long Context - Text Input - Predictions",
            units="0",
            nanos=4_500_000,
            factor=1000,
        ),
        _make_sku(
            "Gemini 3 Flash Grounded - Text Input - Predictions",
            units="35",
            nanos=0,
            factor=1000,
        ),
    ]
    page2_skus = [
        _make_sku(
            "Gemini 3.0 Pro / 3.1 Pro / 3 Pro Image - Text Output - Predictions",
            units="13",
            nanos=500_000_000,
            factor=1_000_000,
        ),
        _make_sku(
            "Gemini 3 Flash Text Output - Predictions",
            units="2",
            nanos=800_000_000,
            unit_desc="1000000 tokens",
        ),
        _make_sku(
            "Gemini 2.5 Flash-Lite Text Output - Predictions",
            units="0",
            nanos=480_000,
            factor=1000,
        ),
    ]

    class PaginatedBillingClient:
        def get(
            self, url: str, headers: Any = None, params: Any = None, timeout: Any = None
        ) -> Any:
            calls.append({"url": url, "headers": headers, "params": dict(params or {})})
            if (params or {}).get("pageToken") == "page-2":
                return _QuotaResponse({"skus": page2_skus, "nextPageToken": ""})
            return _QuotaResponse({"skus": page1_skus, "nextPageToken": "page-2"})

    monkeypatch.setattr(http_pool, "get_sync_client", lambda: PaginatedBillingClient())
    cfg = {
        "project_id": "test-project",
        "models": {
            "default": "google/gemini-3-flash-preview",
            "coding": "google/gemini-3.1-pro-preview",
        },
        "model_fallbacks": {
            "default": [
                "google/gemini-3-pro",
                "google/gemini-2.5-flash",
                "google/gemini-2.5-flash-lite",
                "google/gemini-2.5-pro",
            ]
        },
        "pricing_overrides": {
            "google/gemini-3-pro": {"input": 1.99, "output": 9.99},
        },
    }
    provider = make_provider(cfg)
    entries = provider.fetch_catalog()
    by_id = {entry["id"]: entry for entry in entries}

    # Two paginated GET calls executed for first load
    assert len(calls) == 2
    assert calls[0]["url"] == (
        "https://cloudbilling.googleapis.com/v1/services/C7E2-9256-1C43/skus"
    )
    assert calls[0]["params"] == {"currencyCode": "USD", "pageSize": 5000}
    assert calls[1]["params"]["pageToken"] == "page-2"

    # 1. Explicit pricing_overrides take highest precedence
    assert by_id["google/gemini-3-pro"]["pricing"] == {"prompt": 1.99, "completion": 9.99}
    # 2. Combined Gemini 3.0 Pro / 3.1 Pro SKU maps onto 3.1-pro-preview
    assert by_id["google/gemini-3.1-pro-preview"]["pricing"] == {
        "prompt": 2.25,
        "completion": 13.5,
    }
    # 3. Gemini 3 Flash SKU maps onto 3-flash-preview
    assert by_id["google/gemini-3-flash-preview"]["pricing"] == {
        "prompt": 0.45,
        "completion": 2.8,
    }
    # 4. Flash-Lite SKU maps to 2.5-flash-lite without polluting 2.5-flash
    assert by_id["google/gemini-2.5-flash-lite"]["pricing"] == {
        "prompt": 0.12,
        "completion": 0.48,
    }
    # 5. Slugs absent from Cloud Billing response fall back to MODEL_PRICING_ESTIMATES
    assert by_id["google/gemini-2.5-flash"]["pricing"] == {"prompt": 0.075, "completion": 0.3}
    assert by_id["google/gemini-2.5-pro"]["pricing"] == {"prompt": 1.25, "completion": 5.0}

    # Second call within 24h hits in-memory cache across provider instances (0 HTTP requests)
    calls.clear()
    second_entries = make_provider(cfg).fetch_catalog()
    assert len(calls) == 0
    assert {e["id"]: e["pricing"] for e in second_entries} == {
        k: v["pricing"] for k, v in by_id.items()
    }

    # HTTP 500 from Cloud Billing API fails open to MODEL_PRICING_ESTIMATES
    VertexAIProvider._clear_billing_caches()

    class FailingBillingClient:
        def get(self, *args: Any, **kwargs: Any) -> Any:
            calls.append({"failed": True})
            return _QuotaResponse({}, status_code=500)

    monkeypatch.setattr(http_pool, "get_sync_client", lambda: FailingBillingClient())
    fallback_entries = make_provider(cfg).fetch_catalog()
    fb_by_id = {entry["id"]: entry for entry in fallback_entries}
    assert len(calls) == 1
    assert fb_by_id["google/gemini-3-pro"]["pricing"] == {"prompt": 1.99, "completion": 9.99}
    assert fb_by_id["google/gemini-3.1-pro-preview"]["pricing"] == {
        "prompt": 2.0,
        "completion": 12.0,
    }
    assert fb_by_id["google/gemini-3-flash-preview"]["pricing"] == {
        "prompt": 0.5,
        "completion": 3.0,
    }

    # Explicit opt-out skips Cloud Billing HTTP lookup completely
    calls.clear()
    opt_out_cfg = {**cfg, "fetch_billing_catalog_prices": False}
    opt_out_entries = make_provider(opt_out_cfg).fetch_catalog()
    assert len(calls) == 0
    assert len(opt_out_entries) == 6


@pytest.mark.parametrize(
    "bad_table",
    [
        "proj.ds.tbl; DROP TABLE x",
        "../bad",
        "BadUpperProj.ds.tbl",
        "proj-123.ds.tbl` WHERE 1=1--",
        "proj-123.ds.tbl\nSELECT 1",
        "short.ds.tbl",
        "proj-123.ds-hyphen.tbl",
        "proj-123.ds.tbl.extra",
    ],
)
def test_billing_export_table_rejects_sql_injection(
    monkeypatch: pytest.MonkeyPatch, bad_table: str
) -> None:
    install_fake_adc(monkeypatch)
    post_calls: List[Any] = []

    class GuardedSyncClient:
        def get(self, *args: Any, **kwargs: Any) -> Any:
            return _QuotaResponse(make_quota_payload())

        def post(self, *args: Any, **kwargs: Any) -> Any:
            post_calls.append((args, kwargs))
            raise AssertionError("BigQuery POST must never be called for invalid table identifier")

    monkeypatch.setattr(http_pool, "get_sync_client", lambda: GuardedSyncClient())
    import botex.providers.analytics as analytics

    monkeypatch.setattr(
        analytics,
        "load_analytics",
        lambda: [{"provider": "vertex", "cost_usd": 1.25, "timestamp": "2026-03-01T00:00:00"}],
    )
    provider = make_provider(
        {
            "project_id": "test-project",
            "billing_export_table": bad_table,
        }
    )
    assert provider._billing_export_table() is None
    info = provider.get_credits()
    assert post_calls == []
    assert info.usage_usd == 1.25
    assert info.raw_data["bigquery_billing"]["available"] is False
    assert "Invalid billing_export_table" in info.raw_data["bigquery_billing"]["error"]
    assert bad_table not in str(info.raw_data)
    assert bad_table not in str(info.error or "")

    # Valid identifier via VERTEX_BILLING_EXPORT_TABLE env var is accepted
    valid_table = "billing-proj-01.billing_export.gcp_billing_export_v1_012345_ABCDEF"
    monkeypatch.setenv("VERTEX_BILLING_EXPORT_TABLE", valid_table)
    env_provider = make_provider({"project_id": "test-project"})
    assert env_provider._billing_export_table() == valid_table


def test_get_credits_reconciles_bigquery_usd_and_preserves_non_usd_separation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_fake_adc(monkeypatch)
    import botex.providers.analytics as analytics

    monkeypatch.setattr(
        analytics,
        "load_analytics",
        lambda: [{"provider": "vertex", "cost_usd": 1.50, "timestamp": "2026-02-15T10:00:00"}],
    )
    bq_state: Dict[str, Any] = {
        "status": 200,
        "payload": {
            "jobComplete": True,
            "rows": [{"f": [{"v": "6.25"}, {"v": "-4.0"}, {"v": "USD"}]}],
        },
        "raise_exc": None,
    }
    post_requests: List[Dict[str, Any]] = []

    class DualSyncClient:
        def get(self, *args: Any, **kwargs: Any) -> Any:
            return _QuotaResponse(make_quota_payload())

        def post(self, url: str, headers: Any = None, json: Any = None, timeout: Any = None) -> Any:
            post_requests.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
            if bq_state["raise_exc"] is not None:
                raise bq_state["raise_exc"]
            return _QuotaResponse(bq_state["payload"], status_code=bq_state["status"])

    monkeypatch.setattr(http_pool, "get_sync_client", lambda: DualSyncClient())
    base_cfg = {
        "project_id": "test-project",
        "location": "global",
        "credit_grant_usd": 10.0,
        "credit_grant_since": "2026-02-01",
        "credit_grant_expires_at": "2026-06-01",
        "billing_export_table": "test-project.billing_ds.gcp_billing_export_v1_012345",
    }

    # 1. USD BigQuery reconciliation populates usage_usd, spend_usd, limit_remaining_usd
    provider = make_provider(base_cfg)
    info_usd = provider.get_credits()
    assert len(post_requests) == 1
    sent = post_requests[0]
    assert (
        sent["url"] == "https://bigquery.googleapis.com/bigquery/v2/projects/test-project/queries"
    )
    assert sent["timeout"] == 10.0
    assert sent["json"]["useLegacySql"] is False
    assert sent["json"]["timeoutMs"] == 9000
    assert sent["json"]["parameterMode"] == "NAMED"
    assert sent["json"]["maximumBytesBilled"] == "100000000"
    assert "`test-project.billing_ds.gcp_billing_export_v1_012345`" in sent["json"]["query"]
    assert (
        "_PARTITIONTIME >= TIMESTAMP_SUB(TIMESTAMP(@since_date), INTERVAL 1 DAY)"
        in (sent["json"]["query"])
    )
    assert "usage_start_time >= TIMESTAMP(@since_date)" in sent["json"]["query"]
    assert "COUNT(DISTINCT currency) <= 1" in sent["json"]["query"]
    param_map = {p["name"]: p["parameterValue"]["value"] for p in sent["json"]["queryParameters"]}
    assert param_map == {"service_desc": "Vertex AI", "since_date": "2026-02-01"}

    assert info_usd.supported is True
    assert info_usd.usage_usd == 6.25
    assert info_usd.spend_usd == 6.25
    assert info_usd.limit_usd == 10.0
    assert info_usd.limit_remaining_usd == 3.75
    assert info_usd.error is None
    assert info_usd.raw_data["ledger"] == {"spend_usd": 1.5}
    assert info_usd.raw_data["bigquery_billing"] == {
        "available": True,
        "gross_cost": 6.25,
        "credits_total": -4.0,
        "net_cost": 2.25,
        "currency": "USD",
        "lag_note": "GCP BigQuery Billing Export lags 1-24h",
    }

    # 2. Second call within 15m hits BigQuery spend cache (0 new POST calls)
    post_requests.clear()
    cached_info = make_provider(base_cfg).get_credits()
    assert post_requests == []
    assert cached_info.usage_usd == 6.25

    # 3. Non-USD currency (e.g. PLN) preserves USD ledger math while exposing native BQ totals
    VertexAIProvider._clear_billing_caches()
    bq_state["payload"] = {
        "jobComplete": True,
        "rows": [{"f": [{"v": "25.5"}, {"v": "-10.25"}, {"v": "PLN"}]}],
    }
    info_pln = make_provider(base_cfg).get_credits()
    assert len(post_requests) == 1
    assert info_pln.usage_usd == 1.5
    assert info_pln.spend_usd == 1.5
    assert info_pln.limit_remaining_usd == 8.5
    assert info_pln.raw_data["bigquery_billing"] == {
        "available": True,
        "gross_cost": 25.5,
        "credits_total": -10.25,
        "net_cost": 15.25,
        "currency": "PLN",
        "lag_note": "GCP BigQuery Billing Export lags 1-24h",
    }

    # 4. HTTP 403 fails open to _ledger_spend_usd() without leaking bearer tokens
    VertexAIProvider._clear_billing_caches()
    post_requests.clear()
    bq_state["status"] = 403
    bq_state["payload"] = {"error": {"message": "Access Denied ya29.secretleak99999"}}
    info_403 = make_provider(base_cfg).get_credits()
    assert info_403.usage_usd == 1.5
    assert info_403.limit_remaining_usd == 8.5
    assert info_403.raw_data["bigquery_billing"]["available"] is False
    assert "HTTP 403" in info_403.raw_data["bigquery_billing"]["error"]
    assert "ya29." not in str(info_403.raw_data)
    assert "ya29." not in str(info_403.error or "")

    # 5. Network timeout fails open to _ledger_spend_usd()
    VertexAIProvider._clear_billing_caches()
    bq_state["status"] = 200
    bq_state["raise_exc"] = TimeoutError("bq query timed out ya29.secretleak99999")
    info_timeout = make_provider(base_cfg).get_credits()
    assert info_timeout.usage_usd == 1.5
    assert info_timeout.raw_data["bigquery_billing"] == {
        "available": False,
        "error": "Vertex BigQuery billing lookup unavailable (TimeoutError)",
    }
    assert "ya29." not in str(info_timeout.error or "")

    # 6. Multi-currency table ('MIXED') preserves USD ledger math without summing foreign currency
    VertexAIProvider._clear_billing_caches()
    bq_state["raise_exc"] = None
    bq_state["payload"] = {
        "jobComplete": True,
        "rows": [{"f": [{"v": "410.0"}, {"v": "-5.0"}, {"v": "MIXED"}]}],
    }
    info_mixed = make_provider(base_cfg).get_credits()
    assert info_mixed.usage_usd == 1.5
    assert info_mixed.limit_remaining_usd == 8.5
    assert info_mixed.raw_data["bigquery_billing"]["currency"] == "MIXED"
    assert info_mixed.raw_data["bigquery_billing"]["gross_cost"] == 410.0

    # 7. HTTP 200 with BigQuery inline errors fails open without caching fake $0 spend
    VertexAIProvider._clear_billing_caches()
    post_requests.clear()
    bq_state["payload"] = {
        "jobComplete": True,
        "errors": [{"reason": "billingTierLimitExceeded", "message": "secret ya29.leak"}],
    }
    info_inline_err = make_provider(base_cfg).get_credits()
    assert info_inline_err.usage_usd == 1.5
    assert info_inline_err.raw_data["bigquery_billing"] == {
        "available": False,
        "error": "Vertex BigQuery billing lookup unavailable (query error)",
    }
    assert "ya29." not in str(info_inline_err.raw_data)
    # Not cached: immediate retry issues a new POST
    make_provider(base_cfg).get_credits()
    assert len(post_requests) == 2

    # 8. Custom non-export view omits _PARTITIONTIME; timezone offset normalizes to UTC date;
    #    malformed trailing garbage on credit_grant_since is rejected cleanly.
    VertexAIProvider._clear_billing_caches()
    post_requests.clear()
    bq_state["payload"] = {
        "jobComplete": True,
        "rows": [{"f": [{"v": "3.0"}, {"v": "0"}, {"v": "USD"}]}],
    }
    custom_cfg = {
        **base_cfg,
        "billing_export_table": "test-project.billing_ds.curated_billing_view",
        "credit_grant_since": "2026-02-01T01:00:00+05:00",
    }
    custom_prov = make_provider(custom_cfg)
    assert custom_prov.wallet_cache_identity() == (
        "test-project:global:test-project.billing_ds.curated_billing_view"
    )
    info_custom = custom_prov.get_credits()
    assert info_custom.usage_usd == 3.0
    assert "_PARTITIONTIME" not in post_requests[0]["json"]["query"]
    custom_params = {
        p["name"]: p["parameterValue"]["value"] for p in post_requests[0]["json"]["queryParameters"]
    }
    assert custom_params["since_date"] == "2026-01-31"

    VertexAIProvider._clear_billing_caches()
    post_requests.clear()
    bad_since_cfg = {**custom_cfg, "credit_grant_since": "2026-02-01garbage"}
    make_provider(bad_since_cfg).get_credits()
    assert "since_date" not in post_requests[0]["json"]["query"]


def test_billing_catalog_edge_cases_and_explicit_empty_api_key_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creds = install_fake_adc(monkeypatch, FakeAdcCredentials(valid=False))
    http_calls: List[Any] = []

    class UnexpectedHttpClient:
        def get(self, *args: Any, **kwargs: Any) -> Any:
            http_calls.append(("GET", args, kwargs))
            return _QuotaResponse({"skus": []})

    monkeypatch.setattr(http_pool, "get_sync_client", lambda: UnexpectedHttpClient())

    # Explicit api_key="" must NOT refresh ambient ADC credentials or fire HTTP calls
    prov = make_provider(
        {"project_id": "test-project", "models": {"default": "google/gemini-3-flash-preview"}}
    )
    offline_entries = prov.fetch_catalog(api_key="")
    assert offline_entries[0]["pricing"] == {"prompt": 0.5, "completion": 3.0}
    assert creds.refresh_count == 0
    assert http_calls == []

    no_key_credits = prov.get_credits(api_key="")
    assert no_key_credits.supported is False
    assert creds.refresh_count == 0
    assert http_calls == []

    # Empty SKU list response must NOT poison the 24h billing catalog cache
    prov.fetch_catalog(api_key="ya29.ephemeral")
    assert len(http_calls) == 1
    prov.fetch_catalog(api_key="ya29.ephemeral")
    assert len(http_calls) == 2

    # Multi-tier unsorted tieredRates, Deferred/Provisioned exclusion, standalone Image exclusion,
    # Thinking vs standard tie-break, non-US region fallback, single-token count, and char exclusion
    edge_skus = [
        # Unsorted multi-tier: free tier ($0 @ 0), paid tier ($0.55/1M @ 100), high tier ($1.10/1M @ 200k)
        {
            "description": "Gemini 3 Flash Text Input - Predictions",
            "serviceRegions": ["europe-west4"],
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnit": "1k",
                        "baseUnitConversionFactor": 1000,
                        "tieredRates": [
                            {
                                "startUsageAmount": 200000,
                                "unitPrice": {
                                    "currencyCode": "USD",
                                    "units": "0",
                                    "nanos": 1_100_000,
                                },
                            },
                            {
                                "startUsageAmount": 0,
                                "unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 0},
                            },
                            {
                                "startUsageAmount": 100,
                                "unitPrice": {
                                    "currencyCode": "USD",
                                    "units": "0",
                                    "nanos": 550_000,
                                },
                            },
                        ],
                    }
                }
            ],
        },
        # Discounted Deferred & Provisioned SKUs must be excluded even at global rank
        _make_sku(
            "Gemini 3 Flash Text Input Deferred - Predictions",
            units="0",
            nanos=200_000,
            factor=1000,
            regions=["global"],
        ),
        _make_sku(
            "Gemini 3 Flash Provisioned Text Input - Predictions",
            units="9",
            nanos=0,
            factor=1000,
            regions=["global"],
        ),
        # Standalone Image models must not overwrite text-model slugs
        _make_sku(
            "Gemini 2.5 Flash Image - Text Input - Predictions",
            units="0",
            nanos=990_000,
            factor=1000,
            regions=["global"],
        ),
        _make_sku(
            "Gemini 3 Pro Image - Text Input - Predictions",
            units="0",
            nanos=9_990_000,
            factor=1000,
            regions=["global"],
        ),
        # Thinking SKU appearing BEFORE standard Text Output SKU at identical region rank
        _make_sku(
            "Gemini 2.5 Flash Thinking Text Output - Predictions",
            units="0",
            nanos=3_500_000,
            factor=1000,
            regions=["global"],
        ),
        _make_sku(
            "Gemini 2.5 Flash Text Output - Predictions",
            units="0",
            nanos=2_500_000,
            factor=1000,
            regions=["global"],
        ),
        # Single-token usageUnit="count" without baseUnitConversionFactor ($0.0000003/tok -> $0.30/1M)
        {
            "description": "Gemini 2.5 Flash Text Input - Predictions",
            "serviceRegions": ["global"],
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnit": "count",
                        "usageUnitDescription": "token",
                        "tieredRates": [
                            {
                                "startUsageAmount": 0,
                                "unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 300},
                            }
                        ],
                    }
                }
            ],
        },
        # Legacy character-billed SKU must be ignored
        _make_sku(
            "Gemini 2.5 Pro Text Input - Predictions",
            units="0",
            nanos=1_250_000,
            unit_desc="1000 characters",
            regions=["global"],
        ),
    ]
    parsed = VertexAIProvider._parse_billing_catalog_prices(edge_skus)
    assert parsed["google/gemini-3-flash"]["prompt"] == 0.55
    assert parsed["google/gemini-2.5-flash"] == {"prompt": 0.3, "completion": 2.5}
    assert "google/gemini-3-pro" not in parsed
    assert "google/gemini-2.5-pro" not in parsed


def test_vertex_catalog_integrates_with_model_catalog_without_unit_inflation(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_adc(monkeypatch)
    import botex.providers.analytics as analytics
    import botex.providers.catalog as catalog_mod
    import botex.server.config as server_cfg
    from botex.providers.analytics import _lookup_pricing_per_m, calculate_cost_usd
    from botex.providers.catalog import ModelCatalog, get_consolidated_models

    # Mock distinct Cloud Billing rates ($0.44 / $2.66 != MODEL_PRICING_ESTIMATES $0.50 / $3.00)
    billing_skus = [
        _make_sku(
            "Gemini 3 Flash Text Input - Predictions",
            units="0",
            nanos=440_000,
            factor=1000,
        ),
        _make_sku(
            "Gemini 3 Flash Text Output - Predictions",
            units="0",
            nanos=2_660_000,
            factor=1000,
        ),
    ]

    class LiveBillingClient:
        def get(self, *args: Any, **kwargs: Any) -> Any:
            return _QuotaResponse({"skus": billing_skus, "nextPageToken": ""})

    monkeypatch.setattr(http_pool, "get_sync_client", lambda: LiveBillingClient())
    cache_path = tmp_path / ".model_pricing.json"
    monkeypatch.setattr(server_cfg, "catalog_cache_file", lambda: cache_path)
    monkeypatch.setattr(catalog_mod, "catalog_cache_file", lambda: cache_path)
    monkeypatch.setattr(analytics, "_PRICING_CACHE", None, raising=False)

    cfg = {
        "project_id": "test-project",
        "models": {
            "default": "google/gemini-3-flash-preview",
            "coding": "google/gemini-3.1-pro-preview",
        },
        "model_fallbacks": {
            "default": ["google/gemini-3.1-pro-preview", "google/gemini-2.5-flash"],
        },
        "pricing_overrides": {
            # Bare slug override + invalid bool/NaN/negative entries that must not poison live/estimate rates
            "gemini-2.5-flash": {"input": 0.19, "output": 0.79},
            "google/gemini-3-flash-preview": {"input": False, "output": float("nan")},
            "google/gemini-3.1-pro-preview": {"input": -5.0, "output": float("inf")},
        },
        "capabilities": {
            "google/gemini-3-flash-preview": {
                "supports_tools": True,
                "context_length": 1048576,
            },
            "google/gemini-3.1-pro-preview": {
                "supports_tools": True,
                "context_length": 1048576,
            },
        },
    }
    provider = make_provider(cfg)
    cat = ModelCatalog(
        provider_name="vertex",
        provider=provider,
        provider_cfg=cfg,
        cache_file=cache_path,
    )
    loaded = cat.load(force_refresh=True)
    assert loaded["google/gemini-3-flash-preview"].prompt_price_per_m == 0.44
    assert loaded["google/gemini-3-flash-preview"].completion_price_per_m == 2.66
    assert loaded["google/gemini-3.1-pro-preview"].prompt_price_per_m == 2.0
    assert loaded["google/gemini-3.1-pro-preview"].completion_price_per_m == 12.0
    assert loaded["google/gemini-2.5-flash"].prompt_price_per_m == 0.19
    assert loaded["google/gemini-2.5-flash"].completion_price_per_m == 0.79

    resolved_rates, is_catalog = _lookup_pricing_per_m(
        "google/gemini-3-flash-preview", provider_name="vertex"
    )
    assert is_catalog is True
    assert resolved_rates == {"prompt": 0.44, "completion": 2.66}
    assert (
        calculate_cost_usd(
            "google/gemini-3-flash-preview", 1_000_000, 1_000_000, provider_name="vertex"
        )
        == 3.1
    )

    consolidated = get_consolidated_models(
        providers=("vertex",),
        config={"providers": {"vertex": cfg}},
        cache_file=cache_path,
        force_refresh=True,
    )
    cons_by_id = {m["id"]: m for m in consolidated}
    assert cons_by_id["google/gemini-3-flash-preview"]["is_free"] is False
    assert cons_by_id["google/gemini-3-flash-preview"]["pricing"] == {
        "prompt_per_m": 0.44,
        "completion_per_m": 2.66,
    }
    assert cons_by_id["google/gemini-2.5-flash"]["pricing"] == {
        "prompt_per_m": 0.19,
        "completion_per_m": 0.79,
    }
