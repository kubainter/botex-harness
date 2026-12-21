# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
import json
import time
import urllib.request
from typing import Any, Dict, List, Optional

try:
    from botex.server.config import (
        app_headers,
        benchmarks_cache_file,
        load_config,
        resolve_provider,
    )
    from botex.skills.recipes import load_recipe_metadata
    from botex.tools.security import mask_secrets

    from .catalog import _infer_context_length
    from .providers import is_reasoning_capable_slug, resolve_api_key
except (ImportError, ValueError):
    from catalog import _infer_context_length
    from config import app_headers, benchmarks_cache_file, load_config, resolve_provider
    from providers import is_reasoning_capable_slug, resolve_api_key
    from recipes import load_recipe_metadata
    from security import mask_secrets

_VALID_TASK_TYPES_MAP: Dict[str, str] = {
    "coding": "coding",
    "review": "review",
    "architecture": "architecture",
    "fast": "fast",
    "general": "general",
}

_VALID_TIERS_MAP: Dict[str, str] = {
    "auto": "auto",
    "high": "high",
    "standard": "standard",
    "budget": "budget",
}

_FLAGSHIP_HINTS = (
    "claude-sonnet-4",
    "claude-opus-4",
    "claude-3.7-sonnet",
    "claude-3.5-sonnet",
    "gpt-5",
    "gpt-4o",
    "o3",
    "o4-mini",
    "qwen3-coder",
    "qwen-2.5-coder",
    "deepseek-r1",
    "deepseek-v3",
    "gemini-2.5-pro",
    "gemini-1.5-pro",
    "pareto-code",
    "coder",
    "nemotron",
    "llama-3.3",
)

_LIGHTWEIGHT_HINTS = (
    "nano",
    "lite",
    "mini",
    "flash",
    "haiku",
    "8b",
    "7b",
    "3b",
    "1b",
)


def _classify_model_tier(slug: str, pin: float, pout: float) -> str:
    """Classify a model slug and per-1M pricing into high, standard, or budget tier."""
    s_low = slug.lower()
    total_1m = pin + pout
    if any(k in s_low for k in _LIGHTWEIGHT_HINTS):
        return "budget"
    if any(
        k in s_low
        for k in ("opus", "gpt-5.4", "claude-sonnet-4", "o3", "gemini-2.5-pro", "deepseek-r1")
    ):
        return "high"
    if total_1m >= 6.0:
        return "high"
    if any(k in s_low for k in _FLAGSHIP_HINTS):
        return "standard"
    if total_1m <= 1.0:
        return "budget"
    return "standard"


