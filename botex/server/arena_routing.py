# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Arena Routed-Preflight: canonical routing shape, resolution, fail-closed validation.

Design consensus (arena `arena-runner-provider-fix-20261228`, devin+antigravity):

- ONE canonical routing payload per arena session (schema v13 ``routing_json``):
  ``{"default": {"provider", "model"}, "participants": {"<slug>": {...}},
  "allow_non_zdr": bool}``. Scalar per-session columns were rejected — they bake
  single-provider arenas into the schema and orphan ``allow_non_zdr``.
- Resolution per speaker: ``participants[slug]`` > ``routing.default`` >
  ``arena_cfg.provider`` > FAIL. ``BOTEX_PROVIDER`` env is deliberately NOT
  consulted — a global mutable input would defeat per-arena auditability.
- Validation is fail-closed at create time (all participants) and re-evaluated
  at every dispatch (speaker only, in-memory) so a model yanked from a free
  tier mid-arena halts the arena instead of silently billing the operator.
- ``budget_usd == 0.0`` means free-only: every resolved route must verify as
  catalog-free; unknown cost class fails closed (never optimistic).
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Tuple

from botex.core.swarm_store import sanitize_identifier
from botex.tools.security import check_model_zdr

# Belt-and-braces per-turn cap for verified-free arenas: a positive cap is
# MANDATORY because ``budget_limit_usd <= 0.0`` means UNLIMITED downstream
# (providers/analytics.py check_budget_limit). The value only guards against
# mislabeled free metadata; verified-free turns cost $0 regardless.
ARENA_FREE_TURN_CAP_USD = 0.01

# Error classes (consensus taxonomy):
#   config   — broken wiring; 1-strike abort, stop_reason=misconfigured
#   policy   — valid target blocked by spend/ZDR guardrail; 1-strike, policy_blocked
#   transient — flaky provider/IO; only these count toward consecutive_failures
ERROR_CLASS_CONFIG = "config"
ERROR_CLASS_POLICY = "policy"
ERROR_CLASS_TRANSIENT = "transient"

_MAX_ROUTING_SLUGS = 64
_MAX_NAME_CHARS = 128

# Operator-facing reason phrases per validation error code — static literals
# (never formatted from untrusted input) so a dead arena is diagnosable from
# the status API alone. Composed into ``detail`` by ``_validation_detail``.
_VALIDATION_REASONS = {
    "ARENA_NO_PROVIDER": "no provider resolved for this speaker",
    "ARENA_PROVIDER_UNCONFIGURED": "provider is not configured on this server",
    "ARENA_ZDR_BLOCKED": "model is not zero-data-retention and arena forbids non-ZDR",
    "ARENA_PAID_PROVIDER_DISALLOWED": "model is not verified catalog-free and arena budget is free-only",
    "ARENA_UNKNOWN_PARTICIPANT_ROUTE": "routing entries reference non-participant slugs",
    "ARENA_VALIDATION_UNAVAILABLE": "validation subsystem unavailable",
}


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _validation_detail(
    error: str, *, speaker: str = "", provider: str = "", model: str = ""
) -> str:
    """Compose a bounded operator-facing failure detail from static phrases.

    Control characters are stripped from every interpolated component — the
    detail is persisted and rendered operator-facing, so a crafted provider
    or model name must not smuggle ANSI sequences or newline log-forgery.
    """
    reason = _VALIDATION_REASONS.get(error, "routing validation failed")
    clean_parts = [_CONTROL_CHARS.sub("", p) for p in (speaker, provider, model)]
    speaker, provider, model = clean_parts
    route = "/".join(part for part in (provider, model or "(provider default)") if part)
    who = f"speaker '{speaker}'" if speaker else "arena route"
    return f"{who} {route}: {reason} ({error})"[:500]


# Conservative config-failure markers scanned in execution results — an
# invalid key or a mistyped model on a validated route only surfaces at
# runtime, and both are config faults (operator wiring), not provider
# flakiness. Numeric status codes match on word boundaries so a stray
# "401" inside an unrelated number ("1401", line refs, token counts) does
# not kill the arena on a false positive.
_AUTH_MARKERS = (
    "unauthorized",
    "forbidden",
    "invalid api key",
    "invalid_api_key",
    "authentication",
    "auth_error",
    "bad credentials",
)
_NUMERIC_AUTH_RE = re.compile(r"\b(401|403)\b")
_MODEL_NOT_FOUND_MARKERS = (
    "model not found",
    "no such model",
    "model_not_found",
    "unknown model",
    "is not found",
    "no endpoints found",
)

