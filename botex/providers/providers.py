# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""
BoteX Provider Adapter
======================
Provider-neutral request/response layer. The engine loop consumes
``NormalizedResponse`` instead of SDK objects, so a provider using
different stop-reason names or usage shapes only changes this module —
never the tool loop.

Security boundary: provider-scoped request fields (``extra_body``,
attribution headers) and API-key resolution live here; secrets never enter
normalized responses or error strings.
"""

from __future__ import annotations

import asyncio
import copy
import ipaddress
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Type

import httpx2


def _async_openai_factory() -> Any:
    from openai import AsyncOpenAI

    return AsyncOpenAI


def _openai_exception_types() -> Tuple[type, type, type]:
    from openai import APIConnectionError, APITimeoutError, RateLimitError

    return APIConnectionError, APITimeoutError, RateLimitError


try:
    from botex.server.config import app_headers, load_config
    from botex.tools.security import mask_secrets

    from .incident_probe import build_incident_record, emit_incident_safe
    from .retry import parse_retry_delay, resolve_retry_config, status_code_of
except (ImportError, ValueError):
    from config import app_headers, load_config
    from incident_probe import build_incident_record, emit_incident_safe
    from retry import parse_retry_delay, resolve_retry_config, status_code_of
    from security import mask_secrets


# Canonical finish kind constants for CodeQL CWE-312 compliance
_FINISH_KIND: Dict[str, str] = {
    "tool_calls": "tool_call",
    "tool_use": "tool_call",
    "stop": "completed",
    "end_turn": "completed",
    "stop_sequence": "completed",
    "length": "length",
    "max_tokens": "length",
    "content_filter": "refusal",
    "refusal": "refusal",
    "sensitive": "refusal",
    "model_context_window_exceeded": "length",
    "error": "provider_error",
}
_VALID_FINISH_KIND_MAP = _FINISH_KIND

# Canonical HTTP error status mappings for CodeQL CWE-312 compliance
_HTTP_ERROR_MAP: Dict[int, str] = {
    400: "Bad Request",
    401: "Unauthorized (invalid or expired API key)",
    403: "Forbidden (insufficient permissions)",
    404: "Endpoint Not Found",
    408: "Request Timeout",
    429: "Too Many Requests (rate limit exceeded)",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}

_VERTEX_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_VERTEX_LOCATION_RE = re.compile(r"^(global|[a-z]+-[a-z0-9]+[0-9])$")
_VERTEX_ADC_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)
_VERTEX_QUOTA_MAX_WINDOWS = 6


@dataclass(frozen=True)
class NormalizedToolCall:
    id: str
    name: str
    arguments: str
    # Provider extras that must be echoed back verbatim on the next request
    # (e.g. Gemini thought_signature under extra_content.google) — dropping
    # them breaks multi-turn tool calling on thinking models.
    extra_content: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class NormalizedUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: Optional[float] = None


@dataclass(frozen=True)
class NormalizedResponse:
    """Provider-neutral view of one model turn.

    ``finish_reason`` is one of: tool_call | completed | length | refusal |
    provider_error | unknown. ``raw_finish_reason`` keeps the provider's
    original string for diagnostics.
    """

    finish_reason: str
    raw_finish_reason: str
    content: str
    tool_calls: Tuple[NormalizedToolCall, ...] = ()
    usage: NormalizedUsage = field(default_factory=NormalizedUsage)
    generation_id: str = ""
    model: str = ""
    # Message-level provider extras (same echo requirement as the per-tool-
    # call extras above).
    extra_content: Optional[Dict[str, Any]] = None
    response_shape: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class GenerationStats:
    """Parsed OpenRouter /api/v1/generation?id=... telemetry record."""

    generation_id: str
    model: str = ""
    total_cost: Optional[float] = None
    queue_time_ms: Optional[float] = None
    generation_time_ms: Optional[float] = None
    tokens_prompt: int = 0
    tokens_completion: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    provider_name: str = ""


@dataclass(frozen=True)
class CreditsInfo:
    """Unified provider balance and credits status."""

    supported: bool
    provider: str
    balance_usd: Optional[float] = None
    usage_usd: Optional[float] = None
    limit_usd: Optional[float] = None
    limit_remaining_usd: Optional[float] = None
    is_free_tier: bool = False
    label: Optional[str] = None
    error: Optional[str] = None
    raw_data: Dict[str, Any] = field(default_factory=dict)
    spend_usd: Optional[float] = None
    resets_at: Optional[str] = None
    free_model_daily_requests: Optional[int] = None
    units: str = "usd"
    quota_windows: Tuple[Dict[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if self.provider is not None:
            object.__setattr__(self, "provider", mask_secrets(str(self.provider)))
        if self.label is not None:
            object.__setattr__(self, "label", mask_secrets(str(self.label)))
        if self.error is not None:
            object.__setattr__(self, "error", mask_secrets(str(self.error)))
        if self.resets_at is not None:
            object.__setattr__(self, "resets_at", mask_secrets(str(self.resets_at)))
        if self.raw_data:
            object.__setattr__(self, "raw_data", _sanitize_raw_payload(self.raw_data))
        if self.units is not None:
            object.__setattr__(self, "units", mask_secrets(str(self.units)))
        if self.quota_windows:
            clean_windows = tuple(
                _sanitize_raw_payload(w) if isinstance(w, dict) else w for w in self.quota_windows
            )
            object.__setattr__(self, "quota_windows", clean_windows)


def _safe_float(val: Any) -> Optional[float]:
    """Safely convert value to float, handling string numbers or None."""
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float, str)):
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _safe_int(val: Any, default: int = 0) -> int:
    """Safely convert value to int, rejecting booleans and mock objects."""
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float, str)):
        return default
    try:
        return int(val)
    except (ValueError, TypeError):
        return default


def _extract_openrouter_key_meta(
    key_data: Dict[str, Any], is_free_tier: bool
) -> Tuple[Optional[str], Optional[int]]:
    """Extract resets_at and free_model_daily_requests from OpenRouter auth/key data."""
    if not isinstance(key_data, dict) or not key_data:
        return None, None
    raw_reset = (
        key_data.get("resets_at") or key_data.get("limit_reset") or key_data.get("expires_at")
    )
    resets_at = (
        mask_secrets(str(raw_reset))
        if raw_reset is not None and isinstance(raw_reset, (str, int, float))
        else None
    )
    raw_daily = key_data.get("free_model_daily_requests")
    if raw_daily is None and isinstance(key_data.get("rate_limit"), dict):
        raw_daily = key_data["rate_limit"].get("requests")
    free_daily = _safe_int(raw_daily, -1)
    if free_daily < 0:
        free_daily = 50 if is_free_tier else 1000
    return resets_at, free_daily


# OpenRouter meta-router slugs that manage routing internally and must not
# be combined with an explicit extra_body["models"] failover array.
OPENROUTER_META_ROUTERS = frozenset(
    {
        "openrouter/auto",
        "openrouter/auto-beta",
        "openrouter/pareto-code",
        "openrouter/free",
        "openrouter/fusion",
        "openrouter/bodybuilder",
    }
)

_REASONING_SLUG_TOKENS = (
    "r1",
    "o1",
    "o3",
    "o4",
    "qwq",
    "thinking",
    "reason",
    "claude-3.7",
    "claude-3-7",
    "claude-4",
    "sonnet-4",
    "opus-4",
    "gemini-2.5",
    "deepseek-v3.2",
    "gpt-oss",
)


def is_reasoning_capable_slug(model: str) -> bool:
    """Heuristic check whether a model slug supports OpenRouter's reasoning parameter."""
    slug = (model or "").strip().lower()
    if not slug:
        return False
    if slug in OPENROUTER_META_ROUTERS:
        return True
    return any(tok in slug for tok in _REASONING_SLUG_TOKENS)


def _sanitize_raw_payload(payload: Any) -> Any:
    """Recursively scrub API keys and sensitive tokens from raw debug payloads."""
    if not isinstance(payload, dict):
        if isinstance(payload, str):
            return mask_secrets(payload)
        if isinstance(payload, list):
            return [_sanitize_raw_payload(item) for item in payload]
        return payload
    cleaned: Dict[str, Any] = {}
    for k, v in payload.items():
        k_str = str(k).lower()
        if any(
            secret_term in k_str
            for secret_term in ("api_key", "token", "auth", "secret", "password", "bearer")
        ):
            cleaned[k] = "[REDACTED]"
        elif k_str == "key" and not isinstance(v, dict):
            cleaned[k] = "[REDACTED]"
        elif isinstance(v, dict):
            cleaned[k] = _sanitize_raw_payload(v)
        elif isinstance(v, list):
            cleaned[k] = [_sanitize_raw_payload(item) for item in v]
        elif isinstance(v, str):
            cleaned[k] = mask_secrets(v)
        else:
            cleaned[k] = v
    return cleaned


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """Attribute-or-key access: works for SDK objects and raw dicts alike."""
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _extract_extra_content(obj: Any) -> Optional[Dict[str, Any]]:
    """Detach provider message extras (e.g. Gemini thought_signature) into a
    plain detached dict so they can be echoed back verbatim. Non-mapping
    values are dropped — they could not be serialized into the next request
    body anyway."""
    raw = _get(obj, "extra_content")
    if isinstance(raw, Mapping):
        try:
            return copy.deepcopy(dict(raw))
        except Exception:
            return dict(raw)
    return None


def _content_to_text(content: Any) -> str:
    """Flatten provider content into plain text.

    Handles plain strings and Anthropic-style content block lists
    (``[{"type": "text", "text": ...}, ...]``); anything else becomes an
    empty string rather than crashing the loop."""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts = [
            str(_get(block, "text", ""))
            for block in content
            if _get(block, "type") in (None, "text", "output_text")
        ]
        return "".join(parts)
    return ""