def fetch_openrouter_benchmarks(
    cache_ttl_hours: float = 24.0,
    api_key: Optional[str] = None,
    provider_name: str = "openrouter",
) -> Dict[str, Dict[str, float]]:
    """Fetch OpenRouter model benchmarks with 24h atomic disk caching.

    Returns a mapping of normalized model slug -> {"coding_index": float, "tokens_per_second": float}.
    Fallback: Stale cache on network/rate-limit error; empty dict if unavailable.
    """
    cache_path = benchmarks_cache_file()
    now = time.time()

    # 1. Try reading from cache if fresh
    if cache_path.is_file():
        try:
            mtime = cache_path.stat().st_mtime
            if (now - mtime) < (cache_ttl_hours * 3600):
                cached_data = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(cached_data, dict):
                    return cached_data
        except Exception:
            pass

    # 2. Cache is missing or stale -> fetch from API
    cfg = load_config()
    pname, pcfg = resolve_provider(provider_name)
    base_url = str((pcfg or {}).get("base_url") or "https://openrouter.ai/api/v1").rstrip("/")
    if base_url.endswith("/models"):
        base_url = base_url[:-7]
    url = f"{base_url}/benchmarks"

    headers: Dict[str, str] = {"Accept": "application/json"}
    try:
        headers.update(app_headers())
    except Exception:
        pass

    resolved_key = resolve_api_key(
        api_key, pname or "openrouter", pcfg or {}, cfg.get("secrets", {})
    )
    if resolved_key:
        headers["Authorization"] = f"Bearer {resolved_key}"

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw_data = json.loads(resp.read().decode("utf-8"))
            items = raw_data.get("data", []) if isinstance(raw_data, dict) else raw_data
            parsed: Dict[str, Dict[str, float]] = {}
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    slug = (
                        str(
                            item.get("model_id")
                            or item.get("id")
                            or item.get("slug")
                            or item.get("model")
                            or ""
                        )
                        .strip()
                        .lower()
                    )
                    if not slug:
                        continue
                    speed = item.get("speed")
                    tps = 0.0
                    if isinstance(speed, dict):
                        tps = float(
                            speed.get("tokens_per_second")
                            or speed.get("throughput")
                            or speed.get("tps")
                            or 0.0
                        )
                    elif isinstance(speed, (int, float)):
                        tps = float(speed)
                    else:
                        tps = float(
                            item.get("tokens_per_second")
                            or item.get("throughput")
                            or item.get("tps")
                            or 0.0
                        )

                    coding = float(
                        item.get("coding_index")
                        or item.get("code")
                        or item.get("overall_index")
                        or item.get("score")
                        or 0.0
                    )
                    parsed[slug] = {
                        "coding_index": coding,
                        "tokens_per_second": tps,
                    }

            # Atomic save to cache
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_file = cache_path.with_suffix(".tmp")
            tmp_file.write_text(json.dumps(parsed, indent=2), encoding="utf-8")
            tmp_file.replace(cache_path)
            return parsed
    except Exception:
        # Fallback to stale cache if it exists
        if cache_path.is_file():
            try:
                stale_data = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(stale_data, dict):
                    return stale_data
            except Exception:
                pass
        return {}


DEFAULT_DAILY_PROVIDERS = (
    "nvidia",
    "google",
    "groq",
    "openrouter-free",
    "cloudflare",
    "ollama",
    "vertex",
    "openrouter",
)

_VALID_PROVIDERS_MAP: Dict[str, str] = {p: p for p in DEFAULT_DAILY_PROVIDERS}


def _load_rate_limiter(explicit: Optional[Any]) -> Optional[Any]:
    """Return explicit limiter or process-wide shared limiter (fail-open to None)."""
    if explicit is not None:
        return explicit
    try:
        from botex.providers.rate_limiter import get_rate_limiter

        return get_rate_limiter()
    except Exception:
        try:
            from rate_limiter import get_rate_limiter

            return get_rate_limiter()
        except Exception:
            return None


def _rate_limit_snapshot(
    provider: str,
    model: str,
    limiter: Any,
    limiter_stats: Dict[str, Any],
    est_tokens: int,
) -> Dict[str, Any]:
    """Compute a compact live RPM/TPM + preflight guard snapshot for one candidate."""
    skip_reason: Optional[str] = None
    if limiter is not None:
        try:
            skip_reason = limiter.preflight_skip(provider, model, est_tokens=float(est_tokens))
        except Exception:
            skip_reason = None

    pstats = limiter_stats.get(str(provider or "").strip().lower())
    if not isinstance(pstats, dict):
        pstats = {}

    def _ratio(avail_key: str, cap_key: str) -> Optional[float]:
        avail = pstats.get(avail_key)
        cap = pstats.get(cap_key)
        if avail is None or cap is None or isinstance(avail, bool) or isinstance(cap, bool):
            return None
        try:
            cap_f = float(cap)
            if cap_f <= 0.0:
                return None
            return max(0.0, min(1.0, float(avail) / cap_f))
        except (TypeError, ValueError):
            return None

    rpm_ratio = _ratio("requests_available", "requests_capacity")
    tpm_ratio = _ratio("tokens_available", "tokens_capacity")
    try:
        cooldown_s = max(0.0, float(pstats.get("cooldown_s") or 0.0))
    except (TypeError, ValueError):
        cooldown_s = 0.0
    try:
        wait_s = max(0.0, float(pstats.get("wait_s") or 0.0))
    except (TypeError, ValueError):
        wait_s = 0.0

    return {
        "skip_reason": skip_reason,
        "cooldown_s": round(cooldown_s, 3),
        "wait_s": round(wait_s, 3),
        "rpm_ratio": round(rpm_ratio, 3) if rpm_ratio is not None else None,
        "tpm_ratio": round(tpm_ratio, 3) if tpm_ratio is not None else None,
    }


