# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Regression tests for `:free` and ZDR policy gates on model_fallbacks."""

from __future__ import annotations

import copy

import pytest

from botex.server import config as botex_config


def _patch_cfg(monkeypatch: pytest.MonkeyPatch, providers: dict) -> None:
    base = copy.deepcopy(botex_config.load_config())
    base["providers"] = providers
    base.setdefault("engine", {})["pinned_failover"] = "provider_errors"
    monkeypatch.setattr(botex_config, "load_config", lambda reload=False: base)


def test_openrouter_free_drops_paid_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_cfg(
        monkeypatch,
        {
            "openrouter-free": {
                "base_url": "https://openrouter.ai/api/v1",
                "models": {"default": "nvidia/nemotron:free"},
                "model_fallbacks": {
                    "default": [
                        "anthropic/claude-3.7-sonnet",
                        "meta-llama/llama-3.3-70b-instruct:free",
                    ]
                },
            }
        },
    )
    cands = botex_config.resolve_model_candidates("", "default", "openrouter-free")
    assert cands == ["nvidia/nemotron:free", "meta-llama/llama-3.3-70b-instruct:free"]


def test_openrouter_zdr_drops_non_zdr_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_cfg(
        monkeypatch,
        {
            "openrouter": {
                "base_url": "https://openrouter.ai/api/v1",
                "zdr": {"enabled": True, "deny_patterns": [":free", "openrouter/free"]},
                "models": {"default": "anthropic/claude-3.7-sonnet"},
                "model_fallbacks": {
                    "default": [
                        "meta-llama/llama-3.3-70b-instruct:free",
                        "openrouter/free",
                        "openai/gpt-4.1-mini",
                    ]
                },
            }
        },
    )
    cands = botex_config.resolve_model_candidates("", "default", "openrouter")
    assert cands == ["anthropic/claude-3.7-sonnet", "openai/gpt-4.1-mini"]


def test_openrouter_allow_non_zdr_opt_in_keeps_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_cfg(
        monkeypatch,
        {
            "openrouter": {
                "base_url": "https://openrouter.ai/api/v1",
                "zdr": {"enabled": True, "deny_patterns": [":free", "openrouter/free"]},
                "models": {"default": "anthropic/claude-3.7-sonnet"},
                "model_fallbacks": {
                    "default": [
                        "meta-llama/llama-3.3-70b-instruct:free",
                        "openai/gpt-4.1-mini",
                    ]
                },
            }
        },
    )
    cands = botex_config.resolve_model_candidates("", "default", "openrouter", allow_non_zdr=True)
    assert cands == [
        "anthropic/claude-3.7-sonnet",
        "meta-llama/llama-3.3-70b-instruct:free",
        "openai/gpt-4.1-mini",
    ]


def test_vertex_and_google_valid_fallbacks_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_cfg(
        monkeypatch,
        {
            "vertex": {
                "base_url": "https://aiplatform.googleapis.com/v1",
                "models": {"default": "gemini-2.5-pro"},
                "model_fallbacks": {"default": ["gemini-2.5-flash", "gemini-2.5-flash-lite"]},
            },
            "google": {
                "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                "models": {"default": "gemini-2.5-flash"},
                "model_fallbacks": {"default": ["gemini-2.5-flash-lite"]},
            },
        },
    )
    assert botex_config.resolve_model_candidates("", "default", "vertex") == [
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    ]
    assert botex_config.resolve_model_candidates("", "default", "google") == [
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    ]


def test_pinned_sibling_fallbacks_enforce_free_and_zdr(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_cfg(
        monkeypatch,
        {
            "openrouter-free": {
                "base_url": "https://openrouter.ai/api/v1",
                "models": {"default": "nvidia/nemotron:free"},
                "model_fallbacks": {
                    "default": ["paid/smuggled-model", "good/sibling:free"],
                },
            },
            "openrouter": {
                "base_url": "https://openrouter.ai/api/v1",
                "zdr": {"enabled": True, "deny_patterns": [":free", "openrouter/free"]},
                "models": {"default": "anthropic/claude-3.7-sonnet"},
                "model_fallbacks": {
                    "default": ["smuggled/non-zdr:free", "openai/gpt-4.1-mini"],
                },
            },
        },
    )
    # Stub offline catalog cost classification so only the policy gate decides
    monkeypatch.setattr(botex_config, "_catalog_cost_class", lambda _p, _m: "free")

    free_sibs = botex_config.resolve_pinned_fallback_candidates(
        "openrouter-free", "default", "nvidia/nemotron:free"
    )
    assert free_sibs == ["good/sibling:free"]

    zdr_sibs = botex_config.resolve_pinned_fallback_candidates(
        "openrouter", "default", "anthropic/claude-3.7-sonnet"
    )
    assert zdr_sibs == ["openai/gpt-4.1-mini"]

    zdr_opt_in = botex_config.resolve_pinned_fallback_candidates(
        "openrouter", "default", "anthropic/claude-3.7-sonnet", allow_non_zdr=True
    )
    assert zdr_opt_in == ["smuggled/non-zdr:free", "openai/gpt-4.1-mini"]


def test_require_free_flag_enforces_free_suffix(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_cfg(
        monkeypatch,
        {
            "custom-free": {
                "base_url": "https://openrouter.ai/api/v1",
                "require_free": True,
                "models": {"default": "vendor/base:free"},
                "model_fallbacks": {"default": ["vendor/paid", "vendor/alt:free"]},
            }
        },
    )
    cands = botex_config.resolve_model_candidates("", "default", "custom-free")
    assert cands == ["vendor/base:free", "vendor/alt:free"]


def test_custom_zdr_provider_and_explicit_model_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_cfg(
        monkeypatch,
        {
            "custom-zdr": {
                "base_url": "https://example.invalid/v1",
                "zdr": {"enabled": True, "deny_patterns": [":free"]},
                "models": {"default": "vendor/zdr-primary"},
                "model_fallbacks": {"default": ["vendor/leak:free", "vendor/zdr-alt"]},
            }
        },
    )
    assert botex_config.resolve_model_candidates("", "default", "custom-zdr") == [
        "vendor/zdr-primary",
        "vendor/zdr-alt",
    ]
    # Explicit operator model override stays untouched
    assert botex_config.resolve_model_candidates(
        "vendor/explicit-slug", "default", "custom-zdr"
    ) == ["vendor/explicit-slug"]