def _coerce_arguments(raw: Any) -> str:
    """Tool-call arguments must be a JSON string on the wire. Some
    providers return them pre-parsed as an object — reserialize so the
    echo in message history never sends a dict where a string is due."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    try:
        return json.dumps(raw, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(raw)


def _empty_response_shape(response: Any) -> Dict[str, Any]:
    shape: Dict[str, Any] = {"response_type": type(response).__name__}
    choices = _get(response, "choices")
    shape["choices_type"] = type(choices).__name__ if choices is not None else "missing"
    if isinstance(choices, (list, tuple)):
        shape["choices_len"] = len(choices)
    if isinstance(response, Mapping):
        shape["top_level_keys"] = sorted(str(k) for k in response.keys())[:20]
    return shape


def normalize_response(response: Any) -> NormalizedResponse:
    """Flatten an OpenAI-compatible response into the common model."""
    choices = _get(response, "choices") or []
    choice = choices[0] if choices else None
    msg = _get(choice, "message")
    raw_fr = _get(choice, "finish_reason") or "unknown"

    tool_calls = tuple(
        NormalizedToolCall(
            id=_get(tc, "id") or f"call_{i}",
            name=_get(_get(tc, "function"), "name") or "",
            arguments=_coerce_arguments(_get(_get(tc, "function"), "arguments")),
            extra_content=_extract_extra_content(tc),
        )
        for i, tc in enumerate(_get(msg, "tool_calls") or [])
    )
    # A response with no choices is a provider protocol violation, not a
    # model turn — mark it so the engine classifies it as provider_error
    # instead of burning retry turns on an empty message.
    response_shape = None
    if choice is None:
        finish_kind = "provider_error"
        raw_fr = "no_choices"
        response_shape = _empty_response_shape(response)
    else:
        finish_kind = (
            _VALID_FINISH_KIND_MAP.get("tool_calls", "tool_call")
            if tool_calls
            else _VALID_FINISH_KIND_MAP.get(str(raw_fr), "unknown")
        )

    usage = _get(response, "usage")
    prompt_details = _get(usage, "prompt_tokens_details") if usage else None
    comp_details = _get(usage, "completion_tokens_details") if usage else None
    raw_cached = (
        (_get(prompt_details, "cached_tokens", 0) if prompt_details else 0)
        or (_get(usage, "native_tokens_cached", 0) if usage else 0)
        or 0
    )
    raw_cache_write = (
        (_get(prompt_details, "cache_write_tokens", 0) if prompt_details else 0)
        or (_get(usage, "cache_write_tokens", 0) if usage else 0)
        or (_get(usage, "native_tokens_cache_write", 0) if usage else 0)
        or 0
    )
    raw_cost = _get(usage, "cost") if usage else None
    if raw_cost is None and usage is not None:
        raw_cost = _get(usage, "total_cost")

    nusage = NormalizedUsage(
        prompt_tokens=_safe_int(_get(usage, "prompt_tokens", 0) if usage else 0, 0),
        completion_tokens=_safe_int(_get(usage, "completion_tokens", 0) if usage else 0, 0),
        reasoning_tokens=_safe_int(
            _get(comp_details, "reasoning_tokens", 0) if comp_details else 0, 0
        ),
        cached_tokens=_safe_int(raw_cached, 0),
        cache_write_tokens=_safe_int(raw_cache_write, 0),
        cost_usd=_safe_float(raw_cost),
    )
    raw_id = _get(response, "id")
    gen_id = mask_secrets(raw_id) if isinstance(raw_id, str) and raw_id else ""
    raw_model = _get(response, "model")
    resp_model = mask_secrets(raw_model) if isinstance(raw_model, str) and raw_model else ""

    final_content = _content_to_text(_get(msg, "content"))
    if not final_content:
        reasoning_val = _content_to_text(_get(msg, "reasoning_content") or _get(msg, "reasoning"))
        if reasoning_val:
            final_content = reasoning_val

    return NormalizedResponse(
        finish_reason=finish_kind,
        raw_finish_reason=str(raw_fr),
        content=final_content,
        tool_calls=tool_calls,
        usage=nusage,
        generation_id=gen_id,
        model=resp_model,
        extra_content=_extract_extra_content(msg),
        response_shape=response_shape,
    )


def normalize_streaming_chunks(chunks: Sequence[Any], raw_model: str = "") -> NormalizedResponse:
    """Accumulate stream chunks into a complete NormalizedResponse."""
    full_content = ""
    full_reasoning = ""
    accumulated_tool_calls: Dict[int, Dict[str, Any]] = {}
    message_extra: Optional[Dict[str, Any]] = None
    raw_finish_reason = "unknown"
    usage_obj = None
    saw_choices = False

    for chunk in chunks:
        if not chunk:
            continue
        usage_chunk = getattr(chunk, "usage", None) or (
            chunk.get("usage") if isinstance(chunk, dict) else None
        )
        if usage_chunk:
            usage_obj = usage_chunk

        choices = _get(chunk, "choices") or []
        if not choices:
            continue
        saw_choices = True
        choice = choices[0]
        fr = _get(choice, "finish_reason")
        if fr:
            raw_finish_reason = str(fr)

        delta = _get(choice, "delta")
        if not delta:
            continue

        c = _get(delta, "content")
        if c:
            full_content += _content_to_text(c)

        r = _get(delta, "reasoning_content") or _get(delta, "reasoning")
        if r:
            full_reasoning += str(r)

        delta_extra = _extract_extra_content(delta)
        if delta_extra is not None:
            message_extra = delta_extra

        tc_deltas = _get(delta, "tool_calls")
        if tc_deltas:
            for tc in tc_deltas:
                raw_idx = _get(tc, "index")
                tc_id_val = _get(tc, "id")
                if raw_idx is not None:
                    idx = _safe_int(raw_idx, 0)
                elif tc_id_val:
                    existing_idx = next(
                        (k for k, v in accumulated_tool_calls.items() if v.get("id") == tc_id_val),
                        None,
                    )
                    idx = (
                        existing_idx
                        if existing_idx is not None
                        else (max(accumulated_tool_calls.keys(), default=-1) + 1)
                    )
                else:
                    idx = max(accumulated_tool_calls.keys(), default=-1) + 1
                if idx not in accumulated_tool_calls:
                    accumulated_tool_calls[idx] = {
                        "id": tc_id_val or f"call_{idx}",
                        "name": _get(_get(tc, "function"), "name") or "",
                        "arguments": "",
                        "extra_content": None,
                    }
                tc_extra = _extract_extra_content(tc)
                if tc_extra is not None:
                    accumulated_tool_calls[idx]["extra_content"] = tc_extra
                fn = _get(tc, "function")
                if fn:
                    fn_name = _get(fn, "name")
                    if fn_name:
                        accumulated_tool_calls[idx]["name"] = str(fn_name)
                    fn_args = _get(fn, "arguments")
                    if fn_args:
                        accumulated_tool_calls[idx]["arguments"] += _coerce_arguments(fn_args)

    final_content = full_content if full_content else full_reasoning

    tool_calls = tuple(
        NormalizedToolCall(
            id=v["id"],
            name=v["name"],
            arguments=v["arguments"],
            extra_content=v.get("extra_content"),
        )
        for _, v in sorted(accumulated_tool_calls.items())
    )

    if not saw_choices:
        finish_kind = "provider_error"
        raw_finish_reason = "no_choices"
        response_shape = {"response_type": "stream", "choices_type": "missing", "choices_len": 0}
    else:
        finish_kind = (
            _VALID_FINISH_KIND_MAP.get("tool_calls", "tool_call")
            if tool_calls
            else _VALID_FINISH_KIND_MAP.get(str(raw_finish_reason), "unknown")
        )
        response_shape = None

    comp_details = _get(usage_obj, "completion_tokens_details") if usage_obj else None
    real_reasoning = _safe_int(_get(comp_details, "reasoning_tokens", 0) if comp_details else 0, 0)
    reasoning_toks = real_reasoning or _safe_int(len(full_reasoning) // 4, 0)
    raw_cached = _get(usage_obj, "prompt_tokens_details") if usage_obj else None
    cached_toks = _safe_int(_get(raw_cached, "cached_tokens", 0) if raw_cached else 0, 0)
    # Write tokens: same extraction chain as normalize_response — streaming
    # must not blind-spot cache writes (R3 Pkt4).
    stream_cache_write = (
        (_get(raw_cached, "cache_write_tokens", 0) if raw_cached else 0)
        or (_get(usage_obj, "cache_write_tokens", 0) if usage_obj else 0)
        or (_get(usage_obj, "native_tokens_cache_write", 0) if usage_obj else 0)
        or 0
    )

    nusage = NormalizedUsage(
        prompt_tokens=_safe_int(_get(usage_obj, "prompt_tokens", 0) if usage_obj else 0, 0),
        completion_tokens=_safe_int(_get(usage_obj, "completion_tokens", 0) if usage_obj else 0, 0),
        reasoning_tokens=reasoning_toks,
        cached_tokens=cached_toks,
        cache_write_tokens=_safe_int(stream_cache_write, 0),
        cost_usd=0.0,
    )

    return NormalizedResponse(
        finish_reason=finish_kind,
        raw_finish_reason=str(raw_finish_reason),
        content=final_content,
        tool_calls=tool_calls,
        usage=nusage,
        generation_id="",
        model=mask_secrets(raw_model),
        extra_content=message_extra,
        response_shape=response_shape,
    )


def _scrubbed_body_value(value: Any, _depth: int = 0) -> Any:
    """Return a copy of a provider error body with every string masked.

    ``exc.body`` is attached by the OpenAI SDK before any of our code runs,
    so the only safe boundary is to sanitize at every serialization site.
    Depth-capped to stay safe on adversarial nesting.
    """
    if _depth > 6:
        return "[TRUNCATED]"
    if isinstance(value, str):
        return mask_secrets(value)[:4096]
    if isinstance(value, dict):
        return {str(k): _scrubbed_body_value(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrubbed_body_value(v, _depth + 1) for v in value]
    return value


def _exc_body_json(exc: BaseException, max_chars: int = 1024) -> str:
    """Persistence-safe JSON rendering of ``exc.body`` (secrets masked, URLs
    stripped) for diagnostics; empty string when no body is present."""
    from botex.tools.security import sanitize_error_text

    body = getattr(exc, "body", None)
    if not body:
        return ""
    try:
        raw = json.dumps(_scrubbed_body_value(body), default=str)
    except (TypeError, ValueError):
        raw = str(_scrubbed_body_value(body))
    return sanitize_error_text(raw, max_len=max_chars)


def _exception_text_with_body(exc: BaseException) -> str:
    return f"{exc} {_exc_body_json(exc)}".lower()


def normalize_api_error_shape(exc: BaseException) -> BaseException:
    """Normalize single-item list-shaped OpenAI-shim error bodies in-place.

    Google's compatibility shim sometimes returns ``[{"error": {...}}]`` where
    the OpenAI API contract requires ``{"error": {...}}``. Exception classes
    are unaffected, but normalizing the representation keeps logs and retry
    metadata consumers on the OpenAI shape.
    """
    body = getattr(exc, "body", None)
    if not (isinstance(body, list) and len(body) == 1 and isinstance(body[0], dict)):
        return exc
    error = body[0].get("error")
    if not isinstance(error, dict):
        return exc
    try:
        status = getattr(exc, "status_code", None)
        detail = str(error.get("message") or repr({"error": error}))
        message = f"Error code: {status} - {detail}" if status is not None else detail
        exc.body = _scrubbed_body_value(error)  # type: ignore[attr-defined]
        exc.args = (message,)
        if hasattr(exc, "message"):
            exc.message = message  # type: ignore[attr-defined]
    except Exception:
        pass
    return exc


def sanitize_provider_error(exc: BaseException, max_chars: int = 1024) -> str:
    """Masked, length-bounded provider error text safe for result dicts,
    MCP responses and analytics — never contains secrets or raw payloads."""
    from botex.tools.security import coerce_text

    parts = [mask_secrets(str(exc))]
    body_text = _exc_body_json(exc, max_chars=384)
    if body_text:
        parts.append(body_text)
    text = coerce_text(" | ".join(p for p in parts if p))
    if len(text) > max_chars:
        text = text[:max_chars] + "…"
    return text


def _is_loopback_hostname(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _validate_base_url(
    raw_url: Any,
    *,
    provider_name: str = "",
    cfg: Optional[Mapping] = None,
) -> str:
    """Fail-closed guard for provider endpoints.

    Policy: ``https`` to any host, or ``http`` to loopback only. External
    cleartext ``http`` requires ``allow_insecure_base_url: true`` in the provider
    config — the API key is sent as a Bearer token to whatever this resolves to,
    so an unvalidated ``base_url`` is a credential-forwarding primitive.
    """
    from botex.tools.security import SecurityError

    text = str(raw_url or "").strip()
    label = provider_name or "provider"
    try:
        parsed = urllib.parse.urlparse(text)
        host = (parsed.hostname or "").lower()
        has_userinfo = parsed.username is not None or parsed.password is not None
    except ValueError as exc:
        raise SecurityError(f"{label}: invalid base_url") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not host:
        raise SecurityError(f"{label}: base_url must be an http(s) URL with a host")
    if has_userinfo:
        raise SecurityError(f"{label}: base_url must not embed credentials")
    if scheme == "http" and not _is_loopback_hostname(host):
        if not (cfg or {}).get("allow_insecure_base_url"):
            raise SecurityError(
                f"{label}: http base_url to non-loopback host requires "
                "allow_insecure_base_url in provider config"
            )
    return text


class BaseProvider:
    """Base class for model API providers."""

    default_base_url: str = "https://openrouter.ai/api/v1"
    default_api_key_env: str = "OPENROUTER_API_KEY"

    def __init__(self, name: str, config: Optional[Dict[str, Any]] = None) -> None:
        self.name: str = (name or "").strip()
        self.config: Dict[str, Any] = copy.deepcopy(config) if config else {}

    @property
    def base_url(self) -> str:
        return _validate_base_url(
            self.config.get("base_url") or self.default_base_url,
            provider_name=self.name,
            cfg=self.config,
        )

    @property
    def api_key_env(self) -> str:
        return str(self.config.get("api_key_env") or self.default_api_key_env)

    def resolve_api_key(
        self,
        explicit_key: Optional[str] = None,
        *args: Any,
        secrets_cfg: Optional[Dict[str, Any]] = None,
        explicit: Optional[str] = None,
        provider_cfg: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> str:
        """Resolve API key using explicit > env > secrets precedence.

        Supports explicit_key and legacy explicit argument names.
        Returns empty string "" if no key is found.
        """
        key = explicit_key if explicit_key is not None else explicit
        if key:
            return str(key)

        sec: Optional[Dict[str, Any]] = secrets_cfg
        cfg: Optional[Dict[str, Any]] = provider_cfg
        if len(args) == 2:
            cfg = cfg or args[0]
            sec = sec or args[1]
        elif len(args) == 1:
            arg_dict = args[0]
            if isinstance(arg_dict, dict):
                if sec is None and any(k.endswith("_api_key") for k in arg_dict):
                    sec = arg_dict
                elif cfg is None and ("api_key_env" in arg_dict or "base_url" in arg_dict):
                    cfg = arg_dict
                elif sec is None:
                    sec = arg_dict

        key_env = (cfg.get("api_key_env") if cfg else None) or self.api_key_env
        env_val = os.environ.get(key_env)
        if env_val:
            return str(env_val)

        sec_dict = sec or {}
        clean_name = self.name.strip().lower()
        norm_name = clean_name.replace("-", "_")
        found = (
            sec_dict.get(f"{self.name}_api_key")
            or sec_dict.get(f"{clean_name}_api_key")
            or sec_dict.get(f"{norm_name}_api_key")
            or ""
        )
        if found:
            return str(found)

        # Fallback for local providers (e.g. Ollama / Bielik)
        fallback = (cfg.get("api_key_fallback") if cfg else None) or self.config.get(
            "api_key_fallback"
        )
        if fallback:
            return str(fallback)
        if (cfg.get("local") if cfg else None) or self.config.get("local"):
            return "ollama"

        return ""

    def get_default_headers(self) -> Optional[Dict[str, str]]:
        """Return provider-specific HTTP headers."""
        if self.config.get("attribution_headers", False):
            return app_headers()
        return None

    def get_client(
        self,
        api_key: Optional[str] = None,
        client_factory: Any = None,
        provider_cfg: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Any:
        """Instantiate an AsyncOpenAI-compatible client with injected factory."""
        if client_factory is None:
            client_factory = _async_openai_factory()
        merged_cfg = {**self.config, **(provider_cfg or {})}
        base_url = _validate_base_url(
            merged_cfg.get("base_url") or self.base_url,
            provider_name=self.name,
            cfg=merged_cfg,
        )

        send_headers = merged_cfg.get("attribution_headers")
        if send_headers is not None:
            default_headers = app_headers() if send_headers else None
        else:
            default_headers = self.get_default_headers()

        resolved_key = (
            api_key if api_key is not None else self.resolve_api_key(provider_cfg=merged_cfg)
        )
        factory_kwargs: Dict[str, Any] = {}
        # One retry owner at a time: when the shared layer is enabled the
        # SDK stays silent (max_retries=0); when explicitly disabled the
        # SDK defaults apply — the two are never active together.
        if resolve_retry_config(merged_cfg.get("retry"))["enabled"]:
            factory_kwargs["max_retries"] = 0
        from botex.providers.http_pool import get_async_client

        factory_kwargs["http_client"] = kwargs.get("http_client") or get_async_client()
        return client_factory(
            base_url=base_url,
            api_key=resolved_key or "",
            default_headers=default_headers,
            **factory_kwargs,
        )

    def build_client(self, *args: Any, **kwargs: Any) -> Any:
        """Alias for get_client preserving polymorphic dispatch for subclasses."""
        return self.get_client(*args, **kwargs)

    def get_extra_body(self, allow_non_zdr: bool = False, model: str = "") -> Dict[str, Any]:
        """Return a deep copy of extra_body payload dictionary."""
        return copy.deepcopy(self.config.get("extra_body") or {})

    def prepare_request_payload(
        self,
        model: str,
        messages: list,
        tools: Optional[list] = None,
        max_tokens: int = 4000,
        temperature: float = 0.2,
        allow_non_zdr: bool = False,
        timeout: Optional[float] = None,
        **extra_kwargs: Any,
    ) -> Dict[str, Any]:
        """Prepare kwargs dictionary for client.chat.completions.create()."""
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "extra_body": self.get_extra_body(allow_non_zdr=allow_non_zdr, model=model),
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if timeout is not None:
            payload["timeout"] = timeout
        payload.update(extra_kwargs)
        return payload

    def normalize_response(self, response: Any) -> NormalizedResponse:
        """Normalize provider response into standard NormalizedResponse."""
        return normalize_response(response)

    def sanitize_error(self, exc: BaseException, max_chars: int = 1024) -> str:
        """Sanitize error messages with secret masking and bounded length."""
        return sanitize_provider_error(exc, max_chars=max_chars)

    def get_model_capabilities(self, model: str) -> Dict[str, Any]:
        """Return model capability overrides declared in config."""
        caps = self.config.get("capabilities") or {}
        if not isinstance(caps, dict):
            return {}
        raw_key = (model or "").strip()
        if raw_key in caps:
            return caps[raw_key] or {}
        bare_key = raw_key.removeprefix("models/")
        if bare_key in caps:
            return caps[bare_key] or {}
        low_bare = bare_key.lower()
        for k, v in caps.items():
            if isinstance(k, str) and k.removeprefix("models/").lower() == low_bare:
                return v or {}
        return {}

    def fetch_catalog(
        self,
        api_key: Optional[str] = None,
        timeout: float = 10.0,
        *,
        incident_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch model list from provider's /models endpoint.

        Goes through the shared httpx2 pool — the same transport that serves
        completions — because urllib's resolver breaks on IPv6-only hosts
        (the VPS catalog stayed stale forever with URLError while chat
        completions succeeded).

        ``incident_sink`` receives a redacted wire-shape record per attempt
        (plan 060) on both success and failure; it never affects the return
        value or raised exceptions.
        """
        url = self.base_url.rstrip("/") + "/models"
        resolved_key = self.resolve_api_key(explicit_key=api_key)
        headers = {"Accept": "application/json"}
        if resolved_key:
            headers["Authorization"] = f"Bearer {resolved_key}"
        from botex.providers.http_pool import get_sync_client

        started = time.monotonic()
        resp: Any = None
        data: Any = None
        try:
            resp = get_sync_client().get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            data = resp.json() or {}
            models = data.get("data", [])
        except Exception as exc:
            emit_incident_safe(
                incident_sink,
                build_incident_record(
                    provider=self.name,
                    operation="catalog_models_openai",
                    method="GET",
                    url=url,
                    headers=headers,
                    response_status=getattr(resp, "status_code", None),
                    response_headers=getattr(resp, "headers", None),
                    response_body=data,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    exception=exc,
                ),
            )
            raise
        emit_incident_safe(
            incident_sink,
            build_incident_record(
                provider=self.name,
                operation="catalog_models_openai",
                method="GET",
                url=url,
                headers=headers,
                response_status=getattr(resp, "status_code", None),
                response_headers=getattr(resp, "headers", None),
                response_body=data,
                duration_ms=int((time.monotonic() - started) * 1000),
            ),
        )
        return models

    def get_credits(self, api_key: Optional[str] = None) -> CreditsInfo:
        """Query provider credits. Default implementation returns unsupported."""
        return CreditsInfo(supported=False, provider=self.name)

    # Provider-specific additions to the SDK's rate-limit exception type.
    # The OpenAI class itself is resolved lazily in is_retryable so importing
    # this adapter does not pay the SDK startup cost.
    rate_limit_exceptions: Tuple[type, ...] = ()

    def is_retryable(self, exc: BaseException) -> bool:
        """Whether ``exc`` is a transient, unbilled failure safe to retry.

        429s and connection errors are retried; timeouts are explicitly
        excluded (APITimeoutError subclasses APIConnectionError, so it
        must be checked first — the request may still be executing
        server-side and a retry could double-bill it). Arbitrary 5xx are
        never retried for the same reason.
        """
        api_connection_error, api_timeout_error, rate_limit_error = _openai_exception_types()
        if isinstance(exc, api_timeout_error):
            return False
        if isinstance(exc, self.rate_limit_exceptions + (rate_limit_error,)):
            return True
        if isinstance(exc, api_connection_error):
            return True
        return status_code_of(exc) == 429

    def retry_after_s(self, exc: BaseException) -> Optional[float]:
        """Server-provided wait hint in seconds; ``None`` = caller backoffs."""
        return parse_retry_delay(exc)

    def get_generation_stats(
        self,
        generation_id: str,
        api_key: Optional[str] = None,
        timeout: float = 2.0,
    ) -> Optional[GenerationStats]:
        """Query single generation telemetry record if supported by the provider."""
        return None