def _headroom_penalty(rl: Dict[str, Any]) -> float:
    """Convert a rate-limit snapshot into an additive score penalty (lower is better)."""
    penalty = 0.0
    if rl.get("skip_reason"):
        penalty += 10_000.0
    cooldown_s = float(rl.get("cooldown_s") or 0.0)
    if cooldown_s > 0.0:
        penalty += 5_000.0 + min(cooldown_s, 3600.0)
    wait_s = float(rl.get("wait_s") or 0.0)
    if wait_s > 0.0:
        penalty += min(wait_s * 5.0, 200.0)
    rpm_ratio = rl.get("rpm_ratio")
    if rpm_ratio is not None:
        penalty += (1.0 - float(rpm_ratio)) * 15.0
    tpm_ratio = rl.get("tpm_ratio")
    if tpm_ratio is not None:
        penalty += (1.0 - float(tpm_ratio)) * 15.0
    return penalty


def _parse_target_providers(raw_prov: str, cfg: Dict[str, Any]) -> List[str]:
    """Resolve ``auto`` / ``all`` / CSV provider specs via static allowlist."""
    providers_cfg = cfg.get("providers") if isinstance(cfg, dict) else None
    if raw_prov in ("auto", "all"):
        if isinstance(providers_cfg, dict) and providers_cfg:
            configured = {str(k).strip().lower() for k in providers_cfg.keys()}
            matched = [p for p in DEFAULT_DAILY_PROVIDERS if p in configured]
            if matched:
                return matched
        return list(DEFAULT_DAILY_PROVIDERS)

    out: List[str] = []
    seen = set()
    for part in raw_prov.split(","):
        key = _VALID_PROVIDERS_MAP.get(part.strip().lower())
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _extract_pricing_per_m(pricing: Any) -> Optional[tuple[float, float]]:
    """Extract ``(prompt_1M, completion_1M)`` from catalog or OpenRouter pricing shapes."""
    if not isinstance(pricing, dict):
        return 0.0, 0.0
    try:
        if "prompt_per_m" in pricing or "completion_per_m" in pricing:
            pin = float(pricing.get("prompt_per_m") or 0.0)
            pout = float(pricing.get("completion_per_m") or 0.0)
        else:
            pin = float(pricing.get("prompt", 0) or 0.0) * 1_000_000
            pout = float(pricing.get("completion", 0) or 0.0) * 1_000_000
    except (TypeError, ValueError):
        return None
    if pin < 0 or pout < 0:
        return None
    return pin, pout


