# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Edge-side Local Tier-0 assistant lane router & SSE streamer (Plan 126).

Design invariants:
- Static intent eligibility allowlist (no circular pre-inference LLM router).
- Pre-first-delta-only failover: if local Tier-0 fails or times out *before*
  emitting any token delta, invalidate the probe cache and fall back to Cloud.
  Once >= 1 delta has been emitted, NEVER fall back mid-stream (prevents
  duplicated or interleaved tokens).
- Privacy-safe telemetry: emits numeric/enum spans only via
  ``record_voice_span`` — never persists raw transcripts or model replies.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Dict, Optional

try:
    import httpx
except ImportError:  # pragma: no cover - httpx is a core dependency
    httpx = None  # type: ignore[assignment]

try:
    from botex.providers.analytics import record_voice_span
    from botex.providers.providers import resolve_local_llm_base_url, resolve_local_model_id
except (ImportError, ValueError):
    from analytics import record_voice_span
    from providers import resolve_local_llm_base_url, resolve_local_model_id

__all__ = [
    "AssistantLaneRouter",
    "HealthProbeCache",
    "LocalLaneConfig",
    "TIER0_ELIGIBLE_INTENTS",
]

TIER0_ELIGIBLE_INTENTS = frozenset({"CONVERSATION", "STATUS_QUERY", "BACKLOG"})

_VALID_LANE_MODES_MAP: Dict[str, str] = {
    "off": "off",
    "shadow": "shadow",
    "active": "active",
}

_VALID_LOCAL_PROVIDERS_MAP: Dict[str, str] = {
    "ollama": "ollama",
    "llamacpp": "llamacpp",
    "llama.cpp": "llamacpp",
}

_DEFAULT_BASE_URLS: Dict[str, str] = {
    "ollama": "http://127.0.0.1:11434/v1",
    "llamacpp": "http://127.0.0.1:8080/v1",
}


def _safe_float(raw: Any, default: float, *, minimum: float = 0.1) -> float:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val if val >= minimum else default


@dataclass(frozen=True)
class LocalLaneConfig:
    """Configuration for the Edge-local Tier-0 assistant inference lane."""

    mode: str = "off"
    provider: str = "ollama"
    model: str = ""
    base_url: str = ""
    first_token_timeout_s: float = 2.5
    stream_timeout_s: float = 25.0
    probe_ttl_s: float = 30.0

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> "LocalLaneConfig":
        src = env if env is not None else os.environ
        raw_mode = str(src.get("BOTEX_EDGE_LOCAL_LANE_MODE") or "off").strip().lower()
        mode = _VALID_LANE_MODES_MAP.get(raw_mode, "off")
        raw_prov = str(src.get("BOTEX_EDGE_LOCAL_LANE_PROVIDER") or "ollama").strip().lower()
        provider = _VALID_LOCAL_PROVIDERS_MAP.get(raw_prov, "ollama")
        model = str(src.get("BOTEX_EDGE_LOCAL_LANE_MODEL") or "").strip()
        base_url = str(src.get("BOTEX_EDGE_LOCAL_LANE_BASE_URL") or "").strip().rstrip("/")
        return cls(
            mode=mode,
            provider=provider,
            model=model,
            base_url=base_url,
            first_token_timeout_s=_safe_float(
                src.get("BOTEX_EDGE_LOCAL_LANE_TTFB_S"), 2.5, minimum=0.1
            ),
            stream_timeout_s=_safe_float(
                src.get("BOTEX_EDGE_LOCAL_LANE_TIMEOUT_S"), 25.0, minimum=0.5
            ),
            probe_ttl_s=_safe_float(
                src.get("BOTEX_EDGE_LOCAL_LANE_PROBE_TTL_S"), 30.0, minimum=1.0
            ),
        )

    def resolved_base_url(self) -> str:
        if self.base_url:
            return self.base_url.rstrip("/")
        default_url = _DEFAULT_BASE_URLS.get(self.provider, _DEFAULT_BASE_URLS["ollama"])
        try:
            cfg = resolve_local_llm_base_url(self.provider, {"base_url": default_url})
            url = str(cfg.get("base_url") or default_url).rstrip("/")
        except Exception:
            url = default_url
        return url


