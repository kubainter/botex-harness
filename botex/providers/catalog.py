# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""
BoteX Dynamic Model Catalog & Availability
==========================================
Unified model catalog service providing metadata parsing, pricing normalization,
tool-calling capability inspection, Zero Data Retention (ZDR) policy checks,
and TTL-backed caching with graceful stale fallback.
"""

from __future__ import annotations

import inspect
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field
from dataclasses import replace as _dc_replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from botex.server.config import PROJECT_ROOT, catalog_cache_file
    from botex.tools.security import exception_evidence, mask_secrets

    from .incident_probe import (
        append_incident_record,
        build_incident_record,
        emit_incident_safe,
    )
    from .providers import BaseProvider, ProviderRegistry
    from .wallet import _sanitize_raw_payload
except (ImportError, ValueError):
    from config import PROJECT_ROOT, catalog_cache_file
    from incident_probe import (
        append_incident_record,
        build_incident_record,
        emit_incident_safe,
    )
    from providers import BaseProvider, ProviderRegistry
    from security import exception_evidence, mask_secrets
    from wallet import _sanitize_raw_payload

# Allowlist of verified active models hosted on NVIDIA Cloud Functions.
# Tool-calling probe contract (Plan 149 Arena R2 consensus): verify tool
# support via ``chat.completions.create(tools=[...], tool_choice="required")``
# asserting ``choices[0].message.tool_calls[0].function.name`` — never treat
# ``GET /models`` HTTP 200 as proof that a model is callable or supports tools.
_ACTIVE_NVIDIA_MODELS: set[str] = {
    "google/gemma-3-12b-it",
    "minimaxai/minimax-m3.1-flash",
    "moonshotai/kimi-k3.1-pro",
    "nvidia/ising-calibration-1.5-31b",
    "nvidia/llama-3.1-nemotron-safety-guard-8b-v3",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "nvidia/nemotron-3.5-lightning-30b-a3b",
    "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "nvidia/riva-translate-4b-instruct-v2",
    "poolside/laguna-xs-2.1",
    "stepfun-ai/step-5-preview",
    "z-ai/glm-5.3-flash",
}

_NON_CHAT_MODEL_TYPES: frozenset[str] = frozenset(
    {
        "embed",
        "embedding",
        "embeddings",
        "rerank",
        "translation",
        "guard",
        "safety",
        "parse",
        "asr",
        "tts",
        "image",
        "video",
        "clip",
    }
)

CACHE_FILE_DEFAULT: Path = PROJECT_ROOT / ".model_pricing.json"
DEFAULT_TTL_HOURS: float = 24.0

_ON_UNKNOWN_MAP: Dict[str, str] = {
    "allow": "allow",
    "deny": "deny",
}


@dataclass(frozen=True)
class ModelMetadata:
    """Rich metadata representation for a model in provider catalogs."""

    id: str
    name: str = ""
    context_length: int = 0
    prompt_price_per_m: Optional[float] = None
    completion_price_per_m: Optional[float] = None
    supports_tools: Optional[bool] = None
    is_zdr_compliant: bool = True
    raw_entry: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_free(self) -> bool:
        """Convenience property identifying free-tier models."""
        slug_lower = self.id.lower()
        if ":free" in slug_lower or "openrouter/free" in slug_lower:
            return True
        if self.prompt_price_per_m is not None and self.completion_price_per_m is not None:
            return self.prompt_price_per_m == 0.0 and self.completion_price_per_m == 0.0
        return False

    def to_dict(self) -> Dict[str, Any]:
        """Serialize metadata for local caching and backwards compatibility.

        Includes legacy keys ('input', 'output', 'tools') consumed by botex/pricing.py.
        """
        clean_raw = (
            _sanitize_raw_payload(self.raw_entry)
            if isinstance(self.raw_entry, (dict, list))
            else self.raw_entry
        )
        return {
            "id": self.id,
            "name": mask_secrets(self.name),
            "context_length": self.context_length,
            "prompt_price_per_m": self.prompt_price_per_m,
            "completion_price_per_m": self.completion_price_per_m,
            "supports_tools": self.supports_tools,
            "is_zdr_compliant": self.is_zdr_compliant,
            "raw_entry": clean_raw,
            # Legacy compatibility keys
            "input": self.prompt_price_per_m,
            "output": self.completion_price_per_m,
            "tools": self.supports_tools,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any], default_id: str = "") -> ModelMetadata:
        """Deserialize from dictionary, handling current, raw, and legacy formats."""
        slug = str(data.get("id") or default_id or "")
        name = str(data.get("name") or slug)
        try:
            ctx = int(float(data.get("context_length") or 0))
        except (ValueError, TypeError, OverflowError):
            ctx = 0

        # 1. Resolve prompt price (per 1M tokens)
        prompt_val: Optional[float] = None
        if "prompt_price_per_m" in data:
            raw_p = data.get("prompt_price_per_m")
            if raw_p is not None:
                try:
                    prompt_val = float(raw_p)
                except (ValueError, TypeError):
                    prompt_val = None
        elif "input" in data:
            raw_p = data.get("input")
            if raw_p is not None:
                try:
                    prompt_val = float(raw_p)
                except (ValueError, TypeError):
                    prompt_val = None
        elif "pricing" in data and isinstance(data.get("pricing"), dict):
            pricing_dict = data["pricing"]
            try:
                raw_prompt = float(pricing_dict.get("prompt", -1))
                if raw_prompt >= 0:
                    prompt_val = raw_prompt * 1_000_000.0
            except (ValueError, TypeError, OverflowError):
                prompt_val = None

        # 2. Resolve completion price (per 1M tokens)
        comp_val: Optional[float] = None
        if "completion_price_per_m" in data:
            raw_c = data.get("completion_price_per_m")
            if raw_c is not None:
                try:
                    comp_val = float(raw_c)
                except (ValueError, TypeError):
                    comp_val = None
        elif "output" in data:
            raw_c = data.get("output")
            if raw_c is not None:
                try:
                    comp_val = float(raw_c)
                except (ValueError, TypeError):
                    comp_val = None
        elif "pricing" in data and isinstance(data.get("pricing"), dict):
            pricing_dict = data["pricing"]
            try:
                raw_comp = float(pricing_dict.get("completion", -1))
                if raw_comp >= 0:
                    comp_val = raw_comp * 1_000_000.0
            except (ValueError, TypeError, OverflowError):
                comp_val = None

        # 3. Resolve tool capability
        tools_val: Optional[bool] = None
        if "supports_tools" in data:
            st = data.get("supports_tools")
            tools_val = bool(st) if st is not None else None
        elif "supported_parameters" in data:
            params = data.get("supported_parameters")
            if params is None:
                tools_val = None
            elif isinstance(params, (list, tuple, set)):
                tools_val = "tools" in params
            else:
                tools_val = None
        elif "tools" in data:
            st = data.get("tools")
            tools_val = bool(st) if st is not None else None

        # 4. Resolve ZDR compliance
        if "is_zdr_compliant" in data:
            zdr_comp = bool(data.get("is_zdr_compliant"))
        else:
            slug_lower = slug.lower()
            zdr_comp = not (":free" in slug_lower or "openrouter/free" in slug_lower)

        # 5. Resolve raw entry
        if "raw_entry" in data and isinstance(data.get("raw_entry"), dict):
            raw = dict(data["raw_entry"])
        elif "pricing" in data or "supported_parameters" in data:
            raw = dict(data)
        else:
            raw = {}

        return cls(
            id=slug,
            name=name,
            context_length=ctx,
            prompt_price_per_m=prompt_val,
            completion_price_per_m=comp_val,
            supports_tools=tools_val,
            is_zdr_compliant=zdr_comp,
            raw_entry=raw,
        )


class ModelCatalog:
    """Dynamic model catalog service with TTL caching, offline fallback, and capability inspection."""

    def __init__(
        self,
        provider: Optional[BaseProvider] = None,
        provider_name: str = "openrouter",
        provider_cfg: Optional[Dict[str, Any]] = None,
        cache_file: Optional[Path | str] = None,
        ttl_hours: float = DEFAULT_TTL_HOURS,
        api_key: Optional[str] = None,
    ) -> None:
        if isinstance(provider, str):
            provider_name = provider
            provider = None

        if provider is not None:
            self.provider = provider
        else:
            self.provider = ProviderRegistry.get(provider_name, provider_cfg)

        self.provider_name = self.provider.name
        self.provider_cfg = self.provider.config
        self.api_key = api_key
        self.ttl_hours = float(ttl_hours)
        self.cache_file = Path(cache_file) if cache_file else catalog_cache_file()
        self._models: Dict[str, ModelMetadata] = {}
        self._fetched_at: float = 0.0
        self._loaded: bool = False

    @property
    def cache_key(self) -> str:
        """Cache dictionary key corresponding to the provider's base_url."""
        try:
            url = self.provider.base_url
        except ValueError:
            return f"{self.provider_name}://unconfigured"
        return mask_secrets(url.rstrip("/"))

    def get_model(self, model_id: str) -> Optional[ModelMetadata]:
        """Lookup model metadata by slug (case-insensitive and trimmed fallback)."""
        if not self._loaded:
            self.load()
        if model_id in self._models:
            return self._models[model_id]
        bare = (model_id or "").strip().removeprefix("models/")
        if bare in self._models:
            return self._models[bare]
        norm = bare.lower()
        for mid, meta in self._models.items():
            if mid.strip().removeprefix("models/").lower() == norm:
                return meta
        return None

    def list_models(self) -> List[ModelMetadata]:
        """Return list of all cached model metadata entries."""
        if not self._loaded:
            self.load()
        return list(self._models.values())

    def check_tool_support(self, model_id: str, on_unknown: str = "allow") -> bool:
        """Check if model supports tool calling with precedence:

        1. Operator capability override in provider config (case-insensitive)
        2. Catalog metadata 'supports_tools'
        3. Configured on_unknown fallback policy ('allow' vs 'deny')
        """
        # 1. Operator override (case-insensitive resolution)
        meta = self.get_model(model_id)
        meta_id = meta.id if meta is not None else None

        cand_keys: List[str] = [model_id, model_id.strip().lower()]
        if meta_id:
            cand_keys.extend([meta_id, meta_id.strip().lower()])

        # Also inspect provider capabilities dict to match lowered keys
        cfg_caps = (self.provider_cfg or {}).get("capabilities")
        if isinstance(cfg_caps, dict):
            cand_norms = {k.strip().lower() for k in cand_keys if k}
            for raw_k in cfg_caps.keys():
                if isinstance(raw_k, str) and raw_k.strip().lower() in cand_norms:
                    cand_keys.append(raw_k)

        seen_keys = set()
        for cand in cand_keys:
            if not cand or cand in seen_keys:
                continue
            seen_keys.add(cand)
            caps = self.provider.get_model_capabilities(cand)
            if isinstance(caps, dict):
                if "supports_tools" in caps:
                    return bool(caps["supports_tools"])
                if "tools" in caps:
                    return bool(caps["tools"])

        # 2. Catalog metadata
        if meta is not None and meta.supports_tools is not None:
            return bool(meta.supports_tools)

        # 3. on_unknown policy (CodeQL CWE-020 static literal mapping)
        norm_policy = _ON_UNKNOWN_MAP.get(str(on_unknown).strip().lower(), "allow")
        return norm_policy != "deny"

    def load(self, force_refresh: bool = False) -> Dict[str, ModelMetadata]:
        """Load catalog from cache if fresh, otherwise fetch from provider API.

        Falls back to stale cache on network failure or offline mode.
        """
        cached_entry = self._read_cache_entry()
        now = time.time()

        if isinstance(cached_entry, dict):
            try:
                self._fetched_at = float(cached_entry.get("fetched_at") or 0.0)
            except (ValueError, TypeError):
                self._fetched_at = 0.0

            if (now - self._fetched_at) < (self.ttl_hours * 3600.0) and not force_refresh:
                raw_catalog = cached_entry.get("catalog") or cached_entry.get("models")
                if isinstance(raw_catalog, dict):
                    self._models = {
                        mid: ModelMetadata.from_dict(
                            d if isinstance(d, dict) else {}, default_id=mid
                        )
                        for mid, d in raw_catalog.items()
                        if isinstance(mid, str)
                    }
                    self._loaded = True
                    return self._models

        # If expired or force_refresh requested, fetch from provider
        try:
            fetched_models = self.fetch_from_provider()
            # If provider returned empty list and we have a valid stale cached catalog,
            # retain stale cache rather than wiping out disk state
            if not fetched_models and isinstance(cached_entry, dict):
                stale_cat = cached_entry.get("catalog") or cached_entry.get("models")
                if isinstance(stale_cat, dict) and stale_cat:
                    sys.stderr.write(
                        "[BoteX] Provider returned empty catalog; retaining stale cache.\n"
                    )
                    self._models = {
                        mid: ModelMetadata.from_dict(
                            d if isinstance(d, dict) else {}, default_id=mid
                        )
                        for mid, d in stale_cat.items()
                        if isinstance(mid, str)
                    }
                    self._loaded = True
                    return self._models

            self._models = {m.id: m for m in fetched_models}
            self._fetched_at = now
            self._loaded = True
            self._write_cache_entry(self._models)
            return self._models
        except Exception as exc:
            err_msg = (
                f"[BoteX] Catalog fetch failed ({type(exc).__name__}); using stale cache if any.\n"
            )
            sys.stderr.write(err_msg)

        # Stale cache fallback on network/HTTP exception
        if isinstance(cached_entry, dict):
            raw_catalog = cached_entry.get("catalog") or cached_entry.get("models")
            if isinstance(raw_catalog, dict):
                self._models = {
                    mid: ModelMetadata.from_dict(d if isinstance(d, dict) else {"id": mid})
                    for mid, d in raw_catalog.items()
                    if isinstance(mid, str)
                }
            else:
                self._models = {}
        else:
            self._models = {}
        self._loaded = True
        return self._models

    def fetch_from_provider(
        self,
        timeout: float = 10.0,
        *,
        incident_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[ModelMetadata]:
        """Fetch model list from provider API and parse into ModelMetadata.

        ``incident_sink`` receives redacted wire-shape records (plan 060); it
        is forwarded to the provider adapter only when the adapter's
        ``fetch_catalog`` accepts the kwarg, so plain mocks keep working.
        """
        try:
            resolved_key = self.provider.resolve_api_key(explicit_key=self.api_key)
        except Exception as exc:
            _emit_skipped_incident(incident_sink, self.provider_name, self.provider, exc)
            raise
        raw_list = _call_maybe_with_incident_sink(
            self.provider.fetch_catalog,
            incident_sink,
            api_key=resolved_key,
            timeout=timeout,
        )

        deny_patterns: Sequence[str] = ((self.provider_cfg or {}).get("zdr") or {}).get(
            "deny_patterns"
        ) or [
            ":free",
            "openrouter/free",
        ]

        results: List[ModelMetadata] = []
        for raw in raw_list:
            if not isinstance(raw, dict):
                continue
            if raw.get("active") is False:
                continue
            raw_model_type = raw.get("model_type")
            if (
                isinstance(raw_model_type, str)
                and raw_model_type.strip().lower() in _NON_CHAT_MODEL_TYPES
            ):
                continue
            slug = raw.get("id")
            if not slug or not isinstance(slug, str):
                continue
            meta = self._parse_raw_entry(raw, deny_patterns)
            results.append(meta)
        return results

    def _parse_raw_entry(self, raw: Dict[str, Any], deny_patterns: Sequence[str]) -> ModelMetadata:
        """Parse raw provider JSON dictionary into standardized ModelMetadata."""
        slug = str(raw.get("id") or "")
        if self.provider_name in ("google", "gemini", "aistudio") and slug.startswith("models/"):
            slug = slug.removeprefix("models/")
        name = mask_secrets(str(raw.get("name") or slug))
        clean_raw = _sanitize_raw_payload(raw) if isinstance(raw, (dict, list)) else raw

        caps = self.provider.get_model_capabilities(slug)
        if "context_length" in caps:
            raw_ctx = caps.get("context_length")
        elif raw.get("context_length") is not None:
            raw_ctx = raw.get("context_length")
        else:
            raw_ctx = raw.get("context_window")
        try:
            ctx = 0 if raw_ctx is None or isinstance(raw_ctx, bool) else max(0, int(float(raw_ctx)))
        except (ValueError, TypeError, OverflowError):
            ctx = 0

        # Pricing parsing
        raw_pricing = raw.get("pricing")
        pricing: Dict[str, Any] = raw_pricing if isinstance(raw_pricing, dict) else {}
        prompt_val: Optional[float] = None
        comp_val: Optional[float] = None

        raw_p_per_m = raw.get("prompt_price_per_m")
        if raw_p_per_m is not None and not isinstance(raw_p_per_m, bool):
            try:
                parsed_p = float(raw_p_per_m)
                if math.isfinite(parsed_p) and parsed_p >= 0:
                    prompt_val = parsed_p
            except (ValueError, TypeError, OverflowError):
                prompt_val = None
        elif pricing:
            raw_p_tok = pricing.get("prompt", -1)
            if not isinstance(raw_p_tok, bool):
                try:
                    raw_prompt = float(raw_p_tok)
                    if math.isfinite(raw_prompt) and raw_prompt >= 0:
                        prompt_val = raw_prompt * 1_000_000.0
                except (ValueError, TypeError, OverflowError):
                    prompt_val = None

        raw_c_per_m = raw.get("completion_price_per_m")
        if raw_c_per_m is not None and not isinstance(raw_c_per_m, bool):
            try:
                parsed_c = float(raw_c_per_m)
                if math.isfinite(parsed_c) and parsed_c >= 0:
                    comp_val = parsed_c
            except (ValueError, TypeError, OverflowError):
                comp_val = None
        elif pricing:
            raw_c_tok = pricing.get("completion", -1)
            if not isinstance(raw_c_tok, bool):
                try:
                    raw_comp = float(raw_c_tok)
                    if math.isfinite(raw_comp) and raw_comp >= 0:
                        comp_val = raw_comp * 1_000_000.0
                except (ValueError, TypeError, OverflowError):
                    comp_val = None

        # Operator-declared prices win over (absent) catalog pricing —
        # providers without a price list (e.g. Google AI Studio) are only
        # verifiable through providers.<name>.pricing_overrides.
        overrides_map = (self.provider_cfg or {}).get("pricing_overrides")
        over = None
        if isinstance(overrides_map, dict):
            over = overrides_map.get(slug)
            if not isinstance(over, dict) and "/" in slug:
                over = overrides_map.get(slug.split("/", 1)[-1])
        if isinstance(over, dict):
            raw_over_in = over.get("input", over.get("input_usd_per_million"))
            if raw_over_in is not None and not isinstance(raw_over_in, bool):
                try:
                    parsed_over_in = float(raw_over_in)
                    if math.isfinite(parsed_over_in) and parsed_over_in >= 0:
                        prompt_val = parsed_over_in
                except (TypeError, ValueError, OverflowError):
                    pass
            raw_over_out = over.get("output", over.get("output_usd_per_million"))
            if raw_over_out is not None and not isinstance(raw_over_out, bool):
                try:
                    parsed_over_out = float(raw_over_out)
                    if math.isfinite(parsed_over_out) and parsed_over_out >= 0:
                        comp_val = parsed_over_out
                except (TypeError, ValueError, OverflowError):
                    pass

        # Tool calling capability
        if "supports_tools" in caps:
            supports_tools: Optional[bool] = bool(caps["supports_tools"])
        elif "tools" in caps:
            supports_tools = bool(caps["tools"])
        else:
            raw_supports_tools = raw.get("supports_tools")
            supported_params = raw.get("supported_parameters")
            supported_features = raw.get("supported_features")
            if isinstance(raw_supports_tools, bool):
                supports_tools = raw_supports_tools
            elif isinstance(supported_params, (list, tuple, set)):
                supports_tools = "tools" in supported_params
            elif isinstance(supported_features, (list, tuple, set)):
                supports_tools = "tools" in supported_features
            else:
                supports_tools = None

        # ZDR compliance check
        slug_lower = slug.lower()
        is_zdr = not any(p.lower() in slug_lower for p in deny_patterns)

        return ModelMetadata(
            id=slug,
            name=name,
            context_length=ctx,
            prompt_price_per_m=prompt_val,
            completion_price_per_m=comp_val,
            supports_tools=supports_tools,
            is_zdr_compliant=is_zdr,
            raw_entry=clean_raw,
        )

    def _read_cache_entry(self) -> Optional[Dict[str, Any]]:
        """Read cache file and return entry for this provider's base_url."""
        if not self.cache_file.exists():
            return None
        try:
            payload = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return None
            catalogs = payload.get("catalogs")
            if not isinstance(catalogs, dict):
                catalogs = {}
            # Legacy cache migration
            if not catalogs and isinstance(payload.get("catalog"), dict):
                catalogs = {"https://openrouter.ai/api/v1": payload["catalog"]}
            if not catalogs and isinstance(payload.get("models"), dict):
                catalogs = {"https://openrouter.ai/api/v1": payload["models"]}
            entry = catalogs.get(self.cache_key)
            if isinstance(entry, dict):
                return entry
            return None
        except Exception:
            return None

    def _write_cache_entry(self, models: Dict[str, ModelMetadata]) -> None:
        """Update and persist cache file with new catalog entry."""
        payload: Dict[str, Any] = {}
        if self.cache_file.exists():
            try:
                raw_data = json.loads(self.cache_file.read_text(encoding="utf-8"))
                if isinstance(raw_data, dict):
                    payload = raw_data
            except Exception:
                payload = {}

        catalogs = payload.get("catalogs")
        if not isinstance(catalogs, dict):
            catalogs = {}
        if not catalogs and isinstance(payload.get("catalog"), dict):
            catalogs = {"https://openrouter.ai/api/v1": payload["catalog"]}

        now = time.time()
        catalogs[self.cache_key] = {
            "fetched_at": now,
            "catalog": {mid: meta.to_dict() for mid, meta in models.items()},
        }
        payload["fetched_at"] = now
        payload["catalogs"] = catalogs

        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            # Atomic replace: the cache file is shared between the live server
            # (request-time refresh) and the idle maintenance job — a torn or
            # interleaved write would wipe the other writers' provider entries.
            tmp_path = self.cache_file.with_name(f"{self.cache_file.name}.{os.getpid()}.tmp")
            tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(str(tmp_path), str(self.cache_file))
        except Exception as exc:
            err_msg = f"[BoteX] Failed to write catalog cache: {type(exc).__name__}\n"
            sys.stderr.write(err_msg)


_VALID_PROVIDERS_MAP: Dict[str, str] = {
    "openrouter": "openrouter",
    "openrouter-free": "openrouter-free",
    "nvidia": "nvidia",
    "ollama": "ollama",
    # Aliases collapse onto the canonical "google" provider entry so the
    # consolidated catalog never duplicates the same endpoint.
    "google": "google",
    "aistudio": "google",
    "gemini": "google",
    "groq": "groq",
    # Cloudflare Workers AI aliases collapse onto the canonical entry.
    "cloudflare": "cloudflare",
    "workers-ai": "cloudflare",
    "workers_ai": "cloudflare",
    "cf-workers-ai": "cloudflare",
    "cf_workers_ai": "cloudflare",
    # Google Cloud Vertex AI aliases collapse onto the canonical entry.
    "vertex": "vertex",
    "vertexai": "vertex",
    "vertex-ai": "vertex",
    "vertex_ai": "vertex",
}

_KNOWN_DISPLAY_NAMES: Dict[str, str] = {
    "bielik-direct:latest": "Bielik Direct (Lokalny 11B)",
    "Bielik-11B-v3.2-Instruct.Q4_K_M": "Bielik 11B v3.2 Instruct (Lokalny)",
    "Bielik-4.5B-v3.0-Instruct.Q4_K_M": "Bielik 4.5B Instruct (Lokalny, czat)",
    "Bielik-4.5B-v3.0-Instruct.Q8_0": "Bielik 4.5B Instruct (Lokalny, czat)",
    "Qwen3.5-9B-OBLITERATED.i1-Q4_K_M": "Qwen 3.5 9B Obliterated (Lokalny)",
    "liquid/lfm-3-1.7b:free": "Liquid LFM 3 1.7B:free",
    "deepseek/deepseek-r1": "DeepSeek R1",
    "deepseek/deepseek-v3.2": "DeepSeek V3.2",
    "deepseek/deepseek-v4-flash-0731": "DeepSeek V4 Flash",
    "meta-llama/llama-3.1-8b-instruct": "Llama 3.1 8B Instruct",
    "meta/llama-3.3-70b-instruct": "Llama 3.3 70B Instruct",
    "meta/llama-3.2-11b-vision-instruct": "Llama 3.2 11B Vision Instruct (NIM)",
    "google/gemini-2.5-flash": "Gemini 2.5 Flash",
    "google/gemini-2.5-flash-lite": "Gemini 2.5 Flash Lite",
    "google/gemma-4-31b-it:free": "Gemma 4 31B IT:free",
    "qwen/qwen3-coder": "Qwen 3 Coder",
    "qwen/qwen3-coder-flash": "Qwen 3 Coder Flash",
    "qwen/qwen3-coder-480b-a35b-instruct": "Qwen 3 Coder 480B",
    "nvidia/nemotron-3.5-lightning:free": "Nemotron 3.5 Lightning:free",
    "nvidia/nemotron-3.5-super-vl:free": "Nemotron 3.5 Super VL:free",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free": "Nemotron 3 Nano Omni 30B:free",
    "openai/gpt-4o-mini": "GPT-4o Mini",
    "anthropic/claude-3.7-sonnet": "Claude 3.7 Sonnet",
    "anthropic/claude-3.5-sonnet": "Claude 3.5 Sonnet",
    "openrouter/auto": "OpenRouter Auto Router",
    "openrouter/free": "OpenRouter Free Router:free",
}

_TOKEN_UPPER_MAP: Dict[str, str] = {
    "lfm": "LFM",
    "gpt": "GPT",
    "llm": "LLM",
    "vl": "VL",
    "it": "IT",
    "r1": "R1",
    "v2": "V2",
    "v3": "V3",
    "v4": "V4",
    "o1": "o1",
    "o3": "o3",
    "o4": "o4",
    "ai": "AI",
    "nim": "NIM",
    "xl": "XL",
    "xs": "XS",
    "moe": "MoE",
    "qwen": "Qwen",
    "qwen2": "Qwen2",
    "qwen3": "Qwen3",
    "deepseek": "DeepSeek",
    "openai": "OpenAI",
    "nvidia": "NVIDIA",
    "meta-llama": "Meta Llama",
}


def _format_readable_name(slug: str, raw_name: str = "") -> str:
    """Return a clean human-readable model name from its slug or raw provider name."""
    clean_slug = slug.strip()
    if clean_slug in _KNOWN_DISPLAY_NAMES:
        return _KNOWN_DISPLAY_NAMES[clean_slug]
    if raw_name and raw_name.strip() and raw_name.strip() != clean_slug:
        return mask_secrets(raw_name.strip())

    is_free_slug = clean_slug.lower().endswith(":free")
    base_slug = clean_slug[:-5] if is_free_slug else clean_slug
    parts = base_slug.split("/", 1)
    model_part = parts[1] if len(parts) > 1 else parts[0]
    vendor_part = parts[0].lstrip("~") if len(parts) > 1 else ""

    tokens = model_part.replace("_", "-").split("-")
    formatted_tokens: List[str] = []
    for tok in tokens:
        if not tok:
            continue
        low = tok.lower()
        if low in _TOKEN_UPPER_MAP:
            formatted_tokens.append(_TOKEN_UPPER_MAP[low])
        elif len(low) >= 2 and low[-1] == "b" and low[:-1].replace(".", "").isdigit():
            formatted_tokens.append(tok[:-1] + "B")
        elif low[0].isdigit():
            formatted_tokens.append(tok)
        else:
            formatted_tokens.append(tok.capitalize())

    readable = " ".join(formatted_tokens)
    if vendor_part:
        v_low = vendor_part.lower()
        v_clean = _TOKEN_UPPER_MAP.get(v_low, vendor_part.capitalize())
        if not readable.lower().startswith(v_clean.lower()):
            readable = f"{v_clean} {readable}"

    if is_free_slug and not readable.lower().endswith(":free"):
        readable = f"{readable}:free"
    return mask_secrets(readable or clean_slug)


def _infer_context_length(slug: str, current_ctx: int) -> int:
    """Return explicit context_length if positive, otherwise infer from model family."""
    if current_ctx and current_ctx > 0:
        return int(current_ctx)
    s = slug.lower()
    if "gemini" in s or "1m" in s:
        return 1048576
    if "claude" in s or "200k" in s:
        return 200000
    if any(
        k in s
        for k in (
            "deepseek",
            "qwen",
            "llama-3.1",
            "llama-3.2",
            "llama-3.3",
            "llama-4",
            "gpt-4o",
            "gpt-4.1",
            "o1",
            "o3",
            "o4",
            "nemotron",
            "mistral-large",
            "codestral",
            "gemma-3",
            "gemma-4",
        )
    ):
        return 131072
    if any(k in s for k in ("yi-", "jamba", "command-r", "mixtral-8x22b")):
        return 65536
    return 32768


# In-memory TTL cache for consolidated models endpoint (<20ms response target)
_CONSOLIDATED_MEM_CACHE: Dict[str, Any] = {
    "timestamp": 0.0,
    "cache_mtime": 0.0,
    "cache_path": "",
    "models": [],
}


def get_consolidated_models(
    providers: Sequence[str] = (
        "openrouter",
        "openrouter-free",
        "nvidia",
        "ollama",
        "google",
        "groq",
        "cloudflare",
        "vertex",
    ),
    config: Optional[Dict[str, Any]] = None,
    cache_file: Optional[Path | str] = None,
    ttl_seconds: float = 300.0,
    force_refresh: bool = False,
) -> List[Dict[str, Any]]:
    """Return consolidated, deduplicated model list across configured providers.

    Uses in-memory TTL caching backed by ModelCatalog's persistent cache to
    respond in <5ms for UI model selectors.
    """
    resolved_cache_file = Path(cache_file) if cache_file else catalog_cache_file()
    cache_path_str = str(resolved_cache_file)
    try:
        mtime = resolved_cache_file.stat().st_mtime if resolved_cache_file.exists() else 0.0
    except OSError:
        mtime = 0.0

    now = time.time()
    norm_providers = tuple(
        _VALID_PROVIDERS_MAP[p.strip().lower()]
        for p in providers
        if isinstance(p, str) and p.strip().lower() in _VALID_PROVIDERS_MAP
    )
    if not norm_providers:
        norm_providers = (
            "openrouter",
            "openrouter-free",
            "nvidia",
            "ollama",
            "google",
            "groq",
            "cloudflare",
            "vertex",
        )

    if (
        not force_refresh
        and _CONSOLIDATED_MEM_CACHE["models"]
        and _CONSOLIDATED_MEM_CACHE["cache_path"] == cache_path_str
        and _CONSOLIDATED_MEM_CACHE["cache_mtime"] == mtime
        and (now - float(_CONSOLIDATED_MEM_CACHE["timestamp"])) < ttl_seconds
        and _CONSOLIDATED_MEM_CACHE.get("providers") == norm_providers
    ):
        return list(_CONSOLIDATED_MEM_CACHE["models"])

    if config is None:
        try:
            from botex.server.config import load_config

            config = load_config()
        except Exception:
            try:
                from config import load_config

                config = load_config()
            except Exception:
                config = {}

    providers_cfg = (config or {}).get("providers", {}) if isinstance(config, dict) else {}
    entries_by_key: Dict[str, Dict[str, Any]] = {}

    from botex.providers.analytics import _FREE_PROVIDER_NAMES, _PAID_ONLY_PROVIDER_NAMES

    def _add_meta(meta: ModelMetadata, target_provider: str) -> None:
        prov_literal = _VALID_PROVIDERS_MAP.get(target_provider, "openrouter")
        prov_cfg = providers_cfg.get(prov_literal) if isinstance(providers_cfg, dict) else None
        local_free = bool(
            isinstance(prov_cfg, dict)
            and (
                prov_cfg.get("local")
                or prov_cfg.get("free_tier")
                or prov_cfg.get("api_key_fallback")
            )
        )
        if prov_literal == "vertex":
            free_flag = False
        elif prov_literal == "openrouter":
            if meta.is_free:
                if "openrouter-free" in norm_providers:
                    prov_literal = "openrouter-free"
                    free_flag = True
                else:
                    return
            else:
                free_flag = False
        elif prov_literal == "openrouter-free":
            if not meta.is_free:
                return
            free_flag = True
        else:
            provider_free = prov_literal in _FREE_PROVIDER_NAMES
            free_flag = (
                False
                if prov_literal in _PAID_ONLY_PROVIDER_NAMES
                else (bool(meta.is_free) or local_free or provider_free)
            )

        prompt_p = 0.0 if free_flag else round(float(meta.prompt_price_per_m or 0.0), 4)
        comp_p = 0.0 if free_flag else round(float(meta.completion_price_per_m or 0.0), 4)
        zdr_flag = (
            bool(meta.is_zdr_compliant)
            if (local_free or prov_literal in ("nvidia", "google"))
            else False
            if (free_flag or prov_literal == "openrouter-free")
            else bool(meta.is_zdr_compliant)
        )
        tools_flag = bool(meta.supports_tools) if meta.supports_tools is not None else None

        item = {
            "id": meta.id,
            "name": _format_readable_name(meta.id, meta.name),
            "provider": prov_literal,
            "is_free": free_flag,
            "context_length": _infer_context_length(meta.id, meta.context_length),
            "pricing": {
                "prompt_per_m": prompt_p,
                "completion_per_m": comp_p,
            },
            "supports_tools": tools_flag,
            "is_zdr_compliant": zdr_flag,
        }
        dedup_key = f"{prov_literal}:{meta.id}"
        entries_by_key[dedup_key] = item

    loaded_by_base_url: Dict[str, List[ModelMetadata]] = {}
    try:
        from botex.providers.denylist import DenylistFilter
    except ImportError:
        from denylist import DenylistFilter

    deny_filter = DenylistFilter(config)
    for prov_name in norm_providers:
        pcfg = providers_cfg.get(prov_name) if isinstance(providers_cfg, dict) else None
        # A provider whose endpoint still carries an unresolved runtime
        # placeholder (e.g. Cloudflare {account_id} without
        # CLOUDFLARE_ACCOUNT_ID) is treated as unconfigured — skip the
        # tier instead of emitting errors for the whole catalog.
        try:
            _probe = ProviderRegistry.get(prov_name, pcfg if isinstance(pcfg, dict) else None)
            if "{account_id}" in str(getattr(_probe, "base_url", "") or ""):
                continue
        except Exception:
            pass
        _use_short_or_ttl = "openrouter-free" in norm_providers and prov_name in (
            "openrouter",
            "openrouter-free",
        )
        cat = ModelCatalog(
            provider_name=prov_name,
            provider_cfg=pcfg if isinstance(pcfg, dict) else None,
            cache_file=resolved_cache_file,
            ttl_hours=4.0 if _use_short_or_ttl else DEFAULT_TTL_HOURS,
        )
        b_key = cat.cache_key
        if not force_refresh and b_key in loaded_by_base_url:
            models_list = loaded_by_base_url[b_key]
        else:
            if force_refresh:
                cat.load(force_refresh=True)
            models_list = cat.list_models()
            loaded_by_base_url[b_key] = models_list

        for m in models_list:
            if prov_name == "nvidia" and m.id not in _ACTIVE_NVIDIA_MODELS:
                continue
            # Google's /models catalog prefixes ids ("models/gemini-…") — the
            # OpenAI-compatible chat endpoint expects the bare slug.
            if prov_name == "google" and m.id.startswith("models/"):
                m = _dc_replace(m, id=m.id.removeprefix("models/"))
            if not deny_filter.is_allowed(m.id, provider=prov_name):
                continue
            _add_meta(m, prov_name)

    # Ensure canonical fallback models exist even if cache file is empty in offline/test environments
    _fallback_seeds = [
        ModelMetadata(
            id="liquid/lfm-3-1.7b:free",
            name="Liquid LFM 3 1.7B:free",
            context_length=262144,
            prompt_price_per_m=0.0,
            completion_price_per_m=0.0,
            supports_tools=True,
            is_zdr_compliant=False,
        ),
        ModelMetadata(
            id="google/gemma-4-31b-it:free",
            name="Gemma 4 31B IT:free",
            context_length=131072,
            prompt_price_per_m=0.0,
            completion_price_per_m=0.0,
            supports_tools=True,
            is_zdr_compliant=False,
        ),
        ModelMetadata(
            id="deepseek/deepseek-r1",
            name="DeepSeek R1",
            context_length=131072,
            prompt_price_per_m=0.70,
            completion_price_per_m=2.50,
            supports_tools=True,
            is_zdr_compliant=True,
        ),
        ModelMetadata(
            id="meta-llama/llama-3.1-8b-instruct",
            name="Llama 3.1 8B Instruct",
            context_length=131072,
            prompt_price_per_m=0.05,
            completion_price_per_m=0.08,
            supports_tools=True,
            is_zdr_compliant=True,
        ),
        ModelMetadata(
            id="google/gemini-2.5-flash",
            name="Gemini 2.5 Flash",
            context_length=1048576,
            prompt_price_per_m=0.30,
            completion_price_per_m=2.50,
            supports_tools=True,
            is_zdr_compliant=True,
        ),
        ModelMetadata(
            id="qwen/qwen3-coder",
            name="Qwen 3 Coder",
            context_length=131072,
            prompt_price_per_m=0.30,
            completion_price_per_m=1.00,
            supports_tools=True,
            is_zdr_compliant=True,
        ),
        ModelMetadata(
            id="anthropic/claude-3.7-sonnet",
            name="Claude 3.7 Sonnet",
            context_length=200000,
            prompt_price_per_m=3.00,
            completion_price_per_m=15.00,
            supports_tools=True,
            is_zdr_compliant=True,
        ),
    ]
    has_live_or_free = any(k.startswith("openrouter-free:") for k in entries_by_key)
    has_live_or_paid = any(k.startswith("openrouter:") for k in entries_by_key)
    for seed in _fallback_seeds:
        target_p = "openrouter-free" if seed.is_free else "openrouter"
        if target_p == "openrouter-free" and has_live_or_free:
            continue
        if target_p == "openrouter" and has_live_or_paid:
            continue
        if target_p in norm_providers and f"{target_p}:{seed.id}" not in entries_by_key:
            _add_meta(seed, target_p)

    if "nvidia" in norm_providers:
        nv_seed = ModelMetadata(
            id="nvidia/nemotron-3.5-lightning-30b-a3b",
            name="Nemotron 3.5 Lightning 30B (NIM)",
            context_length=131072,
            prompt_price_per_m=0.0,
            completion_price_per_m=0.0,
            supports_tools=True,
            is_zdr_compliant=True,
        )
        if f"nvidia:{nv_seed.id}" not in entries_by_key:
            entries_by_key[f"nvidia:{nv_seed.id}"] = {
                "id": nv_seed.id,
                "name": nv_seed.name,
                "provider": "nvidia",
                "is_free": True,
                "context_length": 131072,
                "pricing": {"prompt_per_m": 0.0, "completion_per_m": 0.0},
                "supports_tools": True,
                "is_zdr_compliant": True,
            }

    # Seed configured Ollama models so a local endpoint stays visible in the
    # catalog even when it is offline and its /models fetch returns nothing.
    if "ollama" in norm_providers:
        ollama_cfg = providers_cfg.get("ollama") if isinstance(providers_cfg, dict) else None
        ollama_models = (ollama_cfg.get("models") if isinstance(ollama_cfg, dict) else None) or {}
        seed_ids = [s for s in ollama_models.values() if isinstance(s, str) and s.strip()]
        if not seed_ids:
            seed_ids = ["Bielik-4.5B-v3.0-Instruct.Q4_K_M"]
        for slug in dict.fromkeys(seed_ids):
            if f"ollama:{slug}" not in entries_by_key:
                _add_meta(
                    ModelMetadata(
                        id=slug,
                        name="",
                        context_length=0,
                        prompt_price_per_m=0.0,
                        completion_price_per_m=0.0,
                        supports_tools=True,
                        is_zdr_compliant=True,
                    ),
                    "ollama",
                )

    # Seed configured Google AI Studio profile models — same reasoning as
    # the Ollama seed: the provider stays visible in offline/test
    # environments where its /models fetch returns nothing.
    if "google" in norm_providers:
        g_cfg = providers_cfg.get("google") if isinstance(providers_cfg, dict) else None
        g_models = (g_cfg.get("models") if isinstance(g_cfg, dict) else None) or {}
        g_caps = (g_cfg.get("capabilities") if isinstance(g_cfg, dict) else None) or {}
        seed_ids = [s for s in g_models.values() if isinstance(s, str) and s.strip()]
        for slug in dict.fromkeys(seed_ids):
            if f"google:{slug}" not in entries_by_key:
                caps = g_caps.get(slug) or {}
                _add_meta(
                    ModelMetadata(
                        id=slug,
                        name="",
                        context_length=int(caps.get("context_length") or 0),
                        prompt_price_per_m=0.0,
                        completion_price_per_m=0.0,
                        supports_tools=caps.get("supports_tools", True),
                        is_zdr_compliant=True,
                    ),
                    "google",
                )

    # Sort: curated/known models & free models first, then alphabetical by name
    def _sort_key(entry: Dict[str, Any]) -> Any:
        slug = entry["id"]
        is_curated = 0 if slug in _KNOWN_DISPLAY_NAMES else 1
        is_free_rank = 0 if entry["is_free"] else 1
        return (is_curated, is_free_rank, entry["name"].lower())

    sorted_models = sorted(entries_by_key.values(), key=_sort_key)

    _CONSOLIDATED_MEM_CACHE["timestamp"] = now
    _CONSOLIDATED_MEM_CACHE["cache_mtime"] = mtime
    _CONSOLIDATED_MEM_CACHE["cache_path"] = cache_path_str
    _CONSOLIDATED_MEM_CACHE["providers"] = norm_providers
    _CONSOLIDATED_MEM_CACHE["models"] = sorted_models
    return list(sorted_models)


# Tier-0 ($0 budget) multi-provider cascade chain
# Ordered by capability & speed:
# 1. NVIDIA NIM (Reasoning / Nemotron / Llama-3.1 on fast inference)
# 2. OpenRouter free-tier reasoning / coding
# 3. Google AI Studio / Gemini free-tier
FREE_TIER_FAILOVER_CHAIN: Tuple[Dict[str, str], ...] = (
    {"provider": "nvidia", "model": "nvidia/nemotron-3.5-super-vl-120b-a12b"},
    {"provider": "nvidia", "model": "nvidia/nemotron-3.5-lightning-30b-a3b"},
    {"provider": "openrouter-free", "model": "nvidia/nemotron-3-ultra-550b-a55b:free"},
    {"provider": "openrouter-free", "model": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"},
    {"provider": "openrouter-free", "model": "nvidia/nemotron-3.5-lightning:free"},
    {"provider": "openrouter-free", "model": "openrouter/free"},
)


def get_free_tier_failover_candidates(
    current_model: str = "",
    attempted_models: Optional[Sequence[str]] = None,
) -> List[Dict[str, str]]:
    """Return an ordered list of remaining free-tier failover provider/model pairs.

    Filters out already attempted models to prevent looping upon HTTP 429 rate limits.
    """
    attempted_set = {str(m).strip().lower() for m in (attempted_models or []) if m}
    if current_model:
        attempted_set.add(str(current_model).strip().lower())

    candidates: List[Dict[str, str]] = []
    for entry in FREE_TIER_FAILOVER_CHAIN:
        cand_model = entry["model"].strip().lower()
        if cand_model not in attempted_set:
            candidates.append(dict(entry))
            attempted_set.add(cand_model)
    return candidates


def _call_maybe_with_incident_sink(
    fn: Callable[..., Any],
    sink: Optional[Callable[[Dict[str, Any]], None]],
    **kwargs: Any,
) -> Any:
    """Call ``fn`` forwarding ``incident_sink=sink`` only when non-None and the
    callee's signature accepts it — mocks and legacy adapters never see the
    kwarg."""
    if sink is not None:
        try:
            params = inspect.signature(fn).parameters
            accepts = "incident_sink" in params or any(
                p.kind == p.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts = False
        if accepts:
            return fn(incident_sink=sink, **kwargs)
    return fn(**kwargs)


def _compose_incident_sink(
    incident_sink: Optional[Callable[[Dict[str, Any]], None]],
    incident_log_path: Optional[Path | str],
) -> Optional[Callable[[Dict[str, Any]], None]]:
    """Combine an in-memory sink with a JSONL file sink. Each sub-sink is
    invoked through ``emit_incident_safe`` so observability can never abort a
    catalog sync."""
    sinks: List[Callable[[Dict[str, Any]], None]] = []
    if callable(incident_sink):
        sinks.append(incident_sink)
    if incident_log_path is not None:
        sinks.append(lambda record: append_incident_record(record, path=incident_log_path))
    if not sinks:
        return None

    def _dispatch(record: Dict[str, Any]) -> None:
        for sink in sinks:
            emit_incident_safe(sink, record)

    return _dispatch


def _emit_skipped_incident(
    sink: Optional[Callable[[Dict[str, Any]], None]],
    provider_name: str,
    provider: Any,
    exc: BaseException,
) -> None:
    """Emit a local pre-network ``catalog_skipped_unconfigured`` record.

    Observability must never mask or replace the original provider failure:
    any record-building error is swallowed here and ``exc`` still propagates.
    """
    if sink is None:
        return
    try:
        url = str(getattr(provider, "base_url", "") or "")
        record = build_incident_record(
            provider=provider_name,
            operation="catalog_skipped_unconfigured",
            method="GET",
            url=url,
            exception=exc,
        )
    except Exception:
        return
    emit_incident_safe(sink, record)


def sync_provider_catalogs(
    registry: ProviderRegistry,
    provider_names: Sequence[str],
    cache_file: Optional[Path | str] = None,
    timeout: float = 10.0,
    provider_configs: Optional[Dict[str, Dict[str, Any]]] = None,
    incident_log_path: Optional[Path | str] = None,
    incident_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Live-sync provider catalogs into the shared cache, isolated per provider.

    Attempts a live ``fetch_from_provider`` for each named provider (never
    ``load`` — a sync job must hit the wire) and writes successful results into
    the shared cache file under the provider's ``cache_key`` using the exact
    ``_write_cache_entry`` format, so pricing consumers keep working unchanged.

    Failure isolation: an exception in one provider never aborts the others.
    An empty live response is reported as an error and never written — wiping
    the shared cache with an empty catalog would destroy the last-known-good
    pricing data other consumers rely on, so the stale cache is preserved.
    ``fetched_at`` is 0.0 on any error path (nothing was fetched).

    ``incident_sink``/``incident_log_path`` (plan 060) record redacted
    wire-shape evidence per provider attempt without changing the return
    schema; ``catalog_skipped_unconfigured`` is emitted when a provider
    fails locally before any network call.
    """
    resolved_cache = Path(cache_file) if cache_file else catalog_cache_file()
    sink = _compose_incident_sink(incident_sink, incident_log_path)
    results: Dict[str, Dict[str, Any]] = {}

    for raw_name in provider_names:
        name = str(raw_name).strip()
        if not name:
            continue
        status = "error"
        model_count = 0
        error: Optional[str] = None
        fetched_at = 0.0
        reached_fetch = False
        provider: Any = None
        try:
            pcfg = (provider_configs or {}).get(name)
            provider = registry.get(name, pcfg if isinstance(pcfg, dict) else None)
            catalog = ModelCatalog(provider=provider, cache_file=resolved_cache)
            reached_fetch = True
            fetched = _call_maybe_with_incident_sink(
                catalog.fetch_from_provider, sink, timeout=timeout
            )
            if not fetched:
                error = "provider returned empty catalog; stale cache preserved"
            else:
                models = {m.id: m for m in fetched}
                catalog._write_cache_entry(models)
                status = "ok"
                model_count = len(models)
                fetched_at = time.time()
        except Exception as exc:
            if not reached_fetch:
                _emit_skipped_incident(sink, name, provider, exc)
            # Typed evidence only: exception free-text can embed request URLs
            # carrying query secrets (e.g. ``?key=`` credentials), and masking
            # does not sever that flow — the class name and numeric codes do.
            error = exception_evidence(exc)
        results[name] = {
            "status": status,
            "model_count": model_count,
            "error": error,
            "fetched_at": fetched_at,
        }
    return results


def compute_config_drift(
    config_providers: Dict[str, Any],
    catalogs: Dict[str, Dict[str, ModelMetadata]],
) -> List[Dict[str, Any]]:
    """Compare configured model ids against live catalogs. Pure: no I/O, no clock.

    Collects every configured model id from ``models.*`` values (slot named by
    the mapping key) and ``model_fallbacks`` (slot ``fallback:<key>`` for the
    dict form, ``fallback`` for a bare list). Emits one record per configured
    id: ``{provider, model_id, slot, present_in_catalog}``.

    ``present_in_catalog`` is ``None`` when the provider has no usable catalog
    data (absent key or empty catalog — a zero-model catalog cannot confirm
    anything, and sync never writes empty ones), ``True``/``False`` otherwise.
    Matching is case-insensitive and ignores a leading ``models/`` prefix.
    Records dedupe on ``(provider, slot, normalized model_id)`` — the same id
    listed twice in one slot collapses, while the same id in distinct slots
    stays distinct so the slot-level report remains actionable.
    """

    def _norm(mid: str) -> str:
        return mid.strip().lower().removeprefix("models/")

    records: List[Dict[str, Any]] = []
    seen: set[Tuple[str, str, str]] = set()

    for provider_name in sorted(k for k in config_providers.keys() if isinstance(k, str)):
        pcfg = config_providers.get(provider_name)
        if not isinstance(pcfg, dict):
            continue

        configured: List[Tuple[str, str]] = []
        models_cfg = pcfg.get("models")
        if isinstance(models_cfg, dict):
            for slot, mid in models_cfg.items():
                if isinstance(mid, str) and mid.strip():
                    configured.append((str(slot), mid.strip()))
        elif isinstance(models_cfg, (list, tuple)):
            for mid in models_cfg:
                if isinstance(mid, str) and mid.strip():
                    configured.append(("models", mid.strip()))

        fallbacks = pcfg.get("model_fallbacks")
        if isinstance(fallbacks, dict):
            for slot, fb in fallbacks.items():
                if isinstance(fb, str):
                    fb_ids: List[Any] = [fb]
                elif isinstance(fb, (list, tuple)):
                    fb_ids = list(fb)
                else:
                    fb_ids = []
                for mid in fb_ids:
                    if isinstance(mid, str) and mid.strip():
                        configured.append((f"fallback:{slot}", mid.strip()))
        elif isinstance(fallbacks, (list, tuple)):
            for mid in fallbacks:
                if isinstance(mid, str) and mid.strip():
                    configured.append(("fallback", mid.strip()))
        elif isinstance(fallbacks, str) and fallbacks.strip():
            configured.append(("fallback", fallbacks.strip()))

        catalog = catalogs.get(provider_name)
        has_data = bool(catalog)
        norm_index = (
            {_norm(k) for k in catalog if isinstance(k, str)}
            if isinstance(catalog, dict)
            else set()
        )

        for slot, mid in configured:
            dedupe_key = (provider_name, slot, _norm(mid))
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            present: Optional[bool] = None
            if has_data:
                present = _norm(mid) in norm_index
            records.append(
                {
                    "provider": provider_name,
                    "model_id": mid,
                    "slot": slot,
                    "present_in_catalog": present,
                }
            )
    return records
