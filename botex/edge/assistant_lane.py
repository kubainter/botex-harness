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
import inspect
import json
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Dict, Mapping, Optional, Sequence

try:
    import httpx
except ImportError:  # pragma: no cover - httpx is a core dependency
    httpx = None  # type: ignore[assignment]

try:
    from botex.providers.analytics import record_voice_span
    from botex.providers.providers import resolve_local_llm_base_url, resolve_local_model_id
    from botex.tools.security import mask_secrets
except (ImportError, ValueError):
    from analytics import record_voice_span
    from providers import resolve_local_llm_base_url, resolve_local_model_id
    from security import mask_secrets

__all__ = [
    "AssistantLaneRouter",
    "HealthProbeCache",
    "LANE_STATE_COOLDOWN",
    "LANE_STATE_READY",
    "LANE_STATE_WARMING",
    "LocalLaneConfig",
    "TIER0_ELIGIBLE_INTENTS",
]

TIER0_ELIGIBLE_INTENTS = frozenset({"CONVERSATION", "STATUS_QUERY", "BACKLOG"})

LANE_STATE_READY = "ready"
LANE_STATE_WARMING = "warming"
LANE_STATE_COOLDOWN = "cooldown"

_MAX_HISTORY_SESSIONS = 16
_MAX_HISTORY_MESSAGES = 12
_MAX_HISTORY_CHARS = 6000
_MAX_CLOUD_HANDOFF_CHARS = 2000
_CLOSING_LOCAL_TURNS_RE = re.compile(r"</\s*recent_local_turns\s*>", re.IGNORECASE)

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

_VALID_BOOL_MAP: Dict[str, bool] = {
    "1": True,
    "true": True,
    "yes": True,
    "on": True,
    "0": False,
    "false": False,
    "no": False,
    "off": False,
}

_KEEP_ALIVE_RE = re.compile(r"^(\d{1,4})([smh])$")
_KEEP_ALIVE_UNIT_MAP: Dict[str, str] = {"s": "s", "m": "m", "h": "h"}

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


def _safe_int(raw: Any, default: int, *, minimum: int = 1, maximum: int = 10) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return val if minimum <= val <= maximum else default


def _safe_bool(raw: Any, default: bool = True) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    return _VALID_BOOL_MAP.get(str(raw).strip().lower(), default)


