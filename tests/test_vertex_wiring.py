# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Unit tests for Plan 078 Stage 1B: generic live pricing, prompt cache, analytics, config, and failover."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

from botex.providers import analytics, catalog, pricing, prompt_cache
from botex.server.config import load_config, normalize_provider_name


def test_vertex_prompt_cache_uses_implicit_gemini():
    assert "vertex" in prompt_cache.IMPLICIT_PROVIDERS
    assert "vertexai" in prompt_cache.IMPLICIT_PROVIDERS
    assert "vertex-ai" in prompt_cache.IMPLICIT_PROVIDERS
    assert prompt_cache._provider_family("vertex") == "gemini"
    assert prompt_cache._provider_family("vertex-ai") == "gemini"
    policy = prompt_cache.resolve_policy("google/gemini-2.5-flash", "vertex", False)
    assert policy.mode == "implicit"
    assert policy.enabled is True


def test_vertex_is_not_free_in_analytics():
    assert analytics.is_free_model("google/gemini-2.5-flash", {}, "vertex") is False
    assert analytics.is_free_model("gemini-2.5-flash", {}, "vertex") is False
    # Free AI Studio remains free.
    assert analytics.is_free_model("gemini-2.5-flash", {}, "google") is True


def test_analytics_catalog_cache_pricing_matches_google_prefix(tmp_path: Path, monkeypatch):
    cache_file = tmp_path / ".model_pricing.json"
    cache_file.write_text(
        json.dumps(
            {
                "catalogs": {
                    "openrouter": {
                        "catalog": {
                            "google/gemini-2.5-flash": {
                                "prompt_price_per_m": 0.15,
                                "completion_price_per_m": 0.60,
                            }
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("botex.config.catalog_cache_file", lambda: cache_file)
    res_prefixed = analytics._catalog_cache_pricing("google/gemini-2.5-flash")
    res_bare = analytics._catalog_cache_pricing("gemini-2.5-flash")
    assert res_prefixed == {"prompt": 0.15, "completion": 0.60}
    assert res_bare == {"prompt": 0.15, "completion": 0.60}


def test_pricing_falls_back_to_reference_catalog_for_any_paid_provider():
    calls = []

    def fake_load_catalog(base_url: str, api_key: str = "", ttl_hours: float = 24.0):
        calls.append(base_url)
        if base_url == pricing.REFERENCE_PRICING_CATALOG_URL:
            return {"google/gemini-2.5-flash": {"input": 0.15, "output": 0.60, "tools": True}}
        return {}

    with patch.object(pricing, "load_catalog", side_effect=fake_load_catalog):
        # Vertex AI has no static base_url in config -> falls back to reference catalog.
        ok, msg = pricing.check_model_price(
            model="google/gemini-2.5-flash",
            provider_cfg={"auth_mode": "adc"},
            pricing_cfg={"enabled": True, "max_input_per_mtok": 2.0, "max_output_per_mtok": 4.0},
            provider_name="vertex",
        )
        assert ok is True
        assert msg == ""
        assert calls == [pricing.REFERENCE_PRICING_CATALOG_URL]

        # Generic paid provider whose own /models has no prices -> falls back to reference catalog
        # and enforces the price cap.
        calls.clear()
        ok_cap, msg_cap = pricing.check_model_price(
            model="gemini-2.5-flash",
            provider_cfg={"base_url": "https://custom-paid.example/v1"},
            pricing_cfg={"enabled": True, "max_input_per_mtok": 0.10, "max_output_per_mtok": 4.0},
            provider_name="custom-paid",
        )
        assert ok_cap is False
        assert "PRICE BLOCK" in msg_cap
        assert calls == ["https://custom-paid.example/v1", pricing.REFERENCE_PRICING_CATALOG_URL]


def test_pricing_overrides_take_precedence_over_reference_catalog():
    with patch.object(pricing, "load_catalog") as mock_load:
        ok, msg = pricing.check_model_price(
            model="google/gemini-2.5-flash",
            provider_cfg={
                "auth_mode": "adc",
                "pricing_overrides": {"google/gemini-2.5-flash": {"input": 5.0, "output": 10.0}},
            },
            pricing_cfg={"enabled": True, "max_input_per_mtok": 2.0, "max_output_per_mtok": 4.0},
            provider_name="vertex",
        )
        assert ok is False
        assert "PRICE BLOCK" in msg
        mock_load.assert_not_called()


def test_vertex_aliases_and_config_structure():
    for alias in ("vertex", "vertexai", "vertex-ai", "vertex_ai", "google-vertex", "gcp-vertex"):
        assert normalize_provider_name(alias) == "vertex"
    assert catalog._VALID_PROVIDERS_MAP["vertex"] == "vertex"
    assert catalog._VALID_PROVIDERS_MAP["vertex-ai"] == "vertex"

    cfg = load_config()
    vertex_cfg = cfg["providers"]["vertex"]
    assert vertex_cfg["auth_mode"] == "adc"
    assert vertex_cfg["location"] == "global"
    assert vertex_cfg["allow_as_fallback"] is False
    assert "pricing_overrides" not in vertex_cfg
    assert "vertex" in cfg["rate_limits"]
    for free_prov in ("google", "nvidia", "groq", "cloudflare", "openrouter-free"):
        fbs = cfg["provider_fallbacks"][free_prov]
        assert "vertex" in fbs
        assert fbs.index("vertex") < fbs.index("openrouter")


def test_engine_adc_config_error_message(tmp_path: Path, monkeypatch):
    from botex.core import engine

    monkeypatch.setattr(engine, "resolve_api_key", lambda *a, **kw: "")
    res = asyncio.run(
        engine._run_botex_task_once_impl(
            task="ping",
            workspace_dir=str(tmp_path),
            provider="vertex",
            model="google/gemini-2.5-flash",
            api_key=None,
            task_id="t-adc-missing",
            allow_expensive_model=True,
        )
    )
    assert res["ok"] is False
    assert res["status"] == "CONFIG_ERROR"
    assert "GOOGLE_APPLICATION_CREDENTIALS" in res["message"]
    assert "GOOGLE_CLOUD_PROJECT" in res["message"]