class HealthProbeCache:
    """TTL cache for lightweight local LLM endpoint reachability probes."""

    def __init__(
        self,
        *,
        ttl_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        probe_fn: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._ttl_s = max(1.0, float(ttl_s))
        self._clock = clock
        self._probe_fn = probe_fn
        self._healthy: Optional[bool] = None
        self._checked_at: float = 0.0
        self._model_ids: list[str] = []

    @property
    def cached_model_ids(self) -> list[str]:
        return list(self._model_ids)

    def invalidate(self) -> None:
        self._healthy = None
        self._checked_at = 0.0

    def set_state(self, healthy: bool, model_ids: Optional[list[str]] = None) -> None:
        self._healthy = bool(healthy)
        self._checked_at = self._clock()
        if model_ids is not None:
            self._model_ids = [str(m) for m in model_ids if isinstance(m, str) and m.strip()]

    async def is_healthy(self, base_url: str, provider: str = "ollama") -> bool:
        now = self._clock()
        if self._healthy is not None and (now - self._checked_at) < self._ttl_s:
            return self._healthy
        if self._probe_fn is not None:
            try:
                res = self._probe_fn()
                if asyncio.iscoroutine(res):
                    res = await res
                ok = bool(res)
                self.set_state(ok)
                return ok
            except Exception:
                self.set_state(False)
                return False

        if httpx is None or not base_url:
            self.set_state(False)
            return False

        probe_url = f"{base_url.rstrip('/')}/models"
        model_ids: list[str] = []
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(2.0, connect=1.0)) as client:
                resp = await client.get(probe_url)
                if resp.status_code < 400:
                    data = resp.json()
                    if isinstance(data, dict):
                        items = data.get("data") or data.get("models") or []
                        for item in items:
                            if isinstance(item, dict):
                                mid = item.get("id") or item.get("name")
                                if isinstance(mid, str) and mid.strip():
                                    model_ids.append(mid.strip())
                    self.set_state(True, model_ids=model_ids)
                    return True
                if provider == "ollama":
                    root = base_url.rstrip("/").removesuffix("/v1")
                    tresp = await client.get(f"{root}/api/tags")
                    if tresp.status_code < 400:
                        tdata = tresp.json()
                        for item in (tdata.get("models") or []) if isinstance(tdata, dict) else []:
                            if isinstance(item, dict) and isinstance(item.get("name"), str):
                                model_ids.append(item["name"].strip())
                        self.set_state(True, model_ids=model_ids)
                        return True
        except Exception:
            pass
        self.set_state(False)
        return False


def _extract_sse_delta(data_str: str) -> str:
    """Extract content delta text from one OpenAI-compatible SSE JSON payload."""
    try:
        obj = json.loads(data_str)
    except (TypeError, ValueError):
        return ""
    if not isinstance(obj, dict):
        return ""
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    delta = first.get("delta")
    if isinstance(delta, dict):
        content = delta.get("content")
        if isinstance(content, str):
            return content
    msg = first.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("content"), str):
        return msg["content"]
    return ""


async def _default_local_sse_stream(
    base_url: str,
    model: str,
    text: str,
    *,
    system_preamble: str = "",
    first_token_timeout_s: float = 2.5,
    stream_timeout_s: float = 25.0,
) -> AsyncIterator[str]:
    """Stream content deltas from an OpenAI-compatible local ``/v1/chat/completions`` endpoint."""
    if httpx is None:
        raise RuntimeError("httpx_unavailable")
    messages: list[Dict[str, str]] = []
    if system_preamble.strip():
        messages.append({"role": "system", "content": system_preamble.strip()})
    messages.append({"role": "user", "content": text})

    url = f"{base_url.rstrip('/')}/chat/completions"
    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": True,
    }
    timeout = httpx.Timeout(stream_timeout_s, connect=min(2.0, first_token_timeout_s))
    emitted_any = False
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", url, json=payload) as resp:
            if resp.status_code >= 400:
                raise RuntimeError(f"local_http_{resp.status_code}")
            line_iter = resp.aiter_lines().__aiter__()
            while True:
                wait_s = first_token_timeout_s if not emitted_any else stream_timeout_s
                try:
                    raw_line = await asyncio.wait_for(line_iter.__anext__(), timeout=wait_s)
                except StopAsyncIteration:
                    break
                line = raw_line.strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                piece = _extract_sse_delta(data_str)
                if piece:
                    emitted_any = True
                    yield piece


LocalStreamFn = Callable[..., AsyncIterator[str]]
CloudStreamFn = Callable[[], AsyncIterator[Dict[str, Any]]]