def _safe_keep_alive(raw: Any, default: str = "10m") -> str:
    text = str(raw or "").strip().lower()
    m = _KEEP_ALIVE_RE.fullmatch(text)
    if not m:
        return default
    unit = _KEEP_ALIVE_UNIT_MAP.get(m.group(2))
    if unit is None:
        return default
    return f"{int(m.group(1))}{unit}"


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
    require_warm: bool = True
    prewarm: bool = True
    warming_probe_ttl_s: float = 5.0
    cooldown_s: float = 60.0
    cooldown_after_failures: int = 2
    prewarm_keep_alive: str = "10m"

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
            require_warm=_safe_bool(src.get("BOTEX_EDGE_LOCAL_LANE_REQUIRE_WARM"), True),
            prewarm=_safe_bool(src.get("BOTEX_EDGE_LOCAL_LANE_PREWARM"), True),
            warming_probe_ttl_s=_safe_float(
                src.get("BOTEX_EDGE_LOCAL_LANE_WARMING_TTL_S"), 5.0, minimum=1.0
            ),
            cooldown_s=_safe_float(src.get("BOTEX_EDGE_LOCAL_LANE_COOLDOWN_S"), 60.0, minimum=5.0),
            cooldown_after_failures=_safe_int(
                src.get("BOTEX_EDGE_LOCAL_LANE_COOLDOWN_AFTER"), 2, minimum=1, maximum=10
            ),
            prewarm_keep_alive=_safe_keep_alive(src.get("BOTEX_EDGE_LOCAL_LANE_KEEP_ALIVE"), "10m"),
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
    """TTL cache for lightweight local LLM endpoint reachability & residency probes."""

    def __init__(
        self,
        *,
        ttl_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        probe_fn: Optional[Callable[[], Any]] = None,
        residency_fn: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._ttl_s = max(1.0, float(ttl_s))
        self._clock = clock
        self._probe_fn = probe_fn
        self._residency_fn = residency_fn
        self._healthy: Optional[bool] = None
        self._checked_at: float = 0.0
        self._model_ids: list[str] = []
        self._warm: Optional[bool] = None
        self._cpu_offload: bool = False
        self._warm_checked_at: float = 0.0
        self._warm_model_id: str = ""
        self._has_warm_cache: bool = False

    @property
    def cached_model_ids(self) -> list[str]:
        return list(self._model_ids)

    def invalidate_residency(self) -> None:
        self._warm = None
        self._cpu_offload = False
        self._warm_checked_at = 0.0
        self._warm_model_id = ""
        self._has_warm_cache = False

    def invalidate(self) -> None:
        self._healthy = None
        self._checked_at = 0.0
        self.invalidate_residency()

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

    def _set_residency_cache(
        self, model_id: str, warm: Optional[bool], cpu_offload: bool
    ) -> tuple[Optional[bool], bool]:
        self._warm = warm
        self._cpu_offload = bool(cpu_offload)
        self._warm_checked_at = self._clock()
        self._warm_model_id = model_id
        self._has_warm_cache = True
        return self._warm, self._cpu_offload

    async def residency(
        self,
        base_url: str,
        provider: str,
        model_id: str,
        *,
        ttl_s: Optional[float] = None,
    ) -> tuple[Optional[bool], bool]:
        """Return ``(warm, cpu_offload)`` for ``model_id``; ``warm=None`` means unknown."""
        effective_ttl = self._ttl_s if ttl_s is None else max(1.0, float(ttl_s))
        now = self._clock()
        if (
            self._has_warm_cache
            and self._warm_model_id == model_id
            and (now - self._warm_checked_at) < effective_ttl
        ):
            return self._warm, self._cpu_offload

        if self._residency_fn is not None:
            try:
                res = self._residency_fn(model_id)
                if asyncio.iscoroutine(res):
                    res = await res
                warm_val, offload_val = res
                warm_norm = None if warm_val is None else bool(warm_val)
                return self._set_residency_cache(model_id, warm_norm, bool(offload_val))
            except Exception:
                return self._set_residency_cache(model_id, None, False)

        if self._probe_fn is not None:
            # Injected probe_fn without residency_fn (test fake): avoid real network calls.
            return self._set_residency_cache(model_id, None, False)

        if httpx is None or not base_url:
            return self._set_residency_cache(model_id, None, False)

        root = base_url.rstrip("/").removesuffix("/v1")
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(1.0, connect=0.5)) as client:
                if provider == "ollama":
                    resp = await client.get(f"{root}/api/ps")
                    if resp.status_code >= 400:
                        return self._set_residency_cache(model_id, None, False)
                    data = resp.json()
                    items = data.get("models") if isinstance(data, dict) else None
                    if not isinstance(items, list):
                        return self._set_residency_cache(model_id, None, False)
                    target = str(model_id or "").strip()
                    target_base = target.removesuffix(":latest")
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        candidates = {
                            str(item.get("name") or "").strip(),
                            str(item.get("model") or "").strip(),
                        }
                        candidates.discard("")
                        matched = any(
                            c == target
                            or c == target_base
                            or c.removesuffix(":latest") == target_base
                            for c in candidates
                        )
                        if matched:
                            size = item.get("size")
                            size_vram = item.get("size_vram")
                            offload = (
                                isinstance(size, int)
                                and not isinstance(size, bool)
                                and isinstance(size_vram, int)
                                and not isinstance(size_vram, bool)
                                and size > 0
                                and size_vram > 0
                                and size_vram < size
                            )
                            return self._set_residency_cache(model_id, True, offload)
                    return self._set_residency_cache(model_id, False, False)

                if provider == "llamacpp":
                    resp = await client.get(f"{root}/health")
                    if resp.status_code == 200:
                        return self._set_residency_cache(model_id, True, False)
                    if resp.status_code == 503:
                        return self._set_residency_cache(model_id, False, False)
                    return self._set_residency_cache(model_id, None, False)
        except Exception:
            return self._set_residency_cache(model_id, None, False)

        return self._set_residency_cache(model_id, None, False)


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
    history: Sequence[Mapping[str, str]] = (),
    first_token_timeout_s: float = 2.5,
    stream_timeout_s: float = 25.0,
) -> AsyncIterator[str]:
    """Stream content deltas from an OpenAI-compatible local ``/v1/chat/completions`` endpoint."""
    if httpx is None:
        raise RuntimeError("httpx_unavailable")
    messages: list[Dict[str, str]] = []
    if system_preamble.strip():
        messages.append({"role": "system", "content": system_preamble.strip()})
    for turn in history:
        role = str(turn.get("role") or "").strip()
        content = str(turn.get("content") or "")
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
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
        clock: Callable[[], float] = time.monotonic,
        prewarm_fn: Optional[Callable[[str, str, str], Any]] = None,
    ) -> None:
        self.config = config or LocalLaneConfig()
        self._clock = clock
        self.probe = probe_cache or HealthProbeCache(ttl_s=self.config.probe_ttl_s, clock=clock)
        self._local_stream_fn = local_stream_fn or _default_local_sse_stream
        self._record_span = span_recorder
        self.mcp_assistant = mcp_assistant
        self._prewarm_fn = prewarm_fn
        self._shadow_tasks: set[asyncio.Task[Any]] = set()
        self._prewarm_tasks: set[asyncio.Task[Any]] = set()
        self._lane_state: str = LANE_STATE_READY
        self._consecutive_local_failures: int = 0
        self._cooldown_until: float = 0.0
        self._prewarm_in_flight: bool = False
        self._session_history: "OrderedDict[str, list[tuple[str, str, str]]]" = OrderedDict()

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

    def _in_cooldown(self) -> bool:
        if self._lane_state != LANE_STATE_COOLDOWN:
            return False
        if self._clock() < self._cooldown_until:
            return True
        self._lane_state = LANE_STATE_READY
        self._consecutive_local_failures = 0
        self._cooldown_until = 0.0
        return False

    def _enter_warming(self) -> None:
        self._lane_state = LANE_STATE_WARMING

    def _mark_ready(self) -> None:
        self._lane_state = LANE_STATE_READY
        self._consecutive_local_failures = 0
        self._cooldown_until = 0.0

    def _record_local_failure(self) -> None:
        self._consecutive_local_failures += 1
        if self._consecutive_local_failures >= self.config.cooldown_after_failures:
            self._lane_state = LANE_STATE_COOLDOWN
            self._cooldown_until = self._clock() + self.config.cooldown_s

    def lane_state(self) -> Dict[str, Any]:
        """Return numeric/enum lane readiness snapshot for diagnostics or future UI."""
        self._in_cooldown()
        remaining = (
            max(0.0, self._cooldown_until - self._clock())
            if self._lane_state == LANE_STATE_COOLDOWN
            else 0.0
        )
        return {
            "state": self._lane_state,
            "cooldown_remaining_s": round(remaining, 3),
            "prewarm_in_flight": bool(self._prewarm_in_flight),
        }

    def _session_key(self, session_id: str) -> str:
        cleaned = str(session_id or "").strip()
        return cleaned if cleaned else "_default"

    def _get_session_history(self, session_id: str) -> list[Dict[str, str]]:
        key = self._session_key(session_id)
        ring = self._session_history.get(key)
        if not ring:
            return []
        self._session_history.move_to_end(key)
        return [{"role": role, "content": content} for role, content, _tier in ring]

    def _append_session_turn(
        self, session_id: str, user_text: str, assistant_reply: str, tier: str
    ) -> None:
        u_clean = mask_secrets(str(user_text or "").strip())
        a_clean = mask_secrets(str(assistant_reply or "").strip())
        if not u_clean and not a_clean:
            return
        key = self._session_key(session_id)
        ring = self._session_history.get(key)
        if ring is None:
            ring = []
            self._session_history[key] = ring
        if u_clean:
            ring.append(("user", u_clean, tier))
        if a_clean:
            ring.append(("assistant", a_clean, tier))
        total_chars = sum(len(c) for _r, c, _t in ring)
        while len(ring) > _MAX_HISTORY_MESSAGES or (
            len(ring) > 2 and total_chars > _MAX_HISTORY_CHARS
        ):
            removed = ring.pop(0)
            total_chars -= len(removed[1])
        self._session_history.move_to_end(key)
        while len(self._session_history) > _MAX_HISTORY_SESSIONS:
            self._session_history.popitem(last=False)

    def _build_cloud_local_turns_summary(self, session_id: str) -> str:
        key = self._session_key(session_id)
        ring = self._session_history.get(key)
        if not ring:
            return ""
        local_lines: list[str] = []
        for role, content, tier in ring:
            if tier != "local":
                continue
            prefix = "U" if role == "user" else "A"
            local_lines.append(f"{prefix}: {content}")
        if not local_lines:
            return ""
        body = mask_secrets("\n".join(local_lines))
        body = _CLOSING_LOCAL_TURNS_RE.sub("[/recent_local_turns]", body)
        body = body[-_MAX_CLOUD_HANDOFF_CHARS:].strip()
        if not body:
            return ""
        return f"<recent_local_turns>\n{body}\n</recent_local_turns>"

    def _call_local_stream(
        self,
        base_url: str,
        model_id: str,
        text: str,
        *,
        system_preamble: str,
        history: Sequence[Mapping[str, str]],
    ) -> AsyncIterator[str]:
        kwargs: Dict[str, Any] = {
            "system_preamble": system_preamble,
            "first_token_timeout_s": self.config.first_token_timeout_s,
            "stream_timeout_s": self.config.stream_timeout_s,
        }
        try:
            sig = inspect.signature(self._local_stream_fn)
            params = sig.parameters
            accepts_history = "history" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            if accepts_history:
                kwargs["history"] = history
        except (TypeError, ValueError):
            pass
        return self._local_stream_fn(base_url, model_id, text, **kwargs)

    async def _prewarm(self, base_url: str, model_id: str) -> None:
        if self.config.provider != "ollama":
            return
        if self._prewarm_fn is not None:
            res = self._prewarm_fn(base_url, model_id, self.config.prewarm_keep_alive)
            if asyncio.iscoroutine(res):
                await res
            return
        if httpx is None or not base_url or not model_id:
            return
        root = base_url.rstrip("/").removesuffix("/v1")
        payload = {"model": model_id, "keep_alive": self.config.prewarm_keep_alive}
        async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=2.0)) as client:
            await client.post(f"{root}/api/generate", json=payload)

    def _spawn_prewarm(self, base_url: str, model_id: str) -> None:
        if self.config.provider != "ollama" or self._prewarm_in_flight:
            return
        self._prewarm_in_flight = True

        async def _run_prewarm() -> None:
            try:
                await self._prewarm(base_url, model_id)
            except Exception:
                pass
            finally:
                self._prewarm_in_flight = False
                self.probe.invalidate_residency()

        try:
            task = asyncio.get_running_loop().create_task(_run_prewarm())
        except RuntimeError:
            self._prewarm_in_flight = False
            return
        self._prewarm_tasks.add(task)
        task.add_done_callback(self._prewarm_tasks.discard)

    def _spawn_shadow_probe(
        self,
        text: str,
        intent_kind: str,
        *,
        system_preamble: str = "",
        turn_id: str = "",
        history: Sequence[Mapping[str, str]] = (),
    ) -> None:
        async def _run_shadow() -> None:
            t0 = time.monotonic()
            ttfb_ms: Optional[float] = None
            ok = False
            model_id = self._effective_model()
            shadow_escalated = ""
            cpu_offload: Optional[bool] = None
            try:
                base_url = self.config.resolved_base_url()
                if self._in_cooldown():
                    shadow_escalated = "local_cooldown"
                    return
                if not await self.probe.is_healthy(base_url, self.config.provider):
                    return
                model_id = self._effective_model()
                res_ttl = (
                    self.config.warming_probe_ttl_s
                    if self._lane_state == LANE_STATE_WARMING
                    else None
                )
                warm, offload_flag = await self.probe.residency(
                    base_url, self.config.provider, model_id, ttl_s=res_ttl
                )
                cpu_offload = offload_flag if warm is True else None
                if self.config.require_warm and warm is False:
                    self._enter_warming()
                    shadow_escalated = "model_cold"
                    if self.config.prewarm:
                        self._spawn_prewarm(base_url, model_id)
                    return
                if self._lane_state == LANE_STATE_WARMING:
                    self._lane_state = LANE_STATE_READY
                async for piece in self._call_local_stream(
                    base_url,
                    model_id,
                    text,
                    system_preamble=system_preamble,
                    history=history,
                ):
                    if piece:
                        ttfb_ms = (time.monotonic() - t0) * 1000.0
                        ok = True
                        break
            except Exception:
                self.probe.invalidate()
                self._record_local_failure()
                ok = False
            finally:
                try:
                    self._record_span(
                        intent_kind=intent_kind,
                        tier="cloud",
                        local_model=model_id,
                        shadow_local_ttfb_ms=ttfb_ms,
                        shadow_local_ok=ok,
                        escalated_reason=shadow_escalated,
                        local_cpu_offload=cpu_offload,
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
        from botex.edge.voice_context import build_lane_preamble, normalize_egress_policy

        t0 = time.monotonic()
        intent_kind = str(req.get("intent_kind") or "CONVERSATION").strip().upper()
        text = str(req.get("text") or "").strip()
        turn_id = str(req.get("turn_id") or "")
        session_id = str(req.get("session_id") or "")
        mode = _VALID_LANE_MODES_MAP.get(self.config.mode, "off")
        eligible, ineligible_reason = self._is_eligible(req)
        history = self._get_session_history(session_id)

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
            if self._in_cooldown():
                escalated_reason = "local_cooldown"
            elif not await self.probe.is_healthy(base_url, self.config.provider):
                escalated_reason = "probe_unhealthy"
            else:
                model_id = self._effective_model()
                res_ttl = (
                    self.config.warming_probe_ttl_s
                    if self._lane_state == LANE_STATE_WARMING
                    else None
                )
                warm, offload_flag = await self.probe.residency(
                    base_url, self.config.provider, model_id, ttl_s=res_ttl
                )
                reported_offload: Optional[bool] = offload_flag if warm is True else None
                if self.config.require_warm and warm is False:
                    self._enter_warming()
                    escalated_reason = "model_cold"
                    if self.config.prewarm:
                        self._spawn_prewarm(base_url, model_id)
                else:
                    if self._lane_state == LANE_STATE_WARMING:
                        self._lane_state = LANE_STATE_READY
                    chunks: list[str] = []
                    emitted_any = False
                    ttfb_ms: Optional[float] = None
                    try:
                        gen = self._call_local_stream(
                            base_url,
                            model_id,
                            text,
                            system_preamble=local_preamble,
                            history=history,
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
                        if not emitted_any or not reply.strip():
                            self.probe.invalidate()
                            self._record_local_failure()
                            escalated_reason = "local_empty_reply"
                        else:
                            self._mark_ready()
                            self._append_session_turn(session_id, text, reply, "local")
                            self._record_span(
                                intent_kind=intent_kind,
                                tier="local",
                                local_model=model_id,
                                ttfb_ms=ttfb_ms,
                                local_cpu_offload=reported_offload,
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
                                local_cpu_offload=reported_offload,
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
                        self._record_local_failure()
                        escalated_reason = "pre_delta_timeout"
                    except Exception:
                        self.probe.invalidate()
                        if emitted_any:
                            self._record_span(
                                intent_kind=intent_kind,
                                tier="local",
                                local_model=model_id,
                                ttfb_ms=ttfb_ms,
                                local_cpu_offload=reported_offload,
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
                        self._record_local_failure()
                        escalated_reason = "pre_delta_error"
        elif mode == "shadow" and eligible:
            escalated_reason = ""
            self._spawn_shadow_probe(
                text,
                intent_kind,
                system_preamble=local_preamble,
                turn_id=turn_id,
                history=history,
            )
        else:
            escalated_reason = ineligible_reason if not eligible else ""

        if normalize_egress_policy(egress_policy) == "cloud_allowed":
            local_summary = self._build_cloud_local_turns_summary(session_id)
            if local_summary:
                req["_cloud_preamble"] = (
                    f"{req['_cloud_preamble']}\n\n{local_summary}".strip()
                    if req["_cloud_preamble"]
                    else local_summary
                )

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
        cloud_chunks: list[str] = []
        async for ev in cloud_stream_fn():
            kind = ev.get("event")
            data = dict(ev.get("data") or {})
            if kind == "delta" and data.get("delta"):
                if cloud_ttfb_ms is None:
                    cloud_ttfb_ms = (time.monotonic() - t0) * 1000.0
                cloud_chunks.append(str(data["delta"]))
            if kind == "done":
                cloud_reply = str(data.get("reply") or "".join(cloud_chunks))
                if cloud_reply and data.get("ok", True):
                    self._append_session_turn(session_id, text, cloud_reply, "cloud")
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