def get_recommended_models(
    task_type: str = "coding",
    limit: int = 5,
    include_free: bool = False,
    denylist_filter: Optional[Any] = None,
    provider: str = "openrouter",
    profile: Optional[str] = None,
    require_tools: bool = True,
    tier: str = "auto",
    api_key: Optional[str] = None,
    recipe: Optional[str] = None,
    est_tokens: int = 0,
    exclude_throttled: bool = False,
    rate_limiter: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """
    Rank models by task/recipe/tier heuristics, benchmarks, and live RPM/TPM headroom.

    Single-provider mode (e.g. ``"openrouter"``, ``"nvidia"``) preserves the direct
    ``/models`` fetch contract. Passing ``provider="auto"``, ``"all"``, or a
    comma-separated list of daily providers queries consolidated catalogs and
    never fails just because OpenRouter benchmarks are unreachable.

    ``include_free=True`` admits ``:free`` variants — they may log/train on
    prompts (non-ZDR), so they stay excluded by default.
    """
    norm_task = _VALID_TASK_TYPES_MAP.get(str(task_type or "").strip().lower(), "coding")
    norm_tier = _VALID_TIERS_MAP.get(str(tier or "").strip().lower(), "auto")

    recipe_meta = load_recipe_metadata(recipe) if recipe else {}
    if norm_tier == "auto" and recipe_meta.get("preferred_tier"):
        norm_tier = _VALID_TIERS_MAP.get(str(recipe_meta["preferred_tier"]).strip().lower(), "auto")

    w_meta = recipe_meta.get("weights", {}) if isinstance(recipe_meta.get("weights"), dict) else {}
    w_coding = float(
        w_meta.get(
            "coding",
            0.6 if norm_task == "coding" else (0.1 if norm_task == "fast" else 0.5),
        )
    )
    w_speed = float(
        w_meta.get(
            "speed",
            0.2 if norm_task == "coding" else (0.7 if norm_task == "fast" else 0.2),
        )
    )
    w_cost = float(
        w_meta.get(
            "cost",
            0.2 if norm_task == "coding" else (0.2 if norm_task == "fast" else 0.3),
        )
    )

    cfg = load_config()
    if denylist_filter is None:
        try:
            from botex.providers.denylist import DenylistFilter

            denylist_filter = DenylistFilter(cfg)
        except Exception:
            try:
                from denylist import DenylistFilter

                denylist_filter = DenylistFilter(cfg)
            except Exception:
                denylist_filter = None

    limiter = _load_rate_limiter(rate_limiter)
    limiter_stats: Dict[str, Any] = {}
    if limiter is not None:
        try:
            raw_stats = limiter.stats()
            if isinstance(raw_stats, dict):
                limiter_stats = raw_stats
        except Exception:
            limiter_stats = {}

    raw_prov = str(provider or "openrouter").strip().lower()
    is_multi = raw_prov in ("auto", "all") or ("," in raw_prov)
    providers_cfg = cfg.get("providers") if isinstance(cfg.get("providers"), dict) else {}

    benchmarks_data: Dict[str, Any] = {}
    models: List[Dict[str, Any]] = []
    single_pname = ""
    single_pcfg: Dict[str, Any] = {}

    if is_multi:
        target_providers = _parse_target_providers(raw_prov, cfg)
        if not target_providers:
            return []
        try:
            from botex.providers.catalog import get_consolidated_models

            models = get_consolidated_models(providers=target_providers, config=cfg)
        except Exception:
            try:
                from catalog import get_consolidated_models

                models = get_consolidated_models(providers=target_providers, config=cfg)
            except Exception as e:
                return [{"error": f"Failed to load consolidated catalogs: {mask_secrets(str(e))}"}]

        if "openrouter" in target_providers or "openrouter-free" in target_providers:
            or_pcfg = providers_cfg.get("openrouter") if isinstance(providers_cfg, dict) else {}
            or_key = resolve_api_key(api_key, "openrouter", or_pcfg or {}, cfg.get("secrets", {}))
            try:
                benchmarks_data = fetch_openrouter_benchmarks(
                    api_key=or_key, provider_name="openrouter"
                )
            except Exception:
                benchmarks_data = {}
    else:
        single_pname, single_pcfg = resolve_provider(provider or "openrouter")
        base_url = str(
            (single_pcfg or {}).get("base_url") or "https://openrouter.ai/api/v1"
        ).rstrip("/")
        url = f"{base_url}/models" if not base_url.endswith("/models") else base_url

        headers: Dict[str, str] = {"Accept": "application/json"}
        try:
            headers.update(app_headers())
        except Exception:
            pass

        resolved_key = resolve_api_key(
            api_key, single_pname or "openrouter", single_pcfg or {}, cfg.get("secrets", {})
        )
        if resolved_key:
            headers["Authorization"] = f"Bearer {resolved_key}"

        req = urllib.request.Request(url, headers=headers)

        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            prov_label = (
                "OpenRouter"
                if "openrouter" in str(single_pname or provider).lower()
                else str(single_pname or provider)
            )
            return [{"error": f"Failed to fetch models from {prov_label}: {mask_secrets(str(e))}"}]

        try:
            benchmarks_data = fetch_openrouter_benchmarks(
                api_key=resolved_key, provider_name=single_pname or provider
            )
        except Exception:
            benchmarks_data = {}

        models = data.get("data", []) if isinstance(data, dict) else []

    scored_models: List[Dict[str, Any]] = []
    for m in models:
        if not isinstance(m, dict):
            continue
        slug = str(m.get("id") or "").strip()
        if not slug:
            continue

        if is_multi:
            m_prov = str(m.get("provider") or "").strip().lower()
            if not m_prov:
                continue
            pcfg = providers_cfg.get(m_prov) if isinstance(providers_cfg.get(m_prov), dict) else {}
        else:
            m_prov = str(single_pname or provider).strip().lower()
            pcfg = single_pcfg if isinstance(single_pcfg, dict) else {}

        prov_caps = (pcfg or {}).get("capabilities") if isinstance(pcfg, dict) else {}
        if not isinstance(prov_caps, dict):
            prov_caps = {}

        is_nv = (m_prov == "nvidia") or ("nvidia" in m_prov)
        is_google = m_prov in ("google", "gemini", "aistudio")
        if is_google and slug.startswith("models/"):
            slug = slug.removeprefix("models/")

        if denylist_filter is not None and not denylist_filter.is_allowed(
            slug, provider=m_prov, profile=profile
        ):
            continue

        model_caps = prov_caps.get(slug) or prov_caps.get(f"models/{slug}") or {}
        params = m.get("supported_parameters")
        param_set = (
            {str(p).lower() for p in params} if isinstance(params, (list, tuple, set)) else set()
        )
        if require_tools:
            if "supports_tools" in model_caps:
                if not model_caps["supports_tools"]:
                    continue
            elif "supports_tools" in m:
                if not m.get("supports_tools"):
                    continue
            elif params is not None and isinstance(params, (list, tuple, set)):
                if "tools" not in param_set:
                    continue
            elif is_nv or is_google:
                # Active NVIDIA and Google AI Studio chat/coding models support tools
                pass

        context_length = int(model_caps.get("context_length") or m.get("context_length") or 0)
        if context_length <= 0:
            context_length = _infer_context_length(slug, 0)

        parsed_pricing = _extract_pricing_per_m(m.get("pricing"))
        if parsed_pricing is None:
            continue
        pin, pout = parsed_pricing

        # ZDR (Zero Data Retention) enforcement:
        # OpenRouter's free fallback providers (like Google AI Studio) may collect data.
        # To strictly enforce ZDR, we exclude slugs matching the pre-flight
        # gate's deny patterns (':free', 'openrouter/free') unless the caller
        # opted in via include_free, as well as offline ':batch' endpoints.
        s_low = slug.lower()
        if ":batch" in s_low:
            continue
        if (":free" in s_low or "openrouter/free" in s_low) and not include_free:
            continue

        rl = _rate_limit_snapshot(m_prov, slug, limiter, limiter_stats, est_tokens)
        if exclude_throttled and (rl["skip_reason"] is not None or rl["cooldown_s"] > 0.0):
            continue

        model_tier = _classify_model_tier(slug, pin, pout)
        if norm_tier != "auto" and model_tier != norm_tier:
            continue

        bm_entry = benchmarks_data.get(s_low) or benchmarks_data.get(s_low.split(":")[0])
        bm_info = None
        if bm_entry and (bm_entry.get("coding_index") or bm_entry.get("tokens_per_second")):
            coding_idx = float(bm_entry.get("coding_index") or 50.0)
            tps = float(bm_entry.get("tokens_per_second") or 40.0)
            bm_info = {"coding_index": round(coding_idx, 1), "tokens_per_second": round(tps, 1)}

            norm_coding = (coding_idx / 100.0) if coding_idx > 1.0 else coding_idx
            norm_speed = min(tps / 150.0, 2.0)
            norm_cost = 1.0 / (pin + pout + 0.1)
            composite_score = (
                (w_coding * norm_coding) + (w_speed * norm_speed) + (w_cost * norm_cost)
            )
            sort_score = -composite_score * 100.0
        else:
            sort_score = pin + pout
            if norm_task in ("coding", "review", "architecture"):
                if context_length < 32000:
                    continue
                is_flagship = any(h in s_low for h in _FLAGSHIP_HINTS)
                is_lightweight = any(lw in s_low for lw in _LIGHTWEIGHT_HINTS)
                if not is_flagship:
                    sort_score = sort_score * 1.5 + 100.0
                if norm_task in ("architecture", "review"):
                    if is_lightweight:
                        sort_score = (sort_score + 50.0) * 2.0
                    if "reasoning" in param_set or any(
                        r in s_low
                        for r in ("claude", "gpt-5", "o3", "deepseek-r1", "gemini-2.5-pro")
                    ):
                        sort_score *= 0.5
                else:
                    if is_lightweight:
                        sort_score += 20.0
            elif norm_task == "fast":
                if context_length < 16000:
                    continue
                if any(lw in s_low for lw in _LIGHTWEIGHT_HINTS):
                    sort_score *= 0.6

        sort_score += _headroom_penalty(rl)

        capabilities: List[str] = []
        for cap in ("tools", "reasoning", "structured_outputs", "response_format"):
            if cap in param_set:
                capabilities.append(cap)
        if (
            is_nv or is_google or model_caps.get("supports_tools") or m.get("supports_tools")
        ) and "tools" not in capabilities:
            capabilities.append("tools")
        if "reasoning" not in capabilities and is_reasoning_capable_slug(slug):
            capabilities.append("reasoning")

        entry_dict = {
            "id": slug,
            "name": m.get("name", slug),
            "provider": m_prov,
            "tier": model_tier,
            "context_length": context_length,
            "capabilities": capabilities,
            "description": str(m.get("description") or "")[:600],
            "pricing": {"prompt_1M": round(pin, 4), "completion_1M": round(pout, 4)},
            "rate_limit": rl,
            "_score": sort_score,
        }
        if bm_info:
            entry_dict["benchmark"] = bm_info
        scored_models.append(entry_dict)

    # Sort by lowest composite score
    scored_models.sort(key=lambda x: x["_score"])

    # Remove internal sorting score
    for m in scored_models:
        del m["_score"]

    return scored_models[:limit]


# Alias for backward compatibility and MCP tool parity
recommend_models = get_recommended_models


def estimate_task_tier(
    prompt: str = "",
    files: Optional[List[str]] = None,
    outline_lines: int = 0,
) -> str:
    """Heuristic estimator mapping task scale/complexity to a recommended tier.

    - "high": multi-file refactoring, architecture, deep design, or large codebases.
    - "budget": lightweight inspection, single-file typo/syntax, formatting, or quick q&a.
    - "standard": typical 1-2 file edits or standard bugfixes.
    """
    p_low = (prompt or "").lower().strip()
    file_count = len(files or [])

    # High complexity triggers
    if (
        file_count >= 4
        or outline_lines > 2000
        or any(
            k in p_low
            for k in (
                "architect",
                "adr",
                "migration",
                "redesign",
                "security audit",
                "deadlock",
            )
        )
    ):
        return "high"

    # Budget / Flash triggers
    if (
        file_count <= 1
        and outline_lines < 300
        and len(p_low) < 400
        and any(
            k in p_low
            for k in (
                "inspect",
                "check",
                "explain",
                "lint",
                "syntax",
                "format",
                "ping",
                "unit test for",
            )
        )
    ):
        return "budget"

    return "standard"


# Task-size routing tiers normalize through a module-constant allowlist —
# a malformed or prompt-derived token degrades to "standard" instead of
# leaking a raw string into profile resolution (CodeQL CWE-020 invariant).
_VALID_TASK_TIER_MAP: Dict[str, str] = {
    "high": "high",
    "standard": "standard",
    "budget": "budget",
}


def normalize_task_tier(tier: Any) -> str:
    """Normalize a raw tier token to a canonical module-constant tier name."""
    return _VALID_TASK_TIER_MAP.get(str(tier or "").strip().lower(), "standard")


def resolve_tier_profile(raw_tier: Any, tiers_cfg: Any) -> str:
    """Map an estimated task tier to a configured model profile.

    ``tiers_cfg`` is ``engine.task_size_routing.tiers`` — a tier-name ->
    profile-name map. A non-dict block or a missing/blank entry resolves
    to ``""`` so the caller simply keeps the existing resolution.
    """
    tier = normalize_task_tier(raw_tier)
    if not isinstance(tiers_cfg, dict):
        return ""
    profile = tiers_cfg.get(tier)
    if not isinstance(profile, str) or not profile.strip():
        return ""
    return profile.strip()