class AssistantLaneRouter:
    """Routes eligible voice assistant turns between local Tier-0 and BoteX Cloud."""

    def __init__(
        self,
        config: Optional[LocalLaneConfig] = None,
        *,
        probe_cache: Optional[HealthProbeCache] = None,
        local_stream_fn: Optional[LocalStreamFn] = None,
        span_recorder: Callable[..., Dict[str, Any]] = record_voice_span,
        mcp_assistant: Any = None,
    ) -> None:
        self.config = config or LocalLaneConfig()
        self.probe = probe_cache or HealthProbeCache(ttl_s=self.config.probe_ttl_s)
        self._local_stream_fn = local_stream_fn or _default_local_sse_stream
        self._record_span = span_recorder
        self.mcp_assistant = mcp_assistant
        self._shadow_tasks: set[asyncio.Task[Any]] = set()

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> "AssistantLaneRouter":
        return cls(LocalLaneConfig.from_env(env))

    def _effective_model(self) -> str:
        requested = self.config.model
        if self.probe.cached_model_ids:
            try:
                return resolve_local_model_id(requested, self.probe.cached_model_ids)
            except Exception:
                return requested
        return requested

    def _is_eligible(self, req: Dict[str, Any]) -> tuple[bool, str]:
        text = str(req.get("text") or "").strip()
        if text.lower().startswith("cloud:"):
            return False, "explicit_cloud"
        intent = str(req.get("intent_kind") or "CONVERSATION").strip().upper()
        if intent not in TIER0_ELIGIBLE_INTENTS:
            return False, "ineligible"
        return True, ""

    def _spawn_shadow_probe(
        self,
        text: str,
        intent_kind: str,
        *,
        system_preamble: str = "",
        turn_id: str = "",
    ) -> None:
        async def _run_shadow() -> None:
            t0 = time.monotonic()
            ttfb_ms: Optional[float] = None
            ok = False
            model_id = self._effective_model()
            try:
                base_url = self.config.resolved_base_url()
                if not await self.probe.is_healthy(base_url, self.config.provider):
                    return
                model_id = self._effective_model()
                async for piece in self._local_stream_fn(
                    base_url,
                    model_id,
                    text,
                    system_preamble=system_preamble,
                    first_token_timeout_s=self.config.first_token_timeout_s,
                    stream_timeout_s=self.config.stream_timeout_s,
                ):
                    if piece:
                        ttfb_ms = (time.monotonic() - t0) * 1000.0
                        ok = True
                        break
            except Exception:
                self.probe.invalidate()
                ok = False
            finally:
                try:
                    self._record_span(
                        intent_kind=intent_kind,
                        tier="cloud",
                        local_model=model_id,
                        shadow_local_ttfb_ms=ttfb_ms,
                        shadow_local_ok=ok,
                        turn_id=turn_id,
                    )
                except Exception:
                    pass

        try:
            task = asyncio.get_running_loop().create_task(_run_shadow())
        except RuntimeError:
            return
        self._shadow_tasks.add(task)
        task.add_done_callback(self._shadow_tasks.discard)

    async def stream_turn(
        self,
        req: Dict[str, Any],
        *,
        cloud_stream_fn: Optional[CloudStreamFn] = None,
        system_preamble: str = "",
        briefing: str = "",
        egress_policy: str = "local_only",
    ) -> AsyncIterator[Dict[str, Any]]:
        """Yield normalized ``{"event": "delta"|"done"|"error", "data": {...}}`` events."""
        from botex.edge.voice_context import build_lane_preamble

        t0 = time.monotonic()
        intent_kind = str(req.get("intent_kind") or "CONVERSATION").strip().upper()
        text = str(req.get("text") or "").strip()
        turn_id = str(req.get("turn_id") or "")
        mode = _VALID_LANE_MODES_MAP.get(self.config.mode, "off")
        eligible, ineligible_reason = self._is_eligible(req)

        local_preamble = system_preamble or build_lane_preamble(
            briefing, target_tier="local", egress_policy=egress_policy
        )
        # Never leak local-only briefing text if a turn escalates to Cloud.
        cloud_preamble = build_lane_preamble(
            briefing, target_tier="cloud", egress_policy=egress_policy
        )
        req["_cloud_preamble"] = cloud_preamble

        if mode == "active" and eligible:
            base_url = self.config.resolved_base_url()
            healthy = await self.probe.is_healthy(base_url, self.config.provider)
            if not healthy:
                escalated_reason = "probe_unhealthy"
            else:
                model_id = self._effective_model()
                chunks: list[str] = []
                emitted_any = False
                ttfb_ms: Optional[float] = None
                try:
                    gen = self._local_stream_fn(
                        base_url,
                        model_id,
                        text,
                        system_preamble=local_preamble,
                        first_token_timeout_s=self.config.first_token_timeout_s,
                        stream_timeout_s=self.config.stream_timeout_s,
                    ).__aiter__()
                    while True:
                        wait_s = (
                            self.config.first_token_timeout_s
                            if not emitted_any
                            else self.config.stream_timeout_s
                        )
                        try:
                            piece = await asyncio.wait_for(gen.__anext__(), timeout=wait_s)
                        except StopAsyncIteration:
                            break
                        if not piece:
                            continue
                        if not emitted_any:
                            emitted_any = True
                            ttfb_ms = (time.monotonic() - t0) * 1000.0
                        chunks.append(piece)
                        yield {"event": "delta", "data": {"delta": piece}}
                    reply = "".join(chunks)
                    self._record_span(
                        intent_kind=intent_kind,
                        tier="local",
                        local_model=model_id,
                        ttfb_ms=ttfb_ms,
                        turn_id=turn_id,
                    )
                    yield {
                        "event": "done",
                        "data": {
                            "ok": True,
                            "reply": reply,
                            "model": model_id,
                            "tier": "local",
                            "local_model": model_id,
                            "ttfb_ms": int(round(ttfb_ms)) if ttfb_ms is not None else None,
                            "escalated_reason": "",
                            "turn_id": turn_id,
                            "cost_usd": 0.0,
                            "latency_ms": int((time.monotonic() - t0) * 1000),
                        },
                    }
                    return
                except asyncio.TimeoutError:
                    self.probe.invalidate()
                    if emitted_any:
                        # Mid-stream failure: never fall back to Cloud (avoids duplicated tokens).
                        self._record_span(
                            intent_kind=intent_kind,
                            tier="local",
                            local_model=model_id,
                            ttfb_ms=ttfb_ms,
                            escalated_reason="pre_delta_timeout" if not emitted_any else "",
                            turn_id=turn_id,
                        )
                        yield {
                            "event": "error",
                            "data": {
                                "ok": False,
                                "error": "local_stream_timeout",
                                "tier": "local",
                                "local_model": model_id,
                            },
                        }
                        return
                    escalated_reason = "pre_delta_timeout"
                except Exception:
                    self.probe.invalidate()
                    if emitted_any:
                        self._record_span(
                            intent_kind=intent_kind,
                            tier="local",
                            local_model=model_id,
                            ttfb_ms=ttfb_ms,
                            turn_id=turn_id,
                        )
                        yield {
                            "event": "error",
                            "data": {
                                "ok": False,
                                "error": "local_stream_error",
                                "tier": "local",
                                "local_model": model_id,
                            },
                        }
                        return
                    escalated_reason = "pre_delta_error"
        elif mode == "shadow" and eligible:
            escalated_reason = ""
            self._spawn_shadow_probe(
                text,
                intent_kind,
                system_preamble=local_preamble,
                turn_id=turn_id,
            )
        else:
            escalated_reason = ineligible_reason if not eligible else ""

        if cloud_stream_fn is None:
            self._record_span(
                intent_kind=intent_kind,
                tier="offline",
                escalated_reason=escalated_reason,
                turn_id=turn_id,
            )
            yield {
                "event": "error",
                "data": {
                    "ok": False,
                    "offline": True,
                    "error": "offline",
                    "tier": "offline",
                    "escalated_reason": escalated_reason,
                },
            }
            return

        cloud_ttfb_ms: Optional[float] = None
        async for ev in cloud_stream_fn():
            kind = ev.get("event")
            data = dict(ev.get("data") or {})
            if kind == "delta" and cloud_ttfb_ms is None and data.get("delta"):
                cloud_ttfb_ms = (time.monotonic() - t0) * 1000.0
            if kind == "done":
                data.setdefault("tier", "cloud")
                data.setdefault("local_model", "")
                data.setdefault(
                    "ttfb_ms",
                    int(round(cloud_ttfb_ms)) if cloud_ttfb_ms is not None else None,
                )
                data.setdefault("escalated_reason", escalated_reason)
                data.setdefault("turn_id", turn_id)
                try:
                    self._record_span(
                        intent_kind=intent_kind,
                        tier="cloud",
                        ttfb_ms=cloud_ttfb_ms,
                        escalated_reason=escalated_reason,
                        turn_id=turn_id,
                    )
                except Exception:
                    pass
            yield {"event": kind, "data": data}