# Policy-block markers: the target is valid but a spend/ZDR guardrail refused
# it. One strike, stop_reason=policy_blocked — never counted as provider
# flakiness (transient) nor as operator wiring (config).
_POLICY_MARKERS = (
    "price_exceeded",
    "budget_or_price_block",
    "paid_consent_required",
    "zdr_blocked",
    "provider_policy_denied",
)


def _clean_name(raw: Any) -> str:
    return str(raw or "").strip()[:_MAX_NAME_CHARS]


def normalize_route_entry(raw: Any) -> Dict[str, str]:
    """Normalize one ``{"provider", "model"}`` entry; empty when unusable."""
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, str] = {}
    provider = _clean_name(raw.get("provider"))
    model = _clean_name(raw.get("model"))
    if provider:
        out["provider"] = provider
    if model:
        out["model"] = model
    return out


def normalize_routing(raw: Any) -> Dict[str, Any]:
    """Canonicalize an untrusted routing payload into the v13 shape.

    Unknown keys are dropped, participant slugs are sanitize-normalized,
    ``allow_non_zdr`` is strict-bool (anything truthy-but-not-bool -> False,
    fail closed on the ZDR side).
    """
    if not isinstance(raw, dict):
        return {"allow_non_zdr": False}
    out: Dict[str, Any] = {"allow_non_zdr": raw.get("allow_non_zdr") is True}
    default = normalize_route_entry(raw.get("default"))
    if default:
        out["default"] = default
    participants_raw = raw.get("participants")
    if isinstance(participants_raw, dict):
        participants: Dict[str, Any] = {}
        for slug, entry in participants_raw.items():
            clean_slug = sanitize_identifier(str(slug or ""))
            if not clean_slug or len(participants) >= _MAX_ROUTING_SLUGS:
                continue
            normalized = normalize_route_entry(entry)
            if normalized:
                participants[clean_slug] = normalized
        if participants:
            out["participants"] = participants
    return out


