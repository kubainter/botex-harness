# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Recorded provider rejection payloads for failure-injection tests.

Strings mirror the production triage evidence behind plan 001 WS2/WS3-min
(groq 413 ITPM ceiling, google 429 daily-quota window, openrouter-free 403
content-filter denial) so parser tests and engine injection tests share one
source of truth instead of re-typing drifting approximations.
"""

from __future__ import annotations


class FakeProviderError(Exception):
    """Minimal stand-in for openai.APIStatusError: carries ``status_code``
    so ``classify_api_error`` maps it exactly like a real SDK exception."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


# Groq rejects oversized prompts with HTTP 413 and an ITPM limit pair.
GROQ_413_ITPM_MESSAGE = (
    "Error code: 413 - {'error': {'message': 'Request too large for model "
    "`openai/gpt-oss-20b` on input tokens per minute (ITPM): Limit 8000, "
    "Requested 8493. Please reduce your message size and try again.', "
    "'type': 'tokens', 'code': 'rate_limit_exceeded'}}"
)
GROQ_413_ITPM = FakeProviderError(413, GROQ_413_ITPM_MESSAGE)

# Google free-tier daily quota: "quota" wording plus a compound retry hint.
GOOGLE_429_DAILY_QUOTA_MESSAGE = (
    "Error code: 429 - {'error': {'code': 429, 'message': 'Quota exceeded "
    "for metric: generativelanguage.googleapis.com/generate_content_free_"
    "tier_requests, limit: 20, model: gemini-2.5-flash. Please retry in "
    "18h5m32s.', 'status': 'RESOURCE_EXHAUSTED'}}"
)
GOOGLE_429_DAILY_QUOTA = FakeProviderError(429, GOOGLE_429_DAILY_QUOTA_MESSAGE)

# Short sliding-window 429 (per-minute TPM) — must NOT open a daily ban.
GROQ_429_TPM_MESSAGE = (
    "Error code: 429 - {'error': {'message': 'Rate limit reached for model "
    "`openai/gpt-oss-120b` on tokens per minute (TPM): Limit 8000, "
    "Requested 9102. Please try again in 4.2s.', 'type': 'tokens', "
    "'code': 'rate_limit_exceeded'}}"
)
GROQ_429_TPM = FakeProviderError(429, GROQ_429_TPM_MESSAGE)

# OpenRouter-free content-filter 403 on tool-call redaction.
OPENROUTER_FREE_403_CONTENT_FILTER_MESSAGE = (
    "Error code: 403 - {'error': {'message': 'Request blocked by content "
    "filter: Content filter redaction would produce invalid tool call "
    "arguments. Please adjust your prompt.', 'code': 403}}"
)
OPENROUTER_FREE_403_CONTENT_FILTER = FakeProviderError(
    403, OPENROUTER_FREE_403_CONTENT_FILTER_MESSAGE
)

FIXTURES = {
    "groq_413_itpm": GROQ_413_ITPM,
    "google_429_daily_quota": GOOGLE_429_DAILY_QUOTA,
    "groq_429_tpm": GROQ_429_TPM,
    "openrouter_free_403_content_filter": OPENROUTER_FREE_403_CONTENT_FILTER,
}
