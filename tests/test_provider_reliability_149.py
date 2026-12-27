# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Plan 149 regression tests: strict wire normalizer, status-aware rate
limiter guards, NVIDIA catalog cleanup, and tri-state tool capability."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

import botex.providers.benchmarks as benchmarks
from botex.providers.catalog import (
    FREE_TIER_FAILOVER_CHAIN,
    ModelCatalog,
    _ACTIVE_NVIDIA_MODELS,
    _KNOWN_DISPLAY_NAMES,
    get_consolidated_models,
)
from botex.providers.providers import BaseProvider, normalize_strict_messages
from botex.providers.rate_limiter import ProviderRateLimiter

from test_chat import MockChunk, MockDeltaToolCall, MockOpenAIClient
from botex.chat import ChatSession, stream_chat_turn


# ---------------------------------------------------------------------------
# normalize_strict_messages — Cloudflare Workers AI wire shapes
# ---------------------------------------------------------------------------


def test_normalize_strict_passthrough_for_non_strict_provider():
    messages = [{"role": "assistant", "tool_calls": [{"id": "c1"}]}]
    out = normalize_strict_messages("openrouter", messages)
    assert out is messages
    out = normalize_strict_messages("nvidia", messages)
    assert out is messages
    out = normalize_strict_messages("", messages)
    assert out is messages


def test_normalize_strict_fills_empty_content_on_tool_call_turn():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "do it"},
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "{}"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_2", "type": "function", "function": {"name": "g", "arguments": "{}"}}
            ],
        },
    ]
    out = normalize_strict_messages("cloudflare", messages)
    assert out is not messages
    assert out[2]["content"] == ""
    assert out[4]["content"] == ""
    # Caller dicts are untouched.
    assert "content" not in messages[2]
    assert messages[4]["content"] is None
    # Assistant message with plain string content is left alone.
    assert out[0]["content"] == "sys"


@pytest.mark.parametrize("alias", ["workers-ai", "workers_ai", "cf-workers-ai"])
def test_normalize_strict_alias_detection(alias: str):
    messages = [{"role": "assistant", "tool_calls": [{"id": "c1"}]}]
    out = normalize_strict_messages(alias, messages)
    assert out[0]["content"] == ""


def test_normalize_strict_unwraps_single_text_part():
    messages = [
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "hello"}],
            "tool_calls": [{"id": "c1"}],
        }
    ]
    out = normalize_strict_messages("cloudflare", messages)
    assert out[0]["content"] == "hello"
    assert messages[0]["content"] == [{"type": "text", "text": "hello"}]