def build_routing_input(
    *,
    routing: Any = None,
    provider: str = "",
    model: str = "",
    allow_non_zdr: bool = False,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Merge top-level provider/model params with a ``routing`` payload.

    Top-level params map into ``routing.default``; specifying BOTH a top-level
    provider/model AND ``routing.default`` is a hard conflict (parallel paths
    would diverge). Returns ``(routing_dict, error_code)``.
    """
    base = normalize_routing(routing)
    top_provider = _clean_name(provider)
    top_model = _clean_name(model)
    if (top_provider or top_model) and base.get("default"):
        return None, "ARENA_ROUTING_CONFLICT"
    if top_provider or top_model:
        default: Dict[str, str] = {}
        if top_provider:
            default["provider"] = top_provider
        if top_model:
            default["model"] = top_model
        base["default"] = default
    if allow_non_zdr is True:
        base["allow_non_zdr"] = True
    return base, None


def resolve_speaker_route(
    routing: Dict[str, Any],
    speaker_slug: str,
    arena_cfg: Dict[str, Any],
) -> Tuple[str, str]:
    """Resolve ``(provider, model)`` for one speaker.

    Provider chain: participant override > routing default > server arena
    config > "" (caller treats empty as NO_PROVIDER). Model chain: participant
    model > default model ONLY when the resolved provider is the default's own
    provider (model names are meaningless across providers) > "" (= engine
    provider default).
    """
    clean_speaker = sanitize_identifier(str(speaker_slug or ""))
    participants = routing.get("participants") if isinstance(routing, dict) else None
    override = (
        normalize_route_entry(participants.get(clean_speaker))
        if isinstance(participants, dict)
        else {}
    )
    default = normalize_route_entry(routing.get("default") if isinstance(routing, dict) else None)
    cfg_provider = _clean_name((arena_cfg or {}).get("provider"))
    provider = override.get("provider") or default.get("provider") or cfg_provider
    model = override.get("model") or ""
    if not model and default.get("model") and provider and provider == default.get("provider"):
        model = default["model"]
    return provider, model


def _validate_one_route(
    *,
    provider: str,
    model: str,
    budget_usd: float,
    allow_non_zdr: bool,
    resolve_provider_fn: Any,
    cost_class_fn: Any,
) -> Tuple[Optional[str], Optional[str]]:
    """Validate one resolved route. Returns ``(error_code, error_class)``."""
    if not provider:
        return "ARENA_NO_PROVIDER", ERROR_CLASS_CONFIG
    _resolved, prov_cfg = resolve_provider_fn(provider)
    if not prov_cfg:
        return "ARENA_PROVIDER_UNCONFIGURED", ERROR_CLASS_CONFIG
    zdr_ok, _reason = check_model_zdr(model, prov_cfg, allow_non_zdr)
    if not zdr_ok:
        return "ARENA_ZDR_BLOCKED", ERROR_CLASS_POLICY
    if budget_usd == 0.0:
        # Free-only arenas: the resolved model must verify as catalog-free.
        # An empty model (engine picks provider default) is UNVERIFIABLE and
        # fails closed — state the model explicitly for free-only arenas.
        if not model:
            return "ARENA_PAID_PROVIDER_DISALLOWED", ERROR_CLASS_POLICY
        cost_class = cost_class_fn(provider, model)
        if cost_class != "free":
            return "ARENA_PAID_PROVIDER_DISALLOWED", ERROR_CLASS_POLICY
    return None, None


def validate_arena_routing(
    routing: Dict[str, Any],
    participants: List[str],
    *,
    budget_usd: float,
    arena_cfg: Optional[Dict[str, Any]] = None,
    speaker: Optional[str] = None,
) -> Dict[str, Any]:
    """Fail-closed semantic validation of an arena routing payload.

    ``speaker=None`` validates every participant plus the default route
    (create-time); a specific ``speaker`` validates only that route
    (dispatch-time). Config/IO exceptions while EVALUATING are reported as
    ``error_class=transient`` — they must never be confused with a validated
    routing/policy failure, which is 1-strike.
    """
    try:
        from botex.server.config import _catalog_cost_class, load_config, resolve_provider
    except Exception:  # pragma: no cover - import environment failure
        return {
            "ok": False,
            "error": "ARENA_VALIDATION_UNAVAILABLE",
            "error_class": ERROR_CLASS_TRANSIENT,
        }

    try:
        cfg = load_config()
        eff_arena_cfg = dict(arena_cfg or (cfg.get("arena") or {}))
        allow_non_zdr = bool(isinstance(routing, dict) and routing.get("allow_non_zdr") is True)
        budget = float(budget_usd or 0.0)
        if not math.isfinite(budget) or budget < 0.0:
            budget = 0.0

        clean_participants = [
            sanitize_identifier(str(p or "")) for p in (participants or []) if str(p or "").strip()
        ]
        routes = routing.get("participants") if isinstance(routing, dict) else None
        if isinstance(routes, dict) and speaker is None:
            known = set(clean_participants)
            unknown = [s for s in routes if s not in known]
            if unknown:
                return {
                    "ok": False,
                    "error": "ARENA_UNKNOWN_PARTICIPANT_ROUTE",
                    "error_class": ERROR_CLASS_CONFIG,
                    "slugs": sorted(str(s) for s in unknown)[:8],
                }

        if speaker is not None:
            targets = [sanitize_identifier(str(speaker or ""))]
        else:
            targets = list(clean_participants)
            if not targets and routing.get("default"):
                targets = []  # default-only routing still validated below
        checked: List[Dict[str, str]] = []
        for slug in targets:
            if not slug:
                continue
            provider, model = resolve_speaker_route(routing, slug, eff_arena_cfg)
            error, error_class = _validate_one_route(
                provider=provider,
                model=model,
                budget_usd=budget,
                allow_non_zdr=allow_non_zdr,
                resolve_provider_fn=resolve_provider,
                cost_class_fn=_catalog_cost_class,
            )
            if error is not None:
                return {
                    "ok": False,
                    "error": error,
                    "error_class": error_class,
                    "speaker": slug,
                    "provider": provider,
                    "model": model,
                    "detail": _validation_detail(
                        error, speaker=slug, provider=provider, model=model
                    ),
                }
            checked.append({"speaker": slug, "provider": provider, "model": model})
        if speaker is None and not targets:
            # No participants routed — validate the bare default/fallback chain
            # so a totally unconfigured arena refuses to start.
            provider, model = resolve_speaker_route(routing, "", eff_arena_cfg)
            error, error_class = _validate_one_route(
                provider=provider,
                model=model,
                budget_usd=budget,
                allow_non_zdr=allow_non_zdr,
                resolve_provider_fn=resolve_provider,
                cost_class_fn=_catalog_cost_class,
            )
            if error is not None:
                return {
                    "ok": False,
                    "error": error,
                    "error_class": error_class,
                    "provider": provider,
                    "model": model,
                    "detail": _validation_detail(error, provider=provider, model=model),
                }
        return {"ok": True, "checked": checked}
    except Exception:
        return {
            "ok": False,
            "error": "ARENA_VALIDATION_UNAVAILABLE",
            "error_class": ERROR_CLASS_TRANSIENT,
        }


def validate_arena_resume(
    session: Dict[str, Any],
    *,
    arena_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Preflight for the extend-resume path: re-validate the persisted routing
    of a terminated arena BEFORE it flips back to ``running``.

    Without this, extending an arena whose free-tier models were yanked since
    creation resurrects it for milliseconds — the first resumed turn dies in
    dispatch and the arena stops again (the zombie-death echo one level up).
    Refusing here keeps the failure at the operator's fingertips, with the
    typed detail attached, and leaves the session state untouched.
    """
    routing = session.get("routing") if isinstance(session.get("routing"), dict) else {}
    participants = [str(p) for p in (session.get("participants") or [])]
    try:
        budget = float(session.get("budget_usd") or 0.0)
    except (TypeError, ValueError):
        budget = 0.0
    return validate_arena_routing(
        routing,
        participants,
        budget_usd=budget,
        arena_cfg=arena_cfg,
    )


def classify_execution_failure(result_data: Dict[str, Any]) -> str:
    """Best-effort error class for a failed arena-turn execution.

    Auth/model-not-found markers in the masked result text map to ``config``
    (operator wiring — retrying deterministically fails), everything else is
    ``transient`` provider flakiness.
    """
    haystack_parts: List[str] = []
    for key in ("status", "failure_kind", "error", "message", "summary", "failure_reason"):
        value = result_data.get(key)
        if isinstance(value, str) and value:
            haystack_parts.append(value.lower())
    haystack = " ".join(haystack_parts)[:2048]
    for marker in _AUTH_MARKERS:
        if marker in haystack:
            return ERROR_CLASS_CONFIG
    if _NUMERIC_AUTH_RE.search(haystack):
        return ERROR_CLASS_CONFIG
    for marker in _MODEL_NOT_FOUND_MARKERS:
        if marker in haystack:
            return ERROR_CLASS_CONFIG
    for marker in _POLICY_MARKERS:
        if marker in haystack:
            return ERROR_CLASS_POLICY
    return ERROR_CLASS_TRANSIENT


def clamp_turn_budget(
    *,
    session_budget_usd: float,
    session_spent_usd: float,
    cfg_turn_budget_usd: float,
) -> Optional[float]:
    """Per-turn budget cap. ``None`` = budget exhausted, do NOT dispatch.

    Never returns ``0.0`` — a non-positive limit means UNLIMITED downstream
    (providers/analytics.py check_budget_limit). ``budget > 0``: clamp to the
    remaining session budget. ``budget == 0`` (free-only): clamp to
    ``ARENA_FREE_TURN_CAP_USD`` as belt-and-braces against mislabeled free
    metadata.
    """
    try:
        cfg_cap = float(cfg_turn_budget_usd or 0.10)
    except (TypeError, ValueError):
        cfg_cap = 0.10
    if not math.isfinite(cfg_cap) or cfg_cap <= 0.0:
        cfg_cap = 0.10
    budget = float(session_budget_usd or 0.0)
    spent = max(0.0, float(session_spent_usd or 0.0))
    if budget > 0.0:
        remaining = budget - spent
        if remaining <= 0.0:
            return None
        return max(0.0001, min(cfg_cap, remaining))
    return min(cfg_cap, ARENA_FREE_TURN_CAP_USD)