class _GenerationNotIndexedError(Exception):
    """Internal signal raised when OpenRouter /generation returns 404 (not yet indexed)."""


class OpenRouterProvider(BaseProvider):
    """Adapter for OpenRouter API endpoints."""

    default_base_url: str = "https://openrouter.ai/api/v1"
    default_api_key_env: str = "OPENROUTER_API_KEY"

    def __init__(self, name: str = "openrouter", config: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(name=name, config=config)
        if "free" in self.name.lower() and "api_key_env" not in self.config:
            self._default_api_key_env = "OPENROUTER_API_FREE_KEY"
        else:
            self._default_api_key_env = "OPENROUTER_API_KEY"

    @property
    def api_key_env(self) -> str:
        return str(self.config.get("api_key_env") or self._default_api_key_env)

    def get_default_headers(self) -> Optional[Dict[str, str]]:
        if self.config.get("attribution_headers", True):
            return app_headers()
        return None

    def get_extra_body(
        self,
        allow_non_zdr: bool = False,
        model: str = "",
        has_tools: bool = False,
        has_response_format: bool = False,
        fallback_models: Optional[List[str]] = None,
        pricing_cfg: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        raw_extra = self.config.get("extra_body")
        extra: Dict[str, Any] = copy.deepcopy(raw_extra) if isinstance(raw_extra, dict) else {}
        prov_prefs = extra.get("provider")
        if not isinstance(prov_prefs, dict):
            prov_prefs = {}
            extra["provider"] = prov_prefs
        zdr_enabled = bool(self.config.get("zdr", {}).get("enabled", True))
        if allow_non_zdr or not zdr_enabled:
            prov_prefs["data_collection"] = "allow"
        else:
            prov_prefs["data_collection"] = "deny"
        prov_prefs.setdefault("allow_fallbacks", True)
        if "order" not in prov_prefs and "sort" not in prov_prefs:
            prov_prefs["sort"] = "throughput"
        if has_tools or has_response_format:
            prov_prefs.setdefault("require_parameters", True)

        # Propagate pricing guardrail caps into OpenRouter's wire-level max_price
        # so meta-routers (openrouter/auto, pareto-code) and upstream provider
        # fallbacks cannot silently route to expensive frontier models.
        # If allow_expensive_model is True (explicit operator consent), max_price is bypassed.
        is_free_tier = self.name.strip().lower() == "openrouter-free" or (
            bool(model) and model.strip().lower().endswith(":free")
        )
        allow_expensive = bool(self.config.get("allow_expensive_model", False))
        if not is_free_tier and not allow_expensive and "max_price" not in prov_prefs:
            eff_pricing = (
                pricing_cfg if isinstance(pricing_cfg, dict) else self.config.get("pricing")
            )
            if not isinstance(eff_pricing, dict):
                try:
                    eff_pricing = load_config().get("pricing", {})
                except Exception:
                    eff_pricing = {}
            if isinstance(eff_pricing, dict) and eff_pricing.get("enabled", True):
                try:
                    max_in = float(eff_pricing.get("max_input_per_mtok", 0.0) or 0.0)
                except (TypeError, ValueError):
                    max_in = 0.0
                try:
                    max_out = float(eff_pricing.get("max_output_per_mtok", 0.0) or 0.0)
                except (TypeError, ValueError):
                    max_out = 0.0
                max_price_obj: Dict[str, float] = {}
                if max_in > 0:
                    max_price_obj["prompt"] = max_in
                if max_out > 0:
                    max_price_obj["completion"] = max_out
                if max_price_obj:
                    prov_prefs["max_price"] = max_price_obj
        if "transforms" not in extra:
            extra["transforms"] = []
        if "usage" not in extra:
            extra["usage"] = {"include": True}
        if self.config.get("context_compression", True):
            plugins = extra.get("plugins")
            if not isinstance(plugins, list):
                plugins = []
                extra["plugins"] = plugins
            if not any(
                isinstance(p, dict) and p.get("id") == "context-compression" for p in plugins
            ):
                plugins.append({"id": "context-compression", "enabled": True})
        # Strip reasoning for non-reasoning slugs unconditionally: OpenRouter
        # translates `reasoning` into provider-specific fields (e.g.
        # reasoning_budget) that non-reasoning upstreams reject with HTTP 400.
        # require_parameters is not a reliable gate — callers without tools
        # (e.g. /api/chat) never set it.
        if model and not is_reasoning_capable_slug(model):
            extra.pop("reasoning", None)
        elif "reasoning" not in extra:
            extra["reasoning"] = {"max_tokens": 4000}

        if fallback_models and model and model.strip().lower() not in OPENROUTER_META_ROUTERS:
            primary_clean = model.strip()
            chain: List[str] = [primary_clean]
            for cand in fallback_models:
                c_clean = (cand or "").strip()
                if (
                    c_clean
                    and c_clean not in chain
                    and c_clean.lower() not in OPENROUTER_META_ROUTERS
                ):
                    chain.append(c_clean)
                if len(chain) >= 3:
                    break
            if len(chain) > 1:
                extra["models"] = chain
        return extra

    def get_credits(self, api_key: Optional[str] = None, timeout: float = 10.0) -> CreditsInfo:
        resolved_key = self.resolve_api_key(explicit_key=api_key)
        if not resolved_key:
            return CreditsInfo(
                supported=True,
                provider=self.name,
                label="Missing API key",
                error="No API key configured",
            )
        headers = {
            "Authorization": f"Bearer {resolved_key}",
            "Accept": "application/json",
        }
        key_data: Dict[str, Any] = {}
        key_error: Optional[str] = None
        key_url = f"{self.base_url.rstrip('/')}/auth/key"
        from botex.providers.http_pool import get_sync_client

        client = get_sync_client()
        try:
            resp = client.get(key_url, headers=headers, timeout=timeout)
            if resp.status_code >= 400:
                err_desc = _HTTP_ERROR_MAP.get(resp.status_code, f"HTTP Error {resp.status_code}")
                key_error = f"auth/key HTTP {resp.status_code}: {err_desc}"
            else:
                parsed_json = resp.json()
                if isinstance(parsed_json, dict):
                    inner = parsed_json.get("data")
                    key_data = inner if isinstance(inner, dict) else parsed_json
                    if not isinstance(key_data, dict):
                        key_data = {}
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            key_error = f"auth/key invalid response: {mask_secrets(str(exc))[:128]}"
        except httpx2.HTTPError as exc:
            key_error = f"auth/key network error: {mask_secrets(str(exc))[:128]}"
        except Exception as exc:
            key_error = f"auth/key query failed: {mask_secrets(str(exc))[:128]}"

        credits_data: Dict[str, Any] = {}
        credits_error: Optional[str] = None
        credits_url = f"{self.base_url.rstrip('/')}/credits"
        try:
            resp = client.get(credits_url, headers=headers, timeout=timeout)
            if resp.status_code >= 400:
                err_desc = _HTTP_ERROR_MAP.get(resp.status_code, f"HTTP Error {resp.status_code}")
                credits_error = f"credits HTTP {resp.status_code}: {err_desc}"
            else:
                parsed_json = resp.json()
                if isinstance(parsed_json, dict):
                    inner = parsed_json.get("data")
                    credits_data = inner if isinstance(inner, dict) else parsed_json
                    if not isinstance(credits_data, dict):
                        credits_data = {}
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            credits_error = f"credits invalid response: {mask_secrets(str(exc))[:128]}"
        except httpx2.HTTPError as exc:
            credits_error = f"credits network error: {mask_secrets(str(exc))[:128]}"
        except Exception as exc:
            credits_error = f"credits query failed: {mask_secrets(str(exc))[:128]}"

        # If both failed with errors and returned no data
        if (
            not key_data
            and not credits_data
            and (key_error is not None or credits_error is not None)
        ):
            combined_err = " | ".join(filter(None, [key_error, credits_error])) or "Query failed"
            return CreditsInfo(
                supported=False,
                provider=self.name,
                label="Failed to fetch credits",
                error=mask_secrets(combined_err),
            )

        tot_credits = _safe_float(credits_data.get("total_credits"))
        tot_usage = _safe_float(credits_data.get("total_usage"))
        bal = (
            round(tot_credits - tot_usage, 6)
            if (tot_credits is not None and tot_usage is not None)
            else None
        )

        key_usage = _safe_float(key_data.get("usage"))
        key_limit = _safe_float(key_data.get("limit"))
        raw_rem = _safe_float(key_data.get("limit_remaining"))
        if raw_rem is not None:
            key_rem = raw_rem
        elif key_limit is not None and key_usage is not None:
            key_rem = max(0.0, key_limit - key_usage)
        else:
            key_rem = None

        raw_label = key_data.get("label")
        label = mask_secrets(str(raw_label)) if raw_label is not None else None
        is_free_tier = bool(key_data.get("is_free_tier", False))
        resets_at, free_daily = _extract_openrouter_key_meta(key_data, is_free_tier)

        usage_usd = tot_usage if tot_usage is not None else None
        spend_usd = key_usage if key_usage is not None else usage_usd
        secondary_err = key_error or credits_error

        clean_raw_data = {
            "key": _sanitize_raw_payload(key_data),
            "credits": _sanitize_raw_payload(credits_data),
        }

        return CreditsInfo(
            supported=True,
            provider=self.name,
            balance_usd=bal,
            usage_usd=usage_usd,
            limit_usd=key_limit,
            limit_remaining_usd=key_rem,
            is_free_tier=is_free_tier,
            label=label,
            error=secondary_err,
            raw_data=clean_raw_data,
            spend_usd=spend_usd,
            resets_at=resets_at,
            free_model_daily_requests=free_daily,
        )

    def _fetch_generation_stats_raw(
        self,
        generation_id: str,
        api_key: Optional[str] = None,
        timeout: float = 2.0,
    ) -> Optional[GenerationStats]:
        gen_clean = (generation_id or "").strip()
        if not gen_clean:
            return None
        resolved_key = self.resolve_api_key(explicit_key=api_key)
        if not resolved_key:
            return None
        headers = {
            "Authorization": f"Bearer {resolved_key}",
            "Accept": "application/json",
        }
        encoded_id = urllib.parse.quote(gen_clean, safe="")
        gen_url = f"{self.base_url.rstrip('/')}/generation?id={encoded_id}"
        from botex.providers.http_pool import get_sync_client

        try:
            resp = get_sync_client().get(gen_url, headers=headers, timeout=timeout)
            if resp.status_code == 404:
                raise _GenerationNotIndexedError(gen_clean)
            if resp.status_code >= 400:
                return None
            parsed_json = resp.json()
            if not isinstance(parsed_json, dict):
                return None
            inner = parsed_json.get("data")
            data = inner if isinstance(inner, dict) else parsed_json
            if not isinstance(data, dict) or not data:
                return None
            total_cost = _safe_float(
                data.get("total_cost") if data.get("total_cost") is not None else data.get("usage")
            )
            queue_ms = _safe_float(
                data.get("latency") if data.get("latency") is not None else data.get("queue_time")
            )
            gen_ms = _safe_float(data.get("generation_time"))
            t_prompt = _safe_int(
                data.get("native_tokens_prompt")
                if data.get("native_tokens_prompt") is not None
                else data.get("tokens_prompt"),
                0,
            )
            t_comp = _safe_int(
                data.get("native_tokens_completion")
                if data.get("native_tokens_completion") is not None
                else data.get("tokens_completion"),
                0,
            )
            t_cached = _safe_int(
                data.get("native_tokens_cached")
                if data.get("native_tokens_cached") is not None
                else data.get("cached_tokens"),
                0,
            )
            t_cache_write = _safe_int(
                data.get("native_tokens_cache_write")
                if data.get("native_tokens_cache_write") is not None
                else data.get("cache_write_tokens"),
                0,
            )
            return GenerationStats(
                generation_id=mask_secrets(str(data.get("id") or gen_clean)),
                model=mask_secrets(str(data.get("model") or "")),
                total_cost=total_cost,
                queue_time_ms=queue_ms,
                generation_time_ms=gen_ms,
                tokens_prompt=t_prompt,
                tokens_completion=t_comp,
                cached_tokens=t_cached,
                cache_write_tokens=t_cache_write,
                provider_name=mask_secrets(str(data.get("provider_name") or "")),
            )
        except _GenerationNotIndexedError:
            raise
        except Exception:
            return None

    def get_generation_stats(
        self,
        generation_id: str,
        api_key: Optional[str] = None,
        timeout: float = 2.0,
    ) -> Optional[GenerationStats]:
        try:
            return self._fetch_generation_stats_raw(
                generation_id=generation_id, api_key=api_key, timeout=timeout
            )
        except _GenerationNotIndexedError:
            return None


class NvidiaProvider(BaseProvider):
    """Adapter for NVIDIA NIM OpenAI-compatible API."""

    default_base_url: str = "https://integrate.api.nvidia.com/v1"
    default_api_key_env: str = "NVIDIA_API_KEY"

    def __init__(self, name: str = "nvidia", config: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(name=name, config=config)

    def get_default_headers(self) -> Optional[Dict[str, str]]:
        if self.config.get("attribution_headers", False):
            return app_headers()
        return None

    def get_extra_body(self, allow_non_zdr: bool = False, model: str = "") -> Dict[str, Any]:
        extra = copy.deepcopy(self.config.get("extra_body") or {})
        if "chat_template_kwargs" not in extra:
            extra["chat_template_kwargs"] = {"enable_thinking": True}
        return extra

    def prepare_request_payload(
        self,
        model: str,
        messages: list,
        tools: Optional[list] = None,
        max_tokens: int = 4000,
        temperature: float = 1.0,
        allow_non_zdr: bool = False,
        timeout: Optional[float] = None,
        **extra_kwargs: Any,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max(max_tokens, 4000),
            "temperature": temperature,
            "top_p": 0.95,
            "extra_body": self.get_extra_body(allow_non_zdr=allow_non_zdr, model=model),
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if timeout is not None:
            payload["timeout"] = timeout
        payload.update(extra_kwargs)
        return payload

    def resolve_api_key(
        self,
        explicit_key: Optional[str] = None,
        *args: Any,
        secrets_cfg: Optional[Dict[str, Any]] = None,
        explicit: Optional[str] = None,
        provider_cfg: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> str:
        key = explicit_key if explicit_key is not None else explicit
        if key:
            return str(key)
        key_env = (provider_cfg.get("api_key_env") if provider_cfg else None) or self.config.get(
            "api_key_env"
        )
        if key_env and os.environ.get(key_env):
            return str(os.environ[key_env])
        if os.environ.get("NVIDIA_API_KEY"):
            return str(os.environ["NVIDIA_API_KEY"])
        if os.environ.get("NVAPI_KEY"):
            return str(os.environ["NVAPI_KEY"])
        return super().resolve_api_key(
            explicit_key,
            *args,
            secrets_cfg=secrets_cfg,
            explicit=explicit,
            provider_cfg=provider_cfg,
            **kwargs,
        )

    def get_credits(self, api_key: Optional[str] = None) -> CreditsInfo:
        return CreditsInfo(
            supported=False,
            provider=self.name,
            label="NVIDIA NIM (No Credits API)",
        )


class GoogleAIStudioProvider(BaseProvider):
    """Adapter for Google AI Studio (Gemini) via its OpenAI-compatible API.

    Endpoint: ``https://generativelanguage.googleapis.com/v1beta/openai``.
    Key resolution: configured ``api_key_env`` (default GEMINI_API_KEY),
    then GOOGLE_API_KEY, then secrets (``<name>_api_key`` plus the
    google/gemini/aistudio aliases).

    Wire notes: the catalog publishes no pricing or supported_parameters —
    cost and tool gates rely on ``providers.google.pricing_overrides`` /
    ``capabilities`` declared in config. There is no credits/billing
    endpoint, so ``get_credits`` reports unsupported. Gemini thinking
    models may attach ``extra_content.google.thought_signature`` to
    assistant messages; the normalized response carries it through and the
    engine echoes it back verbatim — dropping it breaks multi-turn tool
    calling on thinking models.
    """

    default_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    default_api_key_env: str = "GEMINI_API_KEY"

    # OpenRouter-only request fields that must never reach the Google wire.
    # ``reasoning`` is the OpenRouter object form; Google takes the
    # top-level ``reasoning_effort`` string and ``google.*`` options.
    _OPENROUTER_ONLY_EXTRA_KEYS = frozenset(
        {"provider", "models", "transforms", "usage", "reasoning", "plugins"}
    )

    def get_default_headers(self) -> Optional[Dict[str, str]]:
        if self.config.get("attribution_headers", False):
            return app_headers()
        return None

    def get_extra_body(self, allow_non_zdr: bool = False, model: str = "") -> Dict[str, Any]:
        """Return extra_body with OpenRouter-only routing keys stripped.

        ``reasoning_effort`` and ``google.*`` options pass through; the
        OpenRouter ``provider``/``models``/``transforms``/``usage``/
        ``reasoning`` fields are dropped so a copied config cannot leak
        unknown fields onto the Google wire.
        """
        extra = copy.deepcopy(self.config.get("extra_body") or {})
        for key in self._OPENROUTER_ONLY_EXTRA_KEYS:
            extra.pop(key, None)
        return extra

    def resolve_api_key(
        self,
        explicit_key: Optional[str] = None,
        *args: Any,
        secrets_cfg: Optional[Dict[str, Any]] = None,
        explicit: Optional[str] = None,
        provider_cfg: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> str:
        key = explicit_key if explicit_key is not None else explicit
        if key:
            return str(key)
        key_env = (provider_cfg.get("api_key_env") if provider_cfg else None) or self.config.get(
            "api_key_env"
        )
        if key_env and os.environ.get(key_env):
            return str(os.environ[key_env])
        gemini_key = os.environ.get("GEMINI_API_KEY")
        google_key = os.environ.get("GOOGLE_API_KEY")
        if gemini_key and google_key and gemini_key != google_key:
            if not getattr(self, "_key_precedence_warned", False):
                self._key_precedence_warned = True
                sys.stderr.write(
                    "[BoteX] Both GEMINI_API_KEY and GOOGLE_API_KEY are set with "
                    "different values — using GEMINI_API_KEY (higher precedence).\n"
                )
        if gemini_key:
            return str(gemini_key)
        if google_key:
            return str(google_key)
        resolved = super().resolve_api_key(
            explicit_key,
            *args,
            secrets_cfg=secrets_cfg,
            explicit=explicit,
            provider_cfg=provider_cfg,
            **kwargs,
        )
        if resolved:
            return resolved
        # Cross-name secrets aliases — a provider registered under the
        # "aistudio"/"gemini" alias still finds the canonical key.
        sec = secrets_cfg or {}
        for sec_key in ("google_api_key", "gemini_api_key", "aistudio_api_key"):
            found = sec.get(sec_key)
            if found:
                return str(found)
        return ""

    def get_credits(self, api_key: Optional[str] = None) -> CreditsInfo:
        return CreditsInfo(
            supported=False,
            provider=self.name,
            label="Google AI Studio (no credits API)",
        )

    def is_retryable(self, exc: BaseException) -> bool:
        if super().is_retryable(exc):
            return True
        # Gemini signals transient cluster pressure as 503 "overloaded" —
        # unbilled and safe to retry, unlike other 5xx.
        return status_code_of(exc) == 503 and "overload" in _exception_text_with_body(exc)


class VertexAIProvider(BaseProvider):
    """Adapter for Google Cloud Vertex AI Gemini via Application Default Credentials."""

    default_api_key_env: str = "GOOGLE_APPLICATION_CREDENTIALS"
    _OPENROUTER_ONLY_EXTRA_KEYS = GoogleAIStudioProvider._OPENROUTER_ONLY_EXTRA_KEYS

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._adc_lock = threading.Lock()
        self._adc_cache: Optional[Tuple[Any, Optional[str]]] = None

    @staticmethod
    def _canonical_model_slug(value: Any) -> str:
        slug = str(value or "").strip()
        if not slug:
            return ""
        if "/" in slug:
            owner, bare = slug.split("/", 1)
            if owner != "google":
                return slug
            return f"google/{bare}"
        if slug.startswith("gemini-"):
            return f"google/{slug}"
        return slug

    @staticmethod
    def _validate_project_id(project_id: str) -> str:
        value = str(project_id or "").strip()
        if not _VERTEX_PROJECT_RE.fullmatch(value):
            raise ValueError("Invalid Google Cloud project id")
        return value

    @staticmethod
    def _validate_location(location: str) -> str:
        value = str(location or "").strip()
        if not _VERTEX_LOCATION_RE.fullmatch(value):
            raise ValueError("Invalid Vertex AI location")
        return value

    @staticmethod
    def _build_base_url(project_id: str, location: str) -> str:
        project = VertexAIProvider._validate_project_id(project_id)
        loc = VertexAIProvider._validate_location(location)
        host = (
            "aiplatform.googleapis.com" if loc == "global" else f"{loc}-aiplatform.googleapis.com"
        )
        return f"https://{host}/v1/projects/{project}/locations/{loc}/endpoints/openapi"

    @property
    def base_url(self) -> str:
        return self._build_base_url(self._project_id(self.config), self._location(self.config))

    def _load_adc_unlocked(self) -> Optional[Tuple[Any, Optional[str]]]:
        if self._adc_cache is not None:
            return self._adc_cache
        try:
            import google.auth
            from google.auth.exceptions import DefaultCredentialsError
        except (ImportError, AttributeError):
            return None
        try:
            detected = google.auth.default(scopes=list(_VERTEX_ADC_SCOPES))
        except DefaultCredentialsError:
            return None
        except Exception as exc:
            logging.getLogger(__name__).debug("Vertex ADC discovery failed: %s", type(exc).__name__)
            return None
        try:
            credentials, detected_project = detected
        except (TypeError, ValueError):
            return None
        self._adc_cache = (credentials, detected_project)
        return self._adc_cache

    def _get_adc_token(self, force_refresh: bool = False) -> str:
        with self._adc_lock:
            adc = self._load_adc_unlocked()
            if adc is None:
                return ""
            credentials, _ = adc
            try:
                if (
                    force_refresh
                    or not getattr(credentials, "valid", False)
                    or bool(getattr(credentials, "expired", False))
                ):
                    from google.auth.transport.requests import Request

                    credentials.refresh(Request())
            except Exception as exc:
                logging.getLogger(__name__).debug(
                    "Vertex ADC refresh failed: %s", type(exc).__name__
                )
                return ""
            token = getattr(credentials, "token", None)
            return str(token) if token else ""

    def _project_id(self, provider_cfg: Optional[Dict[str, Any]] = None) -> str:
        for cfg in (provider_cfg, self.config):
            if isinstance(cfg, dict):
                value = str(cfg.get("project_id") or "").strip()
                if value:
                    return value
        for env_key in ("GOOGLE_CLOUD_PROJECT", "VERTEX_PROJECT_ID"):
            value = str(os.environ.get(env_key) or "").strip()
            if value:
                return value
        with self._adc_lock:
            adc = self._load_adc_unlocked()
        if adc is not None:
            return str(adc[1] or "").strip()
        return ""

    def _location(self, provider_cfg: Optional[Dict[str, Any]] = None) -> str:
        for cfg in (provider_cfg, self.config):
            if isinstance(cfg, dict):
                value = str(cfg.get("location") or "").strip()
                if value:
                    return value
        for env_key in ("GOOGLE_CLOUD_LOCATION", "VERTEX_LOCATION"):
            value = str(os.environ.get(env_key) or "").strip()
            if value:
                return value
        return "global"

    def resolve_api_key(
        self,
        explicit_key: Optional[str] = None,
        *args: Any,
        explicit: Optional[str] = None,
        provider_cfg: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> str:
        del args, kwargs
        key = explicit_key if explicit_key is not None else explicit
        if key:
            return str(key)
        project_id = self._project_id(provider_cfg)
        try:
            self._validate_project_id(project_id)
        except ValueError:
            return ""
        return self._get_adc_token()

    def get_client(
        self,
        api_key: Optional[str] = None,
        client_factory: Any = None,
        provider_cfg: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Any:
        if client_factory is None:
            client_factory = _async_openai_factory()
        merged_cfg = {**self.config, **(provider_cfg or {})}
        project_id = self._validate_project_id(self._project_id(merged_cfg))
        location = self._validate_location(self._location(merged_cfg))
        base_url = self._build_base_url(project_id, location)

        async def _token_provider() -> str:
            return await asyncio.to_thread(self._get_adc_token)

        resolved_credential: Any = str(api_key) if api_key is not None else _token_provider
        send_headers = merged_cfg.get("attribution_headers")
        default_headers = app_headers() if send_headers else None

        factory_kwargs: Dict[str, Any] = {}
        if resolve_retry_config(merged_cfg.get("retry"))["enabled"]:
            factory_kwargs["max_retries"] = 0
        from botex.providers.http_pool import get_async_client

        factory_kwargs["http_client"] = kwargs.pop("http_client", None) or get_async_client()
        factory_kwargs.update(kwargs)
        return client_factory(
            base_url=base_url,
            api_key=resolved_credential,
            default_headers=default_headers,
            **factory_kwargs,
        )

    def prepare_request_payload(
        self,
        model: str,
        messages: list,
        tools: Optional[list] = None,
        max_tokens: int = 4000,
        temperature: float = 0.2,
        allow_non_zdr: bool = False,
        timeout: Optional[float] = None,
        **extra_kwargs: Any,
    ) -> Dict[str, Any]:
        prepared = super().prepare_request_payload(
            model,
            messages,
            tools=tools,
            max_tokens=max_tokens,
            temperature=temperature,
            allow_non_zdr=allow_non_zdr,
            timeout=timeout,
            **extra_kwargs,
        )
        prepared["model"] = self._canonical_model_slug(model)
        return prepared

    def get_model_capabilities(self, model: str) -> Dict[str, Any]:
        caps = super().get_model_capabilities(self._canonical_model_slug(model))
        if not caps and isinstance(model, str) and model.strip().startswith("gemini-"):
            caps = super().get_model_capabilities(model)
        return caps

    def get_extra_body(self, allow_non_zdr: bool = False, model: str = "") -> Dict[str, Any]:
        extra = copy.deepcopy(self.config.get("extra_body") or {})
        for key in self._OPENROUTER_ONLY_EXTRA_KEYS:
            extra.pop(key, None)
        return extra

    def is_retryable(self, exc: BaseException) -> bool:
        if super().is_retryable(exc):
            return True
        return status_code_of(exc) == 503 and "overload" in _exception_text_with_body(exc)

    def wallet_cache_identity(self, provider_cfg: Optional[Dict[str, Any]] = None) -> str:
        project_id = self._project_id(provider_cfg)
        location = self._location(provider_cfg)
        if not project_id:
            return ""
        return f"{project_id}:{location}"

    def _configured_catalog_slugs(self) -> List[str]:
        slugs: List[str] = []

        def add(value: Any) -> None:
            slug = self._canonical_model_slug(value)
            if slug and slug not in slugs:
                slugs.append(slug)

        models = self.config.get("models")
        if isinstance(models, list):
            for item in models:
                add(item)
        fallbacks = self.config.get("model_fallbacks")
        if isinstance(fallbacks, list):
            for item in fallbacks:
                add(item)
        capabilities = self.config.get("capabilities")
        if isinstance(capabilities, dict):
            for item in capabilities:
                add(item)
        return slugs

    def fetch_catalog(
        self,
        api_key: str,
        timeout: float = 30.0,
        incident_sink: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
    ) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        capabilities = self.config.get("capabilities")
        if not isinstance(capabilities, dict):
            capabilities = {}
        overrides = self.config.get("pricing_overrides")
        if not isinstance(overrides, dict):
            overrides = {}
        for slug in self._configured_catalog_slugs():
            bare = slug.split("/", 1)[-1]
            caps = capabilities.get(slug)
            if not isinstance(caps, dict):
                caps = capabilities.get(bare)
            if not isinstance(caps, dict):
                caps = {}
            entry: Dict[str, Any] = {
                "id": slug,
                "name": bare.replace("-", " ").title(),
            }
            context_length = caps.get("context_length", caps.get("context_window"))
            try:
                if context_length is not None:
                    entry["context_length"] = max(0, int(context_length))
            except (TypeError, ValueError):
                pass
            if caps.get("supports_tools") is not None:
                entry["supports_tools"] = bool(caps.get("supports_tools"))
            if caps.get("supports_vision") is not None:
                entry["supports_vision"] = bool(caps.get("supports_vision"))
            pricing = overrides.get(slug)
            if not isinstance(pricing, dict):
                pricing = overrides.get(bare)
            if not isinstance(pricing, dict) and ("input" in overrides or "output" in overrides):
                pricing = overrides
            if isinstance(pricing, dict):
                input_price = _safe_float(
                    pricing.get("input", pricing.get("input_usd_per_million"))
                )
                output_price = _safe_float(
                    pricing.get("output", pricing.get("output_usd_per_million"))
                )
                if input_price is not None or output_price is not None:
                    entry["pricing"] = {
                        "prompt": input_price or 0.0,
                        "completion": output_price or 0.0,
                    }
            entries.append(entry)
        return entries

    def _preferred_quota_models(self) -> set:
        return {slug.split("/", 1)[-1].lower() for slug in self._configured_catalog_slugs()}

    def _parse_quota_windows(
        self, payload: Dict[str, Any], location: str
    ) -> Tuple[Dict[str, Any], ...]:
        metrics = payload.get("metrics") if isinstance(payload, dict) else None
        if not isinstance(metrics, list):
            return ()
        preferred_models = self._preferred_quota_models()
        scored: List[Tuple[int, int, Dict[str, Any]]] = []
        seen = set()
        order = 0
        for metric_obj in metrics:
            if not isinstance(metric_obj, dict):
                continue
            metric_name = str(metric_obj.get("metric") or "")
            display_name = str(metric_obj.get("displayName") or metric_name.rsplit("/", 1)[-1])
            haystack = f"{metric_name} {display_name}".lower()
            if not (
                ("generate_content" in haystack or "online_prediction" in haystack)
                and ("request" in haystack or "token" in haystack)
            ):
                continue
            limits = metric_obj.get("consumerQuotaLimits")
            if not isinstance(limits, list):
                continue
            unit = "tokens" if "token" in haystack else "requests"
            base_score = 4 if "generate_content" in haystack else 3
            base_score += 2 if "token" in haystack else 1
            for limit_obj in limits:
                if not isinstance(limit_obj, dict):
                    continue
                buckets = [b for b in limit_obj.get("quotaBuckets") or [] if isinstance(b, dict)]
                if not buckets:
                    continue

                def bucket_score(bucket: Dict[str, Any], metric_score: int = base_score) -> int:
                    dimensions = bucket.get("dimensions")
                    if not isinstance(dimensions, dict):
                        dimensions = {}
                    score = metric_score
                    region = str(
                        dimensions.get("region") or dimensions.get("location") or ""
                    ).lower()
                    if location != "global" and region == location.lower():
                        score += 4
                    elif location == "global" and not region:
                        score += 2
                    base_model = str(dimensions.get("base_model") or "").lower()
                    if base_model in preferred_models:
                        score += 6
                    elif base_model.startswith("gemini"):
                        score += 3
                    if not dimensions:
                        score += 1
                    return score

                bucket = max(buckets, key=bucket_score)
                dimensions = bucket.get("dimensions")
                if not isinstance(dimensions, dict):
                    dimensions = {}
                dedupe_key = (
                    metric_name,
                    tuple(sorted((str(k), str(v)) for k, v in dimensions.items())),
                )
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                raw_limit = bucket.get("effectiveLimit", bucket.get("defaultLimit"))
                limit_value = _safe_float(raw_limit)
                if limit_value is None or limit_value < 0:
                    continue
                row = {
                    "name": display_name[:120] or metric_name[:120],
                    "limit": limit_value,
                    "current_usage": 0.0,
                    "percentage": 0.0,
                    "unit": unit,
                }
                scored.append((bucket_score(bucket), order, row))
                order += 1
        scored.sort(key=lambda item: (-item[0], item[1]))
        return tuple(item[2] for item in scored[:_VERTEX_QUOTA_MAX_WINDOWS])

    def _fetch_quota_windows(
        self, project_id: str, token: str
    ) -> Tuple[Tuple[Dict[str, Any], ...], str]:
        url = (
            "https://serviceusage.googleapis.com/v1beta1/projects/"
            f"{project_id}/services/aiplatform.googleapis.com/consumerQuotaMetrics"
        )
        headers = {"Authorization": f"Bearer {token}"}
        metrics: List[Dict[str, Any]] = []
        try:
            from botex.providers.http_pool import get_sync_client

            client = get_sync_client()
            page_token = ""
            for _page in range(3):
                params = {"pageToken": page_token} if page_token else None
                resp = client.get(url, headers=headers, params=params, timeout=8.0)
                status = getattr(resp, "status_code", 200)
                if isinstance(status, int) and status >= 400:
                    return (), f"Vertex quota lookup unavailable (HTTP {status})"
                body = resp.json()
                if not isinstance(body, dict):
                    break
                page_metrics = body.get("metrics")
                if isinstance(page_metrics, list):
                    metrics.extend(item for item in page_metrics if isinstance(item, dict))
                page_token = str(body.get("nextPageToken") or "")
                if not page_token:
                    break
            return self._parse_quota_windows({"metrics": metrics}, self._location(self.config)), ""
        except Exception as exc:
            return (), f"Vertex quota lookup unavailable ({type(exc).__name__})"

    def _ledger_spend_usd(self) -> float:
        try:
            from botex.providers.analytics import load_analytics
        except ImportError:
            return 0.0
        try:
            records = load_analytics() or []
        except Exception:
            return 0.0
        since_raw = str(self.config.get("credit_grant_since") or "").strip()
        since_date = None
        if since_raw:
            try:
                since_date = date.fromisoformat(since_raw[:10])
            except ValueError:
                since_date = None
        total = 0.0
        for record in records:
            if not isinstance(record, dict):
                continue
            if str(record.get("provider") or "").strip().lower() != "vertex":
                continue
            if since_date is not None:
                stamp = str(record.get("timestamp") or "")
                try:
                    record_date = date.fromisoformat(stamp[:10])
                except ValueError:
                    continue
                if record_date < since_date:
                    continue
            cost = _safe_float(record.get("cost_usd"))
            if cost is not None and cost > 0:
                total += cost
        return round(total, 6)

    def get_credits(self, api_key: Optional[str] = None) -> CreditsInfo:
        project_raw = self._project_id(self.config)
        location_raw = self._location(self.config)
        token = str(api_key) if api_key else self._get_adc_token()
        if not project_raw or not token:
            return CreditsInfo(
                supported=False,
                provider=self.name,
                label="Google Cloud Vertex AI (ADC not configured)",
                error="Set GOOGLE_APPLICATION_CREDENTIALS and GOOGLE_CLOUD_PROJECT",
            )
        try:
            project_id = self._validate_project_id(project_raw)
            location = self._validate_location(location_raw)
        except ValueError as exc:
            return CreditsInfo(
                supported=False,
                provider=self.name,
                label="Google Cloud Vertex AI (invalid configuration)",
                error=str(exc),
            )
        quota_windows, quota_error = self._fetch_quota_windows(project_id, token)
        usage_usd = self._ledger_spend_usd()
        grant = _safe_float(self.config.get("credit_grant_usd"))
        limit_usd = grant if grant is not None and grant > 0 else None
        resets_at = str(self.config.get("credit_grant_expires_at") or "").strip() or None
        limit_remaining = None
        if limit_usd is not None:
            limit_remaining = round(max(0.0, limit_usd - usage_usd), 6)
        supported = limit_usd is not None or bool(quota_windows) or usage_usd > 0
        raw_data = {
            "quota": {"available": not quota_error, "window_count": len(quota_windows)},
            "ledger": {"spend_usd": usage_usd},
        }
        if limit_usd is not None:
            raw_data["credit_grant"] = {
                "limit_usd": limit_usd,
                "expires_at": resets_at,
                "since": str(self.config.get("credit_grant_since") or "") or None,
            }
        return CreditsInfo(
            supported=supported,
            provider=self.name,
            usage_usd=usage_usd,
            spend_usd=usage_usd,
            limit_usd=limit_usd,
            limit_remaining_usd=limit_remaining,
            balance_usd=None,
            is_free_tier=False,
            label=f"Vertex AI ({project_id} · {location})",
            error=quota_error or None,
            raw_data=raw_data,
            units="usd",
            quota_windows=quota_windows,
            resets_at=resets_at,
        )


class GroqProvider(BaseProvider):
    """Adapter for GroqCloud's OpenAI-compatible API.

    Endpoint: ``https://api.groq.com/openai/v1``. Key resolution follows
    the base contract: configured ``api_key_env`` (default
    ``GROQ_API_KEY``), then ``secrets.<name>_api_key``. Free-plan limits
    are per-model RPM/RPD/TPM/TPD enforced org-wide — declared under
    ``rate_limits.groq``; there is no credits API. Unsupported OpenAI
    fields (``messages[].name``, ``logprobs``, ``n != 1``) are rejected
    upstream with HTTP 400 — the engine never emits them.
    """

    default_base_url: str = "https://api.groq.com/openai/v1"
    default_api_key_env: str = "GROQ_API_KEY"

    def get_extra_body(self, allow_non_zdr: bool = False, model: str = "") -> Dict[str, Any]:
        """extra_body with per-model ``reasoning_effort``.

        ``openai/gpt-oss-*`` accepts only ``low``/``medium``/``high`` —
        ``"none"`` is rejected upstream with HTTP 400 — while Qwen3
        reasoning models take ``"none"`` to disable thinking. Any other
        slug gets no ``reasoning_effort`` key at all.
        """
        extra = super().get_extra_body(allow_non_zdr=allow_non_zdr, model=model)
        slug = (model or "").lower()
        if "gpt-oss" in slug:
            extra["reasoning_effort"] = "low"
        elif "qwen3" in slug:
            extra["reasoning_effort"] = "none"
        else:
            extra.pop("reasoning_effort", None)
        return extra

    def get_credits(self, api_key: Optional[str] = None) -> CreditsInfo:
        return CreditsInfo(
            supported=False,
            provider=self.name,
            label="GroqCloud (no credits API)",
        )


class CloudflareWorkersAIProvider(BaseProvider):
    """Adapter for Cloudflare Workers AI's OpenAI-compatible endpoint.

    Endpoint: ``https://api.cloudflare.com/client/v4/accounts/
    {account_id}/ai/v1`` — ``{account_id}`` resolves from the provider
    config ``account_id`` key, then the ``CLOUDFLARE_ACCOUNT_ID`` env
    var; an explicit literal ``base_url`` without the placeholder is
    used verbatim. Auth is ``Authorization: Bearer <token>`` via
    ``api_key_env`` (default ``CLOUDFLARE_API_TOKEN``, ``CF_API_TOKEN``
    accepted as fallback).

    Model ids are namespaced (``@cf/<author>/<model>``). The free
    allocation is 10,000 Neurons/day (resets 00:00 UTC); over-quota
    requests fail with HTTP 429 rather than billing. There is no
    credits API. ``fetch_catalog`` queries the native
    ``/ai/models/search`` route first, falling back to the OpenAI-style
    ``/models`` route only when the native one fails.
    """

    default_api_key_env: str = "CLOUDFLARE_API_TOKEN"
    _ACCOUNT_ID_PLACEHOLDER = "{account_id}"
    _ACCOUNT_ID_ENV = "CLOUDFLARE_ACCOUNT_ID"
    _BASE_URL_TEMPLATE = "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1"

    @property
    def base_url(self) -> str:
        raw = str(self.config.get("base_url") or self._BASE_URL_TEMPLATE).strip()
        if self._ACCOUNT_ID_PLACEHOLDER in raw:
            acct = self._account_id()
            # Keep the placeholder when unresolved so _require_account_id
            # can still detect the missing account id.
            if acct:
                raw = raw.replace(self._ACCOUNT_ID_PLACEHOLDER, acct)
        return _validate_base_url(raw, provider_name=self.name, cfg=self.config)

    def _account_id(self) -> str:
        cfg_id = str(self.config.get("account_id") or "").strip()
        if cfg_id:
            return cfg_id
        return str(os.environ.get(self._ACCOUNT_ID_ENV) or "").strip()

    def _require_account_id(self) -> None:
        if self._ACCOUNT_ID_PLACEHOLDER in self.base_url:
            raise ValueError(
                "Cloudflare Workers AI provider requires an account id: set "
                "providers.cloudflare.account_id in botex.config(.local).json "
                f"or the {self._ACCOUNT_ID_ENV} env var."
            )

    def get_client(self, *args: Any, **kwargs: Any) -> Any:
        self._require_account_id()
        # BaseProvider.get_client prefers an explicit provider_cfg["base_url"];
        # inject the account-id-resolved URL so the {account_id} placeholder
        # never reaches the HTTP client.
        if "provider_cfg" in kwargs:
            pcfg = dict(kwargs["provider_cfg"] or {})
            pcfg["base_url"] = self.base_url
            kwargs["provider_cfg"] = pcfg
        elif len(args) >= 3:
            args = list(args)
            pcfg = dict(args[2] or {})
            pcfg["base_url"] = self.base_url
            args[2] = pcfg
        else:
            kwargs["provider_cfg"] = {"base_url": self.base_url}
        return super().get_client(*args, **kwargs)

    def resolve_api_key(
        self,
        explicit_key: Optional[str] = None,
        *args: Any,
        secrets_cfg: Optional[Dict[str, Any]] = None,
        explicit: Optional[str] = None,
        provider_cfg: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> str:
        key = explicit_key if explicit_key is not None else explicit
        if key:
            return str(key)
        key_env = (
            (provider_cfg or {}).get("api_key_env")
            or self.config.get("api_key_env")
            or self.api_key_env
        )
        for env_name in (key_env, "CLOUDFLARE_API_TOKEN", "CF_API_TOKEN"):
            val = os.environ.get(env_name)
            if val:
                return str(val)
        resolved = super().resolve_api_key(
            explicit_key,
            *args,
            secrets_cfg=secrets_cfg,
            explicit=explicit,
            provider_cfg=provider_cfg,
            **kwargs,
        )
        if resolved:
            return resolved
        # Cross-name secrets aliases — a provider registered under the
        # "workers-ai"/"cf-workers-ai" alias still finds the canonical key.
        sec = secrets_cfg or {}
        for sec_key in ("cloudflare_api_key", "workers_ai_api_key", "cf_api_key"):
            found = sec.get(sec_key)
            if found:
                return str(found)
        return ""

    def fetch_catalog(
        self,
        api_key: Optional[str] = None,
        timeout: float = 10.0,
        *,
        incident_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch the model list from the native search route first.

        The account-scoped OpenAI-style ``GET {base_url}/models``
        deterministically fails with HTTP 405 (error code 7001), so the
        native ``GET {account_base}/ai/models/search`` endpoint is
        queried first and its ``result[].name`` values normalized to
        OpenAI ``{data: [...]}`` entries. Only when the native route
        raises does the OpenAI-style fallback in ``BaseProvider`` run,
        so a plan/endpoint drift on the native route still yields a
        catalog.

        ``incident_sink`` receives one redacted record per attempt: a local
        ``catalog_skipped_unconfigured`` when the account id is unresolved,
        ``catalog_models_native`` for the primary route and
        ``catalog_models_openai`` for the fallback — every attempt's
        evidence is preserved, none silently discarded (plan 060).
        """
        resolved_key = self.resolve_api_key(explicit_key=api_key)
        headers = {"Accept": "application/json"}
        if resolved_key:
            headers["Authorization"] = f"Bearer {resolved_key}"
        try:
            self._require_account_id()
        except Exception as exc:
            emit_incident_safe(
                incident_sink,
                build_incident_record(
                    provider=self.name,
                    operation="catalog_skipped_unconfigured",
                    method="GET",
                    url=self.base_url,
                    headers=headers,
                    exception=exc,
                ),
            )
            raise
        account_base = self.base_url.rstrip("/")
        if account_base.endswith("/ai/v1"):
            account_base = account_base[: -len("/ai/v1")]
        base_search_url = f"{account_base}/ai/models/search?task=Text%20Generation&per_page=100"
        from botex.providers.http_pool import get_sync_client

        started = time.monotonic()
        resp: Any = None
        data: Any = None
        all_items: List[Dict[str, Any]] = []
        url = base_search_url
        try:
            resp = get_sync_client().get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            data = resp.json() or {}
        except Exception as exc:
            emit_incident_safe(
                incident_sink,
                build_incident_record(
                    provider=self.name,
                    operation="catalog_models_native",
                    method="GET",
                    url=url,
                    headers=headers,
                    response_status=getattr(resp, "status_code", None),
                    response_headers=getattr(resp, "headers", None),
                    response_body=data,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    exception=exc,
                ),
            )
            # Preserve the native failure evidence, then let the
            # OpenAI-style fallback try the legacy /models route; its
            # own failure records already come from BaseProvider.
            return super().fetch_catalog(
                api_key=api_key, timeout=timeout, incident_sink=incident_sink
            )
        emit_incident_safe(
            incident_sink,
            build_incident_record(
                provider=self.name,
                operation="catalog_models_native",
                method="GET",
                url=url,
                headers=headers,
                response_status=getattr(resp, "status_code", None),
                response_headers=getattr(resp, "headers", None),
                response_body=data,
                duration_ms=int((time.monotonic() - started) * 1000),
            ),
        )
        items = data.get("result") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        all_items.extend(i for i in items if isinstance(i, dict))

        result_info = data.get("result_info") if isinstance(data, dict) else None
        total_pages = 1
        if isinstance(result_info, dict):
            try:
                total_pages = min(int(result_info.get("total_pages") or 1), 5)
            except (TypeError, ValueError):
                total_pages = 1
        for page in range(2, total_pages + 1):
            page_url = f"{base_search_url}&page={page}"
            try:
                page_resp = get_sync_client().get(page_url, headers=headers, timeout=timeout)
                page_resp.raise_for_status()
                page_data = page_resp.json() or {}
                page_items = page_data.get("result") if isinstance(page_data, dict) else None
                if isinstance(page_items, list):
                    all_items.extend(i for i in page_items if isinstance(i, dict))
            except Exception:
                break

        def _is_eligible_cf_chat_model(item: Dict[str, Any]) -> bool:
            name = item.get("name")
            if not isinstance(name, str) or not name:
                return False
            task_obj = item.get("task")
            if isinstance(task_obj, dict):
                task_name = str(task_obj.get("name") or "").strip()
                if task_name and task_name.lower() != "text generation":
                    return False
            props = item.get("properties")
            if isinstance(props, list):
                for prop in props:
                    if not isinstance(prop, dict):
                        continue
                    pid = str(prop.get("property_id") or "").strip().lower()
                    val = str(prop.get("value") or "").strip().lower()
                    if pid in ("partner", "lora") and val in ("true", "1", "yes"):
                        return False
            return True

        return [{"id": item["name"]} for item in all_items if _is_eligible_cf_chat_model(item)]

    def get_credits(self, api_key: Optional[str] = None) -> CreditsInfo:
        return CreditsInfo(
            supported=False,
            provider=self.name,
            label="Cloudflare Workers AI (no credits API)",
        )


class GenericOpenAIProvider(BaseProvider):
    """Adapter for generic OpenAI-compatible API endpoints."""

    default_base_url: str = "https://openrouter.ai/api/v1"
    default_api_key_env: str = "OPENROUTER_API_KEY"

    def __init__(self, name: str = "generic", config: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(name=name, config=config)
        if self.name.lower() in ("openai", "generic_openai") and "api_key_env" not in self.config:
            self._default_api_key_env = "OPENAI_API_KEY"
            self._default_base_url = "https://api.openai.com/v1"
        else:
            self._default_api_key_env = "OPENROUTER_API_KEY"
            self._default_base_url = "https://openrouter.ai/api/v1"

    @property
    def base_url(self) -> str:
        return _validate_base_url(
            self.config.get("base_url") or self._default_base_url,
            provider_name=self.name,
            cfg=self.config,
        )

    @property
    def api_key_env(self) -> str:
        return str(self.config.get("api_key_env") or self._default_api_key_env)

    def get_default_headers(self) -> Optional[Dict[str, str]]:
        if self.config.get("attribution_headers", False):
            return app_headers()
        return None

    def get_credits(self, api_key: Optional[str] = None) -> CreditsInfo:
        return CreditsInfo(supported=False, provider=self.name)

    def fetch_catalog(
        self,
        api_key: Optional[str] = None,
        timeout: float = 10.0,
        *,
        incident_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[Dict[str, Any]]:
        """Query /models, falling back across loopback ports (:8080 vs :11434) for local LLMs."""
        try:
            return super().fetch_catalog(
                api_key=api_key, timeout=timeout, incident_sink=incident_sink
            )
        except Exception:
            if self.name.lower().strip() not in ("ollama", "bielik", "local"):
                raise
            resolved_cfg = resolve_local_llm_base_url(self.name, self.config)
            alt_base = str(resolved_cfg.get("base_url") or "").strip().rstrip("/")
            if not alt_base or alt_base == self.base_url.rstrip("/"):
                raise
            self.config = dict(self.config)
            self.config["base_url"] = alt_base
            return super().fetch_catalog(
                api_key=api_key, timeout=timeout, incident_sink=incident_sink
            )


_LOCAL_LLM_LOG = logging.getLogger(__name__)
LOCAL_LLM_BASE_URL_CANDIDATES = (
    "http://127.0.0.1:8080/v1",
    "http://127.0.0.1:11434/v1",
)
_LOCAL_LLM_BASE_URL_RESOLVED: Dict[Any, str] = {}


def resolve_local_llm_base_url(prov_name: str, prov_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Return ``prov_cfg`` with a verified loopback ``base_url`` for local LLMs."""
    configured = str(prov_cfg.get("base_url") or "").strip().rstrip("/")
    is_loopback = (
        prov_name in ("ollama", "bielik", "local")
        or "127.0.0.1" in configured
        or "localhost" in configured
    )
    if not is_loopback:
        return prov_cfg
    cache_key = (prov_name, configured)
    cached = _LOCAL_LLM_BASE_URL_RESOLVED.get(cache_key)
    if cached:
        out = dict(prov_cfg)
        out["base_url"] = cached
        return out

    from botex.providers.http_pool import get_sync_client

    client = get_sync_client()
    candidates = [configured] if configured else []
    candidates += [c for c in LOCAL_LLM_BASE_URL_CANDIDATES if c.rstrip("/") != configured]
    candidates = list(dict.fromkeys(candidates))
    for candidate in candidates:
        try:
            resp = client.get(candidate.rstrip("/") + "/models", timeout=4.0)
            if resp.status_code < 400:
                _LOCAL_LLM_BASE_URL_RESOLVED[cache_key] = candidate
                _LOCAL_LLM_LOG.info(
                    "Local LLM endpoint for '%s' resolved to %s", prov_name, candidate
                )
                out = dict(prov_cfg)
                out["base_url"] = candidate
                return out
        except Exception:
            continue
    _LOCAL_LLM_LOG.warning(
        "Local LLM endpoint probe failed for '%s' (tried: %s) — using config as-is",
        prov_name,
        ", ".join(candidates) or "none",
    )
    return prov_cfg


def _bielik_version_key(mid: str) -> Tuple[int, int]:
    m = re.search(r"v(\d+)\.(\d+)", mid.lower())
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def resolve_local_model_id(requested_model: str, available_ids: Sequence[str]) -> str:
    """Match a requested model alias against live server model IDs.

    Handles ``llama-server`` Router Mode uppercasing ``:latest`` to ``:LATEST``
    and maps legacy Bielik aliases (``bielik:latest``, ``bielik-direct:latest``,
    ``bielik:11b``, ``SpeakLeash/bielik-*``) onto loaded GGUF slugs.
    """
    req = (requested_model or "").strip()
    ids = [m for m in available_ids if isinstance(m, str) and m.strip()]
    if not req or not ids:
        return requested_model
    if req in ids:
        return req
    req_low = req.lower()
    for mid in ids:
        if mid.lower() == req_low:
            return mid
    if ":" not in req:
        tagged = f"{req}:latest"
        for mid in ids:
            if mid.lower() == tagged.lower():
                return mid
    if "bielik" in req_low:
        bielik_matches = [mid for mid in ids if "bielik" in mid.lower()]
        if bielik_matches:
            # Prefer the newest release tag: a hard v3.1 pin kept swapping the
            # router away from whatever GGUF the operator actually deployed.
            return max(bielik_matches, key=_bielik_version_key)
    return requested_model


async def resolve_model_for_openai_client(client: Any, requested_model: str) -> str:
    """Best-effort alias resolution via ``client.models.list()``; falls back cleanly."""
    models_api = getattr(client, "models", None)
    if models_api is None or not callable(getattr(models_api, "list", None)):
        return requested_model
    try:
        resp = await models_api.list(timeout=2.0)
        raw_data = getattr(resp, "data", None) or []
        ids = [getattr(m, "id", "") for m in raw_data if getattr(m, "id", "")]
        return resolve_local_model_id(requested_model, ids)
    except Exception as e:
        _LOCAL_LLM_LOG.info(
            "Model alias resolution failed-open for '%s': %s", requested_model, type(e).__name__
        )
        return requested_model


def provider_forbids_stream(
    provider_name: str,
    provider_cfg: Optional[Dict[str, Any]] = None,
) -> bool:
    """True when the provider must be called non-streaming.

    Cloudflare Workers AI drops ``tool_calls`` deltas on streamed
    responses, so a stray ``stream: true`` — from config or a caller —
    must never reach the wire. Detected via the resolved provider class
    or the configured endpoint's hostname so un-resolved aliases still
    fail closed.
    """
    name = (provider_name or "").lower().strip()
    if name:
        try:
            if issubclass(ProviderRegistry.get_provider_class(name), CloudflareWorkersAIProvider):
                return True
        except Exception:
            pass
    if isinstance(provider_cfg, dict):
        base = str(provider_cfg.get("base_url") or "").strip()
        if base:
            try:
                host = (urllib.parse.urlparse(base).hostname or "").lower()
            except ValueError:
                host = ""
            return host == "api.cloudflare.com" or host.endswith(".cloudflare.com")
    return False


class ProviderRegistry:
    """Registry managing provider implementations and instantiation."""

    _registry: Dict[str, Type[BaseProvider]] = {}

    @classmethod
    def register(cls, name: str, provider_cls: Type[BaseProvider]) -> None:
        """Register a provider class under a normalized name."""
        if not (isinstance(provider_cls, type) and issubclass(provider_cls, BaseProvider)):
            raise TypeError("Provider class must inherit from BaseProvider")
        cls._registry[name.lower().strip()] = provider_cls

    @classmethod
    def get_provider_class(cls, name: str) -> Type[BaseProvider]:
        """Resolve provider class with exact match, substring heuristic, or fallback."""
        key = name.lower().strip()
        if key in cls._registry:
            return cls._registry[key]
        if "openrouter" in key and "openrouter" in cls._registry:
            return cls._registry["openrouter"]
        if "nvidia" in key and "nvidia" in cls._registry:
            return cls._registry["nvidia"]
        if ("google" in key or "aistudio" in key or "gemini" in key) and (
            "google" in cls._registry
        ):
            return cls._registry["google"]
        if "openai" in key:
            target = (
                cls._registry.get("openai")
                or cls._registry.get("generic_openai")
                or cls._registry.get("generic")
            )
            if target:
                return target
        return cls._registry.get("generic", GenericOpenAIProvider)

    @classmethod
    def get(
        cls,
        name: str,
        provider_cfg: Optional[Dict[str, Any]] = None,
        strict: bool = False,
    ) -> BaseProvider:
        """Instantiate a provider adapter for the given name and config."""
        key = name.lower().strip()
        if key in cls._registry:
            return cls._registry[key](name=name, config=provider_cfg)

        if "openrouter" in key and "openrouter" in cls._registry:
            return cls._registry["openrouter"](name=name, config=provider_cfg)
        if "nvidia" in key and "nvidia" in cls._registry:
            return cls._registry["nvidia"](name=name, config=provider_cfg)
        if ("google" in key or "aistudio" in key or "gemini" in key) and (
            "google" in cls._registry
        ):
            return cls._registry["google"](name=name, config=provider_cfg)
        if "openai" in key:
            target = (
                cls._registry.get("openai")
                or cls._registry.get("generic_openai")
                or cls._registry.get("generic")
            )
            if target:
                return target(name=name, config=provider_cfg)

        # For unknown providers: if strict or provider_cfg is None, raise ValueError
        if strict or provider_cfg is None:
            raise ValueError(f"Unknown provider: '{name}'")

        fallback_cls = cls._registry.get("generic", GenericOpenAIProvider)
        return fallback_cls(name=name, config=provider_cfg)

    create = get
    get_provider = get

    @classmethod
    def list_providers(cls) -> List[str]:
        """Return sorted list of explicitly registered provider names."""
        return sorted(cls._registry.keys())

    @classmethod
    def reset(cls) -> None:
        """Reset registry to default built-in providers."""
        cls._registry.clear()
        cls._register_defaults()

    @classmethod
    def _register_defaults(cls) -> None:
        cls.register("openrouter", OpenRouterProvider)
        cls.register("openrouter-free", OpenRouterProvider)
        cls.register("nvidia", NvidiaProvider)
        cls.register("google", GoogleAIStudioProvider)
        cls.register("aistudio", GoogleAIStudioProvider)
        cls.register("gemini", GoogleAIStudioProvider)
        cls.register("vertex", VertexAIProvider)
        cls.register("vertexai", VertexAIProvider)
        cls.register("vertex-ai", VertexAIProvider)
        cls.register("generic_openai", GenericOpenAIProvider)
        cls.register("generic", GenericOpenAIProvider)
        cls.register("openai", GenericOpenAIProvider)
        cls.register("groq", GroqProvider)
        cls.register("cloudflare", CloudflareWorkersAIProvider)
        cls.register("workers-ai", CloudflareWorkersAIProvider)
        cls.register("workers_ai", CloudflareWorkersAIProvider)
        cls.register("cf-workers-ai", CloudflareWorkersAIProvider)


# Initialize default registrations
ProviderRegistry._register_defaults()
default_registry = ProviderRegistry


# Backward-compatible module facade functions
def build_async_client(
    provider_name: str,
    provider_cfg: Dict[str, Any],
    api_key: Optional[str] = None,
    client_factory: Any = None,
) -> Any:
    """Construct the provider client via ProviderRegistry."""
    provider = ProviderRegistry.get(provider_name, provider_cfg or {})
    return provider.get_client(api_key=api_key, client_factory=client_factory)


def resolve_api_key(
    explicit: Optional[str],
    provider_name: str,
    provider_cfg: Dict[str, Any],
    secrets_cfg: Optional[Dict[str, Any]] = None,
) -> str:
    """Key resolution order: explicit param -> provider env var -> secrets."""
    provider = ProviderRegistry.get(provider_name, provider_cfg or {})
    return provider.resolve_api_key(explicit_key=explicit, secrets_cfg=secrets_cfg)


async def fetch_openrouter_generations_async(
    generation_ids: List[str],
    provider_name: str = "openrouter",
    provider_cfg: Optional[Dict[str, Any]] = None,
    api_key: str = "",
    timeout: float = 1.5,
    retry_delay_s: float = 0.4,
) -> Dict[str, Any]:
    """Fetch and aggregate OpenRouter /api/v1/generation records in parallel.

    Performs one short retry (``retry_delay_s``) for IDs that return HTTP 404
    due to OpenRouter's asynchronous analytics indexing lag.
    """
    unique_ids: List[str] = []
    for gid in generation_ids or []:
        g_clean = (gid or "").strip() if isinstance(gid, str) else ""
        if g_clean and g_clean not in unique_ids:
            unique_ids.append(g_clean)
    if not unique_ids:
        return {}

    try:
        provider = ProviderRegistry.get(provider_name or "openrouter", provider_cfg or {})
    except Exception as exc:
        sys.stderr.write(f"OpenRouter provider lookup failed ({type(exc).__name__})\n")
        return {}

    if not isinstance(provider, OpenRouterProvider):
        return {}

    resolved_key = provider.resolve_api_key(explicit_key=api_key or None)
    if not resolved_key:
        return {}

    async def _query_one(gid: str) -> Tuple[str, Optional[GenerationStats], bool]:
        try:
            stat = await asyncio.to_thread(
                provider._fetch_generation_stats_raw,
                gid,
                resolved_key,
                timeout,
            )
            return gid, stat, False
        except _GenerationNotIndexedError:
            return gid, None, True
        except Exception as exc:
            sys.stderr.write(f"OpenRouter generation query error ({type(exc).__name__})\n")
            return gid, None, False

    first_pass = await asyncio.gather(*(_query_one(gid) for gid in unique_ids))
    records: List[GenerationStats] = []
    retry_ids: List[str] = []
    for gid, stat, needs_retry in first_pass:
        if stat is not None:
            records.append(stat)
        elif needs_retry:
            retry_ids.append(gid)

    if retry_ids and retry_delay_s > 0:
        await asyncio.sleep(retry_delay_s)
        second_pass = await asyncio.gather(*(_query_one(gid) for gid in retry_ids))
        for _gid, stat, _needs_retry in second_pass:
            if stat is not None:
                records.append(stat)

    if not records:
        return {}

    costs = [r.total_cost for r in records if r.total_cost is not None]
    queues = [r.queue_time_ms for r in records if r.queue_time_ms is not None]
    gen_times = [r.generation_time_ms for r in records if r.generation_time_ms is not None]
    sum_cached = sum(r.cached_tokens for r in records)
    sum_cache_write = sum(r.cache_write_tokens for r in records)
    models_used = sorted({r.model for r in records if r.model})

    return {
        "ok": True,
        "records_count": len(records),
        "total_cost_usd": round(sum(costs), 6) if costs else None,
        "queue_time_ms": round(sum(queues), 2) if queues else None,
        "generation_time_ms": round(sum(gen_times), 2) if gen_times else None,
        "cached_tokens": sum_cached,
        "cache_write_tokens": sum_cache_write,
        "models_used": models_used,
    }
