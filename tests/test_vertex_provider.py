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
