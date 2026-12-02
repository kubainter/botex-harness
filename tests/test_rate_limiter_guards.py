# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""WS2/WS3-min: observed per-(provider, model) guards in ProviderRateLimiter."""

import time

import pytest

import provider_error_fixtures as fx
from botex.providers.rate_limiter import (
    ProviderRateLimiter,
    _is_content_filter_denial,
    _model_family_prefix,
    _parse_retry_delay_s,
    _parse_token_ceiling,
)


def test_parse_token_ceiling_requires_limit_requested_pair():
    assert _parse_token_ceiling(fx.GROQ_413_ITPM_MESSAGE) == 8000
    assert _parse_token_ceiling(fx.GROQ_429_TPM_MESSAGE) == 8000
    # Google daily-quota text has a bare "limit: 20" but no TPM context.
    assert _parse_token_ceiling(fx.GOOGLE_429_DAILY_QUOTA_MESSAGE) is None
    assert _parse_token_ceiling("rate limit reached, slow down") is None
    assert _parse_token_ceiling("") is None


def test_parse_retry_delay_compound_units():
    assert _parse_retry_delay_s("Please retry in 18h5m32s.") == pytest.approx(65132.0, abs=0.5)
    assert _parse_retry_delay_s("Please try again in 4.2s.") == pytest.approx(4.2, abs=0.01)
    assert _parse_retry_delay_s("no hint here") is None
    assert _parse_retry_delay_s("") is None


def test_content_filter_and_family_prefix():
    assert _is_content_filter_denial(fx.OPENROUTER_FREE_403_CONTENT_FILTER_MESSAGE)
    assert not _is_content_filter_denial(fx.GROQ_413_ITPM_MESSAGE)
    assert _model_family_prefix("nvidia/nemotron-3.5-lightning:free") == "nvidia/nemotron"
    assert _model_family_prefix("openai/gpt-oss-120b") == "openai/gpt-oss"


def test_observe_413_records_ceiling_and_budget_skip():
    lim = ProviderRateLimiter({"groq": {"tpm": 100000}}, state_path=None)
    lim.observe_error(
        "groq",
        "openai/gpt-oss-20b",
        fx.GROQ_413_ITPM_MESSAGE,
        est_tokens=9000,
        failure_kind="provider_error",
    )
    # Observed 8000 ceiling beats the configured 100000 tpm.
    assert lim.preflight_skip("groq", "openai/gpt-oss-20b", 9000) == "budget"
    assert lim.preflight_skip("groq", "openai/gpt-oss-20b", 7000) is None
    # Guards are per-model: a sibling groq model is unaffected.
    assert lim.preflight_skip("groq", "openai/gpt-oss-120b", 9000) is None


def test_observe_daily_quota_opens_quota_reset():
    lim = ProviderRateLimiter({}, state_path=None)
    lim.observe_error(
        "google",
        "gemini-2.5-flash",
        fx.GOOGLE_429_DAILY_QUOTA_MESSAGE,
        est_tokens=5000,
        failure_kind="provider_rate_limited",
    )
    assert lim.preflight_skip("google", "gemini-2.5-flash", 5000) == "quota-reset"
    assert lim.preflight_skip("google", "gemini-2.5-pro", 5000) is None


def test_observe_sliding_429_opens_cooldown_not_quota():
    lim = ProviderRateLimiter({}, state_path=None)
    lim.observe_error(
        "groq",
        "openai/gpt-oss-120b",
        fx.GROQ_429_TPM_MESSAGE,
        est_tokens=100,
        failure_kind="provider_rate_limited",
    )
    # 4.2s retry hint is a sliding window — cooldown wins over budget check.
    assert lim.preflight_skip("groq", "openai/gpt-oss-120b", 100) == "cooldown"


def test_observe_content_filter_skips_family_above_threshold():
    lim = ProviderRateLimiter({}, state_path=None)
    lim.observe_error(
        "openrouter-free",
        "nvidia/nemotron-3.5-lightning:free",
        fx.OPENROUTER_FREE_403_CONTENT_FILTER_MESSAGE,
        est_tokens=60000,
        failure_kind="provider_policy_denied",
    )
    assert (
        lim.preflight_skip("openrouter-free", "nvidia/nemotron-3.5-lightning:free", 60000)
        == "content-filter"
    )
    # Sibling variant shares the family guard.
    assert (
        lim.preflight_skip("openrouter-free", "nvidia/nemotron-3.5-lightning-30b:free", 60000)
        == "content-filter"
    )
    # Below the observed threshold the candidate still runs.
    assert (
        lim.preflight_skip("openrouter-free", "nvidia/nemotron-3.5-lightning:free", 30000) is None
    )


def test_content_filter_ignored_for_non_policy_kind():
    lim = ProviderRateLimiter({}, state_path=None)
    lim.observe_error(
        "openrouter-free",
        "nvidia/nemotron-3.5-lightning:free",
        fx.OPENROUTER_FREE_403_CONTENT_FILTER_MESSAGE,
        est_tokens=60000,
        failure_kind="provider_error",
    )
    assert (
        lim.preflight_skip("openrouter-free", "nvidia/nemotron-3.5-lightning:free", 60000) is None
    )


def test_guards_survive_restart_via_state_file(tmp_path):
    state = tmp_path / "rate_limits_state.json"
    lim = ProviderRateLimiter({}, state_path=state)
    lim.observe_error(
        "groq",
        "openai/gpt-oss-20b",
        fx.GROQ_413_ITPM_MESSAGE,
        est_tokens=9000,
        failure_kind="provider_error",
    )
    restored = ProviderRateLimiter({}, state_path=state)
    assert restored.preflight_skip("groq", "openai/gpt-oss-20b", 9000) == "budget"


def test_preflight_skip_degenerate_inputs():
    lim = ProviderRateLimiter({}, state_path=None)
    assert lim.preflight_skip("", "model", 100) is None
    assert lim.preflight_skip("groq", "", 100) is None
    assert lim.preflight_skip("groq", "some-model", 0) is None
    # Cooldown timestamps are wall-clock; a far-future record still skips.
    lim._model_guards["groq|m"] = {"cooldown_until": time.time() + 60, "updated_at": time.time()}
    assert lim.preflight_skip("groq", "m", 10) == "cooldown"