@pytest.mark.parametrize(
    "content",
    [
        [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
        [{"type": "image_url", "image_url": {"url": "https://x/y.png"}}],
        [],
        [{"type": "text", "text": 42}],
    ],
)
def test_normalize_strict_rejects_unsupported_arrays(content: Any):
    messages = [{"role": "assistant", "tool_calls": [{"id": "c1"}], "content": content}]
    with pytest.raises(ValueError):
        normalize_strict_messages("cloudflare", messages)


def test_normalize_strict_coerces_none_and_keeps_missing_non_assistant():
    messages = [
        {"role": "assistant", "content": "text", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1"},
        {"role": "user", "content": None},
    ]
    out = normalize_strict_messages("cloudflare", messages)
    assert out[0]["content"] == "text"
    # Missing content on non-assistant tool messages stays untouched; explicit None becomes "".
    assert "content" not in out[1]
    assert out[2]["content"] == ""


# ---------------------------------------------------------------------------
# stream_chat_turn wiring — normalized outbound payload for cloudflare
# ---------------------------------------------------------------------------


def test_stream_chat_turn_sends_string_content_for_cloudflare(tmp_path: Path):
    """A pure tool-call assistant turn must reach the wire with ``content``."""
    tc_delta = MockDeltaToolCall(
        index=0, id="call_read_1", name="list_dir", arguments=json.dumps({"path": "."})
    )
    client = MockOpenAIClient([[MockChunk(tool_calls=[tc_delta])], [MockChunk(content="Done.")]])
    session = ChatSession(
        workspace_dir=str(tmp_path), model="@cf/test/model", provider="cloudflare"
    )

    async def _run() -> List[Dict[str, Any]]:
        return [e async for e in stream_chat_turn(session, "List files", client=client)]

    events = asyncio.run(_run())
    assert events[-1]["type"] == "done"
    calls = client.chat.completions.calls
    assert len(calls) == 2
    second = calls[1]["messages"]
    tc_assistant = [m for m in second if m.get("role") == "assistant" and m.get("tool_calls")]
    assert tc_assistant, "expected a tool-call assistant turn in history"
    assert all(m.get("content") == "" for m in tc_assistant)


def test_stream_chat_turn_cloudflare_rejects_multipart_locally(tmp_path: Path):
    """Unsupported content arrays fail locally — no paid round-trip."""
    client = MockOpenAIClient([[MockChunk(content="unreachable")]])
    session = ChatSession(
        workspace_dir=str(tmp_path), model="@cf/test/model", provider="cloudflare"
    )
    session.get_history = lambda **kw: [
        {
            "role": "user",
            "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
        }
    ]

    async def _run() -> List[Dict[str, Any]]:
        return [e async for e in stream_chat_turn(session, "hi", client=client)]

    events = asyncio.run(_run())
    assert any(e.get("type") == "error" for e in events)
    assert client.chat.completions.calls == []


def test_stream_chat_turn_non_strict_untouched(tmp_path: Path):
    """Non-strict providers keep the historical wire shape (no ``content``)."""
    tc_delta = MockDeltaToolCall(
        index=0, id="call_read_1", name="list_dir", arguments=json.dumps({"path": "."})
    )
    client = MockOpenAIClient([[MockChunk(tool_calls=[tc_delta])], [MockChunk(content="Done.")]])
    session = ChatSession(workspace_dir=str(tmp_path), model="vendor/m", provider="openrouter")

    async def _run() -> List[Dict[str, Any]]:
        return [e async for e in stream_chat_turn(session, "List files", client=client)]

    asyncio.run(_run())
    calls = client.chat.completions.calls
    assert len(calls) == 2
    tc_assistant = [
        m for m in calls[1]["messages"] if m.get("role") == "assistant" and m.get("tool_calls")
    ]
    assert tc_assistant
    assert all("content" not in m for m in tc_assistant)


# ---------------------------------------------------------------------------
# observe_error status-aware guards
# ---------------------------------------------------------------------------


def test_observe_404_records_model_not_found_24h():
    lim = ProviderRateLimiter({}, state_path=None)
    lim.observe_error(
        "nvidia",
        "nvidia/dead-model",
        "Error code: 404 - model not found",
        failure_kind="provider_policy_denied",
        status_code=404,
    )
    assert lim.preflight_skip("nvidia", "nvidia/dead-model", 100) == "model-not-found"
    rec = lim._model_guards["nvidia|nvidia/dead-model"]
    assert rec["model_not_found_until"] == pytest.approx(time.time() + 86400.0, abs=5.0)


def test_observe_not_found_text_without_status():
    lim = ProviderRateLimiter({}, state_path=None)
    lim.observe_error(
        "nvidia",
        "nvidia/dead-model",
        "404 Client Error: model not found for account abc",
        failure_kind="provider_policy_denied",
    )
    assert lim.preflight_skip("nvidia", "nvidia/dead-model", 100) == "model-not-found"


def test_observe_400_schema_rejection_records_short_ttl():
    lim = ProviderRateLimiter({}, state_path=None)
    lim.observe_error(
        "cloudflare",
        "@cf/meta/llama-3.3-70b",
        "Error code: 400 - {'errors': [{'code': 5006, 'message': 'required properties missing'}]}",
        failure_kind="provider_error",
        status_code=400,
    )
    assert lim.preflight_skip("cloudflare", "@cf/meta/llama-3.3-70b", 100) == "schema-rejected"
    rec = lim._model_guards["cloudflare|@cf/meta/llama-3.3-70b"]
    assert rec["schema_rejected_until"] == pytest.approx(time.time() + 600.0, abs=5.0)


@pytest.mark.parametrize("marker", ["type mismatch", "oneof", "required properties"])
def test_observe_400_schema_markers(marker: str):
    lim = ProviderRateLimiter({}, state_path=None)
    lim.observe_error(
        "cloudflare",
        "@cf/x",
        f"Error code: 400 - body says {marker} for the payload",
        failure_kind="provider_error",
        status_code=400,
    )
    assert lim.preflight_skip("cloudflare", "@cf/x", 100) == "schema-rejected"


def test_observe_400_without_schema_markers_no_guard():
    lim = ProviderRateLimiter({}, state_path=None)
    lim.observe_error(
        "cloudflare",
        "@cf/x",
        "Error code: 400 - generic bad request, please fix",
        failure_kind="provider_error",
        status_code=400,
    )
    assert lim.preflight_skip("cloudflare", "@cf/x", 100) is None


def test_quota_text_on_400_and_404_never_trips_quota():
    lim = ProviderRateLimiter({}, state_path=None)
    for code in (400, 404):
        lim.observe_error(
            "nvidia",
            "nvidia/m",
            f"Error code: {code} - quota wording inside error body",
            failure_kind="provider_error",
            status_code=code,
        )
    assert lim.preflight_skip("nvidia", "nvidia/m", 100) != "quota-reset"


def test_quota_text_on_429_still_trips_quota():
    lim = ProviderRateLimiter({}, state_path=None)
    lim.observe_error(
        "google",
        "gemini-2.5-flash",
        "Error code: 429 - Quota exceeded for metric requests",
        failure_kind="provider_rate_limited",
        status_code=429,
    )
    assert lim.preflight_skip("google", "gemini-2.5-flash", 100) == "quota-reset"


def test_bool_status_code_ignored():
    lim = ProviderRateLimiter({}, state_path=None)
    lim.observe_error(
        "nvidia",
        "nvidia/m",
        "Error code: 404 - not found",
        failure_kind="provider_error",
        status_code=True,  # bool is not a status — must be ignored
    )
    assert lim.preflight_skip("nvidia", "nvidia/m", 100) is None


def test_new_guards_survive_restart(tmp_path: Path):
    state = tmp_path / "rate_limits_state.json"
    lim = ProviderRateLimiter({}, state_path=state)
    lim.observe_error(
        "nvidia",
        "nvidia/dead",
        "Error code: 404 - not found",
        failure_kind="provider_policy_denied",
        status_code=404,
    )
    lim.observe_error(
        "cloudflare",
        "@cf/x",
        "Error code: 400 - type mismatch in payload",
        failure_kind="provider_error",
        status_code=400,
    )
    restored = ProviderRateLimiter({}, state_path=state)
    assert restored.preflight_skip("nvidia", "nvidia/dead", 100) == "model-not-found"
    assert restored.preflight_skip("cloudflare", "@cf/x", 100) == "schema-rejected"


# ---------------------------------------------------------------------------
# NVIDIA catalog cleanup + tri-state supports_tools
# ---------------------------------------------------------------------------


def test_nemotron_ultra_purged_from_static_lists():
    assert "nvidia/nemotron-3-ultra-550b-a55b" not in _ACTIVE_NVIDIA_MODELS
    assert "nvidia/nemotron-3-ultra-550b-a55b:free" not in _KNOWN_DISPLAY_NAMES


def test_failover_chain_has_no_dead_nvidia_ids():
    nvidia_entries = [e for e in FREE_TIER_FAILOVER_CHAIN if e["provider"] == "nvidia"]
    assert nvidia_entries, "expected at least one NVIDIA failover candidate"
    for entry in nvidia_entries:
        assert entry["model"] in _ACTIVE_NVIDIA_MODELS
    assert all(e["model"] != "meta/llama-3.1-70b-instruct" for e in nvidia_entries)


def test_consolidated_nvidia_entry_preserves_unknown_supports_tools(tmp_path: Path):
    mock_provider = MagicMock(spec=BaseProvider)
    mock_provider.name = "nvidia"
    mock_provider.base_url = "https://integrate.api.nvidia.com/v1"
    mock_provider.config = {}
    mock_provider.get_model_capabilities.return_value = {}
    mock_provider.fetch_catalog.return_value = [
        {"id": "nvidia/nemotron-3.5-lightning-30b-a3b", "object": "model"},
        {"id": "dead/not-allowlisted", "object": "model"},
    ]
    cache = tmp_path / "catalog.json"
    cat = ModelCatalog(provider_name="nvidia", provider=mock_provider, cache_file=cache)
    cat.load(force_refresh=True)

    cfg = {"providers": {"nvidia": {"base_url": "https://integrate.api.nvidia.com/v1"}}}
    models = get_consolidated_models(
        providers=("nvidia",), config=cfg, cache_file=cache, force_refresh=False
    )
    nv = {m["id"]: m for m in models if m["provider"] == "nvidia"}
    assert "dead/not-allowlisted" not in nv
    assert "nvidia/nemotron-3-ultra-550b-a55b" not in nv
    live = nv.get("nvidia/nemotron-3.5-lightning-30b-a3b")
    assert live is not None
    assert live["supports_tools"] is None


# ---------------------------------------------------------------------------
# benchmarks require_tools: unknown NVIDIA/Google capability excluded
# ---------------------------------------------------------------------------


class _AllowAll:
    def is_allowed(self, slug: str, provider: str = "", profile: Optional[str] = None) -> bool:
        return True


class _FakePoolResponse:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        return self._payload


class _FakePoolClient:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def get(self, url: str, headers: Any = None, timeout: Any = None) -> Any:
        return _FakePoolResponse(self._payload)


def test_recommend_models_exclude_unknown_tools_multiprovider():
    catalog = [
        {
            "id": "nvidia/mystery-model",
            "name": "Mystery",
            "provider": "nvidia",
            "is_free": True,
            "context_length": 131072,
            "pricing": {"prompt_per_m": 0.0, "completion_per_m": 0.0},
            "supports_tools": None,
        },
        {
            "id": "groq/tool-model",
            "name": "Tooly",
            "provider": "groq",
            "is_free": True,
            "context_length": 131072,
            "pricing": {"prompt_per_m": 0.0, "completion_per_m": 0.0},
            "supports_tools": True,
        },
    ]
    with (
        patch.object(benchmarks, "load_config", return_value={"providers": {}}),
        patch.object(benchmarks, "fetch_openrouter_benchmarks", return_value={}),
        patch("botex.providers.catalog.get_consolidated_models", return_value=catalog),
    ):
        recs = benchmarks.get_recommended_models(
            task_type="coding",
            provider="nvidia,groq",
            require_tools=True,
            denylist_filter=_AllowAll(),
            rate_limiter=None,
        )
    assert [r["id"] for r in recs] == ["groq/tool-model"]


def test_recommend_models_caps_override_includes_nvidia():
    catalog = [
        {
            "id": "nvidia/mystery-model",
            "name": "Mystery",
            "provider": "nvidia",
            "is_free": True,
            "context_length": 131072,
            "pricing": {"prompt_per_m": 0.0, "completion_per_m": 0.0},
            "supports_tools": None,
        }
    ]
    cfg = {
        "providers": {
            "nvidia": {"capabilities": {"nvidia/mystery-model": {"supports_tools": True}}}
        }
    }
    with (
        patch.object(benchmarks, "load_config", return_value=cfg),
        patch.object(benchmarks, "fetch_openrouter_benchmarks", return_value={}),
        patch("botex.providers.catalog.get_consolidated_models", return_value=catalog),
    ):
        recs = benchmarks.get_recommended_models(
            task_type="coding",
            provider="nvidia,groq",
            require_tools=True,
            denylist_filter=_AllowAll(),
            rate_limiter=None,
        )
    assert [r["id"] for r in recs] == ["nvidia/mystery-model"]


def test_recommend_models_single_provider_raw_catalog_excluded():
    """Single-provider NVIDIA /models payload carries no capability fields —
    unknown tri-state must not blanket-pass require_tools."""
    client = _FakePoolClient(
        payload={
            "data": [
                {
                    "id": "nvidia/raw-no-tools",
                    "context_length": 131072,
                    "pricing": {"prompt": "0", "completion": "0"},
                },
                {
                    "id": "nvidia/raw-with-tools",
                    "context_length": 131072,
                    "pricing": {"prompt": "0", "completion": "0"},
                    "supported_parameters": ["tools"],
                },
            ]
        }
    )
    with (
        patch.object(benchmarks, "load_config", return_value={"providers": {"nvidia": {}}}),
        patch.object(
            benchmarks,
            "resolve_provider",
            return_value=("nvidia", {"base_url": "https://integrate.api.nvidia.com/v1"}),
        ),
        patch.object(benchmarks, "fetch_openrouter_benchmarks", return_value={}),
        patch("botex.providers.http_pool.get_sync_client", return_value=client),
    ):
        recs = benchmarks.get_recommended_models(
            task_type="coding",
            provider="nvidia",
            require_tools=True,
            denylist_filter=_AllowAll(),
            rate_limiter=None,
        )
    assert [r["id"] for r in recs] == ["nvidia/raw-with-tools"]
