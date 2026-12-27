# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""
BoteX Provider Rate Limiter
===========================
Asynchronous per-provider token-bucket throttling for the cloud task queue.

Each provider configured in the ``rate_limits`` config section gets up to
two token buckets -- a request bucket (RPM) and a token bucket (TPM).
Queue workers ``acquire`` request capacity BEFORE taking an engine
concurrency slot, so a task parked on a provider cooldown never starves
other providers' queue slots.

Reserve-and-wait scheduling: ``acquire`` books its tokens immediately
(allowing the bucket to run a bounded deficit) and sleeps for the debt
payoff. Consecutive waiters therefore reserve consecutive slices of
future capacity, which yields deterministic FIFO ordering without locks --
every critical section below is synchronous code, hence atomic under
asyncio cooperative scheduling.

A provider-side 429 opens a cooldown window (``report_limited``): the
server-provided ``Retry-After`` hint wins over the configured
``cooldown_s`` fallback, and subsequent ``acquire`` calls sleep the
window out instead of stampeding the same upstream limit.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

try:
    from botex.server.config import load_config
except (ImportError, ValueError):
    from config import load_config


def _norm_name(provider: Any) -> str:
    """Normalize a provider name for bucket lookup (lowercased slug)."""
    return str(provider or "").strip().lower()


def _num(value: Any) -> Optional[float]:
    """Coerce a JSON scalar to float; bools and junk degrade to None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _pos(value: Any, default: float = 0.0) -> float:
    """Non-negative float coercion with a fallback for missing/junk input."""
    parsed = _num(value)
    if parsed is None or parsed < 0.0:
        return default
    return parsed


def _parse_reset_s(value: Any) -> Optional[float]:
    """Parse a reset-duration header ("1.5s", "250ms", or a bare number) to seconds.

    Bare numbers are durations in seconds — except OpenRouter-style Unix
    epoch timestamps, which are converted to a delta from now (ms above
    1e12, seconds above 1e9).
    """
    if isinstance(value, str):
        s = value.strip().lower()
        if s.endswith("ms"):
            n = _num(s[:-2])
            return n / 1000.0 if n is not None else None
        if s.endswith("s"):
            return _num(s[:-1])
    n = _num(value)
    if n is None:
        return None
    if n > 1e12:  # epoch ms
        return max(0.0, n / 1000.0 - time.time())
    if n > 1e9:  # epoch s
        return max(0.0, n - time.time())
    return n


# -- observed per-(provider, model) guards -----------------------------------
# Learned from real provider rejections (plan 001 WS2/WS3-min): token
# ceilings parsed out of 413/429 bodies, daily-quota reset times, sliding
# cooldowns and content-filter 403 prompt-size thresholds. Persisted in the
# same state file as provider cooldowns so deploys do not re-learn them.

_MODEL_GUARD_TTL_S = 7 * 24 * 3600.0
_DAILY_QUOTA_MIN_S = 900.0
_MODEL_NOT_FOUND_TTL_S = 86400.0
_SCHEMA_REJECTED_TTL_S = 600.0
_LIMIT_NUM_RE = re.compile(r"\blimit\s*[:=]?\s*([\d,]+)", re.I)
_REQUESTED_NUM_RE = re.compile(r"\brequested\s*[:=]?\s*([\d,]+)", re.I)
_RETRY_KEYWORD_RE = re.compile(r"retry|try again|wait|reset|available", re.I)
_DELAY_PART_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(milliseconds?|msecs?|ms|seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)",
    re.I,
)
_DELAY_UNIT_S = {
    "ms": 0.001,
    "msec": 0.001,
    "msecs": 0.001,
    "millisecond": 0.001,
    "milliseconds": 0.001,
    "s": 1.0,
    "sec": 1.0,
    "secs": 1.0,
    "second": 1.0,
    "seconds": 1.0,
    "m": 60.0,
    "min": 60.0,
    "mins": 60.0,
    "minute": 60.0,
    "minutes": 60.0,
    "h": 3600.0,
    "hr": 3600.0,
    "hrs": 3600.0,
    "hour": 3600.0,
    "hours": 3600.0,
}


def _parse_token_ceiling(text: str) -> Optional[int]:
    """Parse a provider token ceiling out of an error body.

    Groq-style rejections carry ``Limit 8000, Requested 8493`` next to a
    ``per minute``/``TPM``/``ITPM`` marker. Both numbers must be present so
    an unrelated "limit" word can never fabricate a ceiling.
    """
    low = str(text or "").lower()
    if not low or ("per minute" not in low and "tpm" not in low and "itpm" not in low):
        return None
    lm = _LIMIT_NUM_RE.search(low)
    if not lm or not _REQUESTED_NUM_RE.search(low):
        return None
    try:
        return int(float(lm.group(1).replace(",", "")))
    except ValueError:
        return None


def _parse_retry_delay_s(text: str) -> Optional[float]:
    """Parse a retry delay ("retry in 18h5m32s", "try again in 12.4s") to
    seconds. Sums every <num><unit> pair inside the keyword window so
    compound durations work; returns None when nothing parses."""
    low = str(text or "").lower()
    m = _RETRY_KEYWORD_RE.search(low)
    if not m:
        return None
    window = low[m.start() : m.start() + 120]
    total = 0.0
    found = False
    for num_s, unit in _DELAY_PART_RE.findall(window):
        mult = _DELAY_UNIT_S.get(unit.lower())
        if mult is None:
            continue
        try:
            total += float(num_s) * mult
            found = True
        except ValueError:
            continue
    return total if found else None


def _is_content_filter_denial(text: str) -> bool:
    low = str(text or "").lower()
    return "content filter" in low or "content_filter" in low


def _model_family_prefix(model: str) -> str:
    """Provider-family prefix for sibling guards: text up to the first
    digit (``nvidia/nemotron-3.5-lightning:free`` -> ``nvidia/nemotron``)."""
    low = str(model or "").strip().lower()
    prefix = re.split(r"\d", low, maxsplit=1)[0]
    return prefix.rstrip("-/:._") or low


def _next_utc_midnight(now: float) -> float:
    return float(int(now // 86400) * 86400 + 86400)


class TokenBucket:
    """One async token bucket with reserve-and-wait FIFO scheduling.

    ``capacity`` is the burst ceiling and ``rate_per_s`` the steady-state
    refill. The balance may go negative while waiters are queued -- the
    deficit is already-booked capacity being refilled. A bucket with
    ``rate_per_s <= 0`` never refills; it admits requests while the
    balance lasts and then stops waiting entirely (degenerate config --
    throttling disabled).
    """

    __slots__ = ("_capacity", "_rate", "_tokens", "_updated", "_clock", "_sleep")

    def __init__(
        self,
        capacity: float,
        rate_per_s: float,
        *,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], Any]] = None,
    ) -> None:
        self._capacity = max(0.0, float(capacity))
        self._rate = max(0.0, float(rate_per_s))
        self._clock = clock or time.monotonic
        self._sleep = sleep or asyncio.sleep
        self._tokens = self._capacity
        self._updated = self._clock()

    @property
    def capacity(self) -> float:
        return self._capacity

    @property
    def rate(self) -> float:
        return self._rate

    def _refill(self) -> None:
        now = self._clock()
        elapsed = now - self._updated
        if elapsed > 0.0:
            self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
            self._updated = now

    @property
    def available(self) -> float:
        """Projected balance right now (negative while debt is queued)."""
        now = self._clock()
        projected = self._tokens + max(0.0, now - self._updated) * self._rate
        return min(self._capacity, projected)

    def wait_for(self, amount: float = 1.0) -> float:
        """Estimated seconds until ``amount`` tokens are available."""
        if self._rate <= 0.0:
            return 0.0
        return max(0.0, (float(amount) - self.available) / self._rate)

    def charge(self, amount: float) -> None:
        """Deduct tokens synchronously (post-hoc usage accounting).

        May push the bucket into debt -- later ``acquire`` calls wait the
        deficit off. Contains no await, so it stays atomic for asyncio
        callers between their own awaits.
        """
        self._refill()
        self._tokens -= max(0.0, float(amount))

    def refund(self, amount: float) -> None:
        self._refill()
        self._tokens = min(self._capacity, self._tokens + max(0.0, float(amount)))

    async def acquire(self, amount: float = 1.0) -> float:
        """Book ``amount`` tokens, sleeping off the deficit. Returns wait seconds."""
        amount = float(amount)
        if amount <= 0.0:
            return 0.0
        start = self._clock()
        # Synchronous critical section -- atomic under cooperative asyncio.
        self._refill()
        self._tokens -= amount
        deficit = -self._tokens if self._tokens < 0.0 else 0.0
        wait_s = deficit / self._rate if self._rate > 0.0 else 0.0
        if wait_s > 0.0:
            try:
                await self._sleep(wait_s)
            except asyncio.CancelledError:
                # The reservation never reached the wire -- refund it so a
                # cancelled waiter does not burn provider budget.
                self._refill()
                self._tokens = min(self._capacity, self._tokens + amount)
                raise
        return self._clock() - start


@dataclass(frozen=True)
class ProviderLimit:
    """Normalized per-provider throttle limits from the ``rate_limits`` section."""

    rpm: float = 0.0
    tpm: float = 0.0
    burst_multiplier: float = 1.0
    cooldown_s: float = 0.0


def parse_rate_limits(raw: Any) -> Dict[str, ProviderLimit]:
    """Normalize the ``rate_limits`` config section into ProviderLimit entries."""
    limits: Dict[str, ProviderLimit] = {}
    if not isinstance(raw, dict):
        return limits
    for name, entry in raw.items():
        pname = _norm_name(name)
        if not pname or not isinstance(entry, dict):
            continue
        limits[pname] = ProviderLimit(
            rpm=_pos(entry.get("rpm")),
            tpm=_pos(entry.get("tpm")),
            burst_multiplier=_pos(entry.get("burst_multiplier"), 1.0),
            cooldown_s=_pos(entry.get("cooldown_s")),
        )
    return limits


_admission_acquired_provider: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "_botex_rl_admission_provider", default=None
)


def mark_admission_acquired(provider: str) -> None:
    """Record that the queue admission gate already acquired 1 RPM slot for ``provider``."""
    name = _norm_name(provider)
    _admission_acquired_provider.set(name or None)


def consume_admission_acquired(provider: str) -> bool:
    """Consume a prior queue-admission slot if it matches ``provider`` (one-shot)."""
    name = _norm_name(provider)
    if name and _admission_acquired_provider.get() == name:
        _admission_acquired_provider.set(None)
        return True
    return False


class ProviderRateLimiter:
    """Async per-provider token-bucket limiter with post-429 cooldowns.

    Built from the ``rate_limits`` config section::

        {"<provider>": {"rpm": 20, "tpm": 100000,
                        "burst_multiplier": 1.2, "cooldown_s": 60.0}}

    ``rpm`` / ``tpm`` set each bucket's refill rate (per minute); bucket
    capacity is the limit scaled by ``burst_multiplier``. Providers with
    no entry are unthrottled; providers with an entry but no ``rpm`` are
    request-unlimited and may still carry a ``tpm`` token budget.
    """

    def __init__(
        self,
        limits: Optional[Dict[str, Any]] = None,
        *,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], Any]] = None,
        state_path: Optional[Path] = None,
    ) -> None:
        self._clock = clock or time.monotonic
        self._sleep = sleep or asyncio.sleep
        self._limits = parse_rate_limits(limits)
        self._req_buckets: Dict[str, TokenBucket] = {}
        self._tok_buckets: Dict[str, TokenBucket] = {}
        self._cooldown_until: Dict[str, float] = {}
        self._requests_consumed: Dict[str, int] = {}
        self._tokens_consumed: Dict[str, int] = {}
        self._tokens_reserved: Dict[str, int] = {}
        self._cooldown_hits: Dict[str, int] = {}
        self._last_429_at: Dict[str, float] = {}
        self._throttle_wait_ms: Dict[str, float] = {}
        # Provider-reported quota headers (x-ratelimit-*), telemetry only:
        # FIREWALL — these values never feed acquire()/charge()/
        # record_tokens()/cooldown/report_limited(); local buckets keep
        # gating. Missing or non-numeric headers are treated as absent.
        self._reported: Dict[str, Dict[str, Any]] = {}
        self._model_guards: Dict[str, Dict[str, Any]] = {}
        self._state_path = state_path
        self._restore_cooldowns()

    @classmethod
    def from_config(cls, cfg: Optional[Dict[str, Any]] = None) -> "ProviderRateLimiter":
        """Build a limiter from a merged config dict (defaults to load_config())."""
        merged = cfg if cfg is not None else load_config()
        section = (merged or {}).get("rate_limits")
        return cls(
            section if isinstance(section, dict) else None,
            state_path=default_state_path(),
        )

    # -- cooldown persistence ------------------------------------------------
    # Cooldowns survive process restarts: a server restart must not stampede
    # a provider that already sent a 429. Persisted as wall-clock epochs
    # (clock() is monotonic and meaningless across processes); restored
    # synchronously at construction so the very first acquire() sees them.
    # Cumulative 429 hit counts and last-seen timestamps persist alongside.

    def _restore_cooldowns(self) -> None:
        if self._state_path is None:
            return
        try:
            raw = json.loads(Path(self._state_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        entries = raw.get("cooldowns")
        if isinstance(entries, dict):
            now_wall = time.time()
            for name, until_wall in entries.items():
                name_n = _norm_name(name)
                if name_n not in self._limits or not _num(until_wall):
                    continue
                remaining = float(until_wall) - now_wall
                if remaining > 0.0:
                    self._cooldown_until[name_n] = self._clock() + remaining
        hits = raw.get("cooldown_hits")
        if isinstance(hits, dict):
            for name, count in hits.items():
                name_n = _norm_name(name)
                n = _num(count)
                if name_n in self._limits and n is not None and n > 0.0:
                    self._cooldown_hits[name_n] = int(n)
        stamps = raw.get("last_429_at")
        if isinstance(stamps, dict):
            for name, ts in stamps.items():
                name_n = _norm_name(name)
                t = _num(ts)
                if name_n in self._limits and t is not None and t > 0.0:
                    self._last_429_at[name_n] = t
        guards = raw.get("model_guards")
        if isinstance(guards, dict):
            for key, rec in guards.items():
                if not isinstance(key, str) or not isinstance(rec, dict):
                    continue
                clean: Dict[str, Any] = {}
                for field in self._GUARD_NUMERIC_FIELDS:
                    v = _num(rec.get(field))
                    if v is not None:
                        clean[field] = v
                if clean:
                    self._model_guards[key] = clean

    def _persist_cooldowns(self) -> None:
        if self._state_path is None:
            return
        now_wall = time.time()
        now_mono = self._clock()
        entries = {
            name: round(now_wall + (until - now_mono), 3)
            for name, until in self._cooldown_until.items()
            if until > now_mono
        }
        path = Path(self._state_path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "cooldowns": entries,
                        "cooldown_hits": self._cooldown_hits,
                        "last_429_at": self._last_429_at,
                        "model_guards": self._model_guards,
                    }
                ),
                encoding="utf-8",
            )
            os.replace(tmp, path)
        except OSError:
            pass

    # -- internals -----------------------------------------------------------

    def _req_bucket(self, name: str) -> Optional[TokenBucket]:
        bucket = self._req_buckets.get(name)
        if bucket is None:
            lim = self._limits.get(name)
            if lim is None or lim.rpm <= 0.0:
                return None
            bucket = TokenBucket(
                capacity=lim.rpm * lim.burst_multiplier,
                rate_per_s=lim.rpm / 60.0,
                clock=self._clock,
                sleep=self._sleep,
            )
            self._req_buckets[name] = bucket
        return bucket

    def _tok_bucket(self, name: str) -> Optional[TokenBucket]:
        bucket = self._tok_buckets.get(name)
        if bucket is None:
            lim = self._limits.get(name)
            if lim is None or lim.tpm <= 0.0:
                return None
            bucket = TokenBucket(
                capacity=lim.tpm * lim.burst_multiplier,
                rate_per_s=lim.tpm / 60.0,
                clock=self._clock,
                sleep=self._sleep,
            )
            self._tok_buckets[name] = bucket
        return bucket

    # -- public API ----------------------------------------------------------

    def providers(self) -> List[str]:
        """Names of providers with configured limits."""
        return sorted(self._limits.keys())

    def is_throttled(self, provider: str) -> bool:
        """True when the provider has a configured limit entry."""
        return _norm_name(provider) in self._limits

    def cooldown_remaining(self, provider: str) -> float:
        """Seconds left in the provider's post-429 cooldown window."""
        return max(0.0, self._cooldown_until.get(_norm_name(provider), 0.0) - self._clock())

    def wait_estimate(self, provider: str) -> float:
        """Approximate seconds until the next request may start on this provider."""
        name = _norm_name(provider)
        if not name or name not in self._limits:
            return 0.0
        wait = self.cooldown_remaining(name)
        bucket = self._req_buckets.get(name)
        if bucket is not None:
            wait = max(wait, bucket.wait_for(1.0))
        return wait

    async def acquire(
        self, provider: str = "", *, requests: float = 1.0, est_tokens: float = 0.0
    ) -> float:
        """Wait until the provider's budget permits a request.

        Charges ``requests`` (>=1) against the RPM bucket and
        ``est_tokens`` against the TPM bucket when the caller knows its
        request size. Returns total seconds waited -- 0.0 when the
        provider is not throttled.
        """
        name = _norm_name(provider)
        if not name or name not in self._limits:
            return 0.0
        waited = 0.0
        remaining = self.cooldown_remaining(name)
        if remaining > 0.0:
            await self._sleep(remaining)
            waited += remaining
        bucket = self._req_bucket(name)
        if bucket is not None:
            waited += await bucket.acquire(max(1.0, _pos(requests, 1.0)))
        est = _pos(est_tokens)
        bucket = self._tok_bucket(name)
        if bucket is not None and est > 0.0:
            effective_est = min(est, bucket.capacity)
            if effective_est > 0.0:
                waited += await bucket.acquire(effective_est)
                self._tokens_reserved[name] = self._tokens_reserved.get(name, 0) + int(
                    effective_est
                )
        self._requests_consumed[name] = self._requests_consumed.get(name, 0) + 1
        self._throttle_wait_ms[name] = self._throttle_wait_ms.get(name, 0.0) + waited * 1000.0
        return waited

    def report_limited(self, provider: str, retry_after_s: Optional[float] = None) -> float:
        """Register an upstream 429 and open a provider-wide cooldown.

        The server-provided ``retry_after_s`` hint wins over the
        configured ``cooldown_s`` fallback. Cooldowns are monotonic -- a
        later, shorter hint cannot shrink an open window. Returns the
        cooldown applied (0.0 when the provider is not throttled).
        """
        name = _norm_name(provider)
        lim = self._limits.get(name) if name else None
        if lim is None:
            return 0.0
        self._cooldown_hits[name] = self._cooldown_hits.get(name, 0) + 1
        self._last_429_at[name] = time.time()
        wait = _pos(retry_after_s) if _num(retry_after_s) is not None else lim.cooldown_s
        if wait > 0.0:
            until = self._clock() + wait
            if until > self._cooldown_until.get(name, 0.0):
                self._cooldown_until[name] = until
        self._persist_cooldowns()
        return wait

    def refund_reserved(self, provider: str, reserved_tokens: float) -> None:
        reserved = _pos(reserved_tokens)
        if reserved <= 0.0:
            return
        name = _norm_name(provider)
        bucket = self._tok_bucket(name)
        if bucket is not None and bucket.capacity > 0.0:
            bucket.refund(min(reserved, bucket.capacity))

    def record_tokens(self, provider: str, tokens: float, *, reserved_tokens: float = 0.0) -> None:
        """Retroactively charge measured token usage to the provider's TPM bucket."""
        amount = _pos(tokens)
        if amount <= 0.0:
            return
        name = _norm_name(provider)
        self._tokens_consumed[name] = self._tokens_consumed.get(name, 0) + int(amount)
        bucket = self._tok_bucket(name)
        if bucket is not None:
            reserved = min(_pos(reserved_tokens), bucket.capacity) if bucket.capacity > 0.0 else 0.0
            delta = amount - reserved
            if delta > 0.0:
                bucket.charge(delta)
            elif delta < 0.0:
                bucket.refund(-delta)

    def record_usage(self, provider: str, usage: Any, *, reserved_tokens: float = 0.0) -> int:
        """Extract total tokens from a response ``usage`` object/dict and charge TPM."""
        if usage is None:
            return 0

        def _get_field(key: str) -> Any:
            if isinstance(usage, dict):
                return usage.get(key)
            return getattr(usage, key, None)

        total = _pos(_get_field("total_tokens"))
        if total <= 0.0:
            total = _pos(_get_field("prompt_tokens")) + _pos(_get_field("completion_tokens"))
        if total <= 0.0:
            return 0
        self.record_tokens(provider, total, reserved_tokens=reserved_tokens)
        return int(total)

    # -- observed per-(provider, model) guards --------------------------------
    # Guard timestamps are wall-clock epochs (like _last_429_at) so the
    # state file survives restarts; unlike bucket cooldowns they are keyed
    # per model and carry learned ceilings, not just open windows.

    _GUARD_NUMERIC_FIELDS = (
        "tpm_ceiling",
        "cf_min_tokens",
        "quota_reset_at",
        "cooldown_until",
        "model_not_found_until",
        "schema_rejected_until",
        "updated_at",
    )

    @staticmethod
    def _guard_key(provider: Any, model: Any) -> str:
        return f"{_norm_name(provider)}|{str(model or '').strip().lower()}"

    def _live_guard(self, key: str) -> Optional[Dict[str, Any]]:
        rec = self._model_guards.get(key)
        if not isinstance(rec, dict):
            return None
        updated = _num(rec.get("updated_at")) or 0.0
        if time.time() - updated > _MODEL_GUARD_TTL_S:
            return None
        return rec

    def preflight_skip(self, provider: Any, model: Any, est_tokens: float = 0.0) -> Optional[str]:
        """Return a skip reason when the candidate is known-unviable for
        this request size, else None. Reasons: ``quota-reset``,
        ``cooldown``, ``model-not-found``, ``schema-rejected``,
        ``budget``, ``content-filter``."""
        prov = _norm_name(provider)
        mdl = str(model or "").strip().lower()
        if not prov or not mdl:
            return None
        now = time.time()
        est = _pos(est_tokens)

        exact = self._live_guard(self._guard_key(prov, mdl))
        if exact is not None:
            quota_reset = _num(exact.get("quota_reset_at")) or 0.0
            if quota_reset > now:
                return "quota-reset"
            cooldown_until = _num(exact.get("cooldown_until")) or 0.0
            if cooldown_until > now:
                return "cooldown"
            not_found = _num(exact.get("model_not_found_until")) or 0.0
            if not_found > now:
                return "model-not-found"
            schema_rejected = _num(exact.get("schema_rejected_until")) or 0.0
            if schema_rejected > now:
                return "schema-rejected"

        ceiling: Optional[float] = None
        lim = self._limits.get(prov)
        if lim is not None and lim.tpm > 0.0:
            ceiling = lim.tpm
        if exact is not None:
            obs = _num(exact.get("tpm_ceiling"))
            if obs is not None and obs > 0.0 and (ceiling is None or obs < ceiling):
                ceiling = obs
        if ceiling is not None and est > ceiling:
            return "budget"

        for key in (
            self._guard_key(prov, mdl),
            f"{prov}|fam:{_model_family_prefix(mdl)}",
        ):
            rec = self._live_guard(key)
            if rec is None:
                continue
            cf_min = _num(rec.get("cf_min_tokens"))
            if cf_min is not None and cf_min > 0.0 and est >= cf_min:
                return "content-filter"
        return None

    def observe_error(
        self,
        provider: Any,
        model: Any,
        error_text: Any,
        *,
        est_tokens: float = 0.0,
        failure_kind: str = "",
        status_code: Optional[int] = None,
    ) -> None:
        """Learn from a provider rejection so later candidates skip
        pre-flight instead of burning calls on guaranteed failures."""
        prov = _norm_name(provider)
        mdl = str(model or "").strip().lower()
        text = str(error_text or "")
        if not prov or not mdl or not text:
            return
        low = text.lower()
        now = time.time()
        code: Optional[int] = None
        if status_code is not None and not isinstance(status_code, bool):
            try:
                code = int(status_code)
            except (TypeError, ValueError):
                code = None
        key = self._guard_key(prov, mdl)
        rec = self._model_guards.setdefault(key, {})
        changed = False

        ceiling = _parse_token_ceiling(low)
        if ceiling is not None:
            prev = _num(rec.get("tpm_ceiling"))
            if prev is None or ceiling < prev:
                rec["tpm_ceiling"] = ceiling
                changed = True

        delay = _parse_retry_delay_s(low)
        kind = str(failure_kind or "").lower()
        quota_evidence = "quota" in low and (
            code == 429 or kind == "provider_rate_limited" or "quota" in kind
        )
        if quota_evidence or (delay is not None and delay >= _DAILY_QUOTA_MIN_S):
            reset_at = now + delay if delay is not None else _next_utc_midnight(now)
            prev = _num(rec.get("quota_reset_at"))
            if prev is None or reset_at > prev:
                rec["quota_reset_at"] = reset_at
                changed = True
        elif delay is not None and delay > 0.0:
            until = now + delay
            prev = _num(rec.get("cooldown_until"))
            if prev is None or until > prev:
                rec["cooldown_until"] = until
                changed = True

        # Status-aware guards (plan 149): a 404 means the model slug is
        # dead for this account — park it for 24h. A 400 schema rejection
        # (Cloudflare code 5006, "type mismatch", "oneOf", missing
        # required properties) parks it briefly — long enough to skip the
        # guaranteed repeat, short enough to re-probe after a hotfix.
        if code == 404 or "not found for account" in low:
            until = now + _MODEL_NOT_FOUND_TTL_S
            prev = _num(rec.get("model_not_found_until"))
            if prev is None or until > prev:
                rec["model_not_found_until"] = until
                changed = True
        if code == 400 and (
            "code 5006" in low
            or "type mismatch" in low
            or "oneof" in low
            or "required properties" in low
        ):
            until = now + _SCHEMA_REJECTED_TTL_S
            prev = _num(rec.get("schema_rejected_until"))
            if prev is None or until > prev:
                rec["schema_rejected_until"] = until
                changed = True

        fam_key: Optional[str] = None
        fam_rec: Optional[Dict[str, Any]] = None
        if kind == "provider_policy_denied" and _is_content_filter_denial(low):
            est = _pos(est_tokens)
            if est > 0.0:
                prev_cf = _num(rec.get("cf_min_tokens"))
                if prev_cf is None or est < prev_cf:
                    rec["cf_min_tokens"] = int(est)
                    changed = True
                fam_key = f"{prov}|fam:{_model_family_prefix(mdl)}"
                fam_rec = self._model_guards.setdefault(fam_key, {})
                prev_f = _num(fam_rec.get("cf_min_tokens"))
                if prev_f is None or est < prev_f:
                    fam_rec["cf_min_tokens"] = int(est)

        if changed or fam_rec is not None:
            rec["updated_at"] = now
            if fam_rec is not None:
                fam_rec["updated_at"] = now
            self._persist_cooldowns()

    _REPORTED_FIELDS = {
        "limit_req": ("x-ratelimit-limit-requests", "ratelimit-limit-requests"),
        "remaining_req": ("x-ratelimit-remaining-requests", "ratelimit-remaining-requests"),
        "limit_tok": ("x-ratelimit-limit-tokens", "ratelimit-limit-tokens"),
        "remaining_tok": ("x-ratelimit-remaining-tokens", "ratelimit-remaining-tokens"),
    }
    _REPORTED_RESET_FIELDS = {
        "reset_req_s": ("x-ratelimit-reset-requests", "ratelimit-reset-requests"),
        "reset_tok_s": ("x-ratelimit-reset-tokens", "ratelimit-reset-tokens"),
    }

    def observe_headers(self, provider: str, headers: Any, model: str = "") -> None:
        """Ingest provider-reported rate-limit headers (telemetry only).

        Accepts httpx ``Headers`` (case-insensitive) or any mapping;
        non-numeric values are treated as absent — never inferred.
        Reported values never feed gating decisions (see class invariant).
        """
        name = _norm_name(provider)
        if not name or headers is None:
            return
        try:
            lowered = {str(k).lower(): v for k, v in dict(headers).items()}
        except Exception:
            return
        if not lowered:
            return

        block: Dict[str, Any] = {}
        for out_key, aliases in self._REPORTED_FIELDS.items():
            for alias in aliases:
                v = _num(lowered.get(alias))
                if v is not None:
                    block[out_key] = v
                    break
        for out_key, aliases in self._REPORTED_RESET_FIELDS.items():
            for alias in aliases:
                v = _parse_reset_s(lowered.get(alias))
                if v is not None:
                    block[out_key] = v
                    break
        if not block:
            return
        block["observed_at"] = time.time()
        if model:
            block["model"] = str(model)
        self._reported[name] = block

    def stats(self) -> Dict[str, Any]:
        """Snapshot of configured limits, live bucket levels, and cumulative usage."""
        out: Dict[str, Any] = {}
        for name, lim in self._limits.items():
            req = self._req_buckets.get(name)
            tok = self._tok_buckets.get(name)
            out[name] = {
                "rpm": lim.rpm,
                "tpm": lim.tpm,
                "burst_multiplier": lim.burst_multiplier,
                "requests_available": round(req.available, 3) if req is not None else None,
                "requests_capacity": round(
                    req.capacity if req is not None else lim.rpm * lim.burst_multiplier, 3
                )
                if lim.rpm > 0.0
                else None,
                "tokens_available": round(tok.available, 3) if tok is not None else None,
                "tokens_capacity": round(
                    tok.capacity if tok is not None else lim.tpm * lim.burst_multiplier, 3
                )
                if lim.tpm > 0.0
                else None,
                "cooldown_s": round(self.cooldown_remaining(name), 3),
                "wait_s": round(self.wait_estimate(name), 3),
                "requests_consumed": self._requests_consumed.get(name, 0),
                "tokens_consumed": self._tokens_consumed.get(name, 0),
                "tokens_reserved": self._tokens_reserved.get(name, 0),
                "cooldown_hits": self._cooldown_hits.get(name, 0),
                "last_429_at": self._last_429_at.get(name),
                "throttle_wait_ms": round(self._throttle_wait_ms.get(name, 0.0), 1),
            }
            rep = self._reported.get(name)
            if rep is not None:
                # additive telemetry block; age_s lets consumers flag stale data
                out[name]["reported"] = {
                    **rep,
                    "age_s": round(max(0.0, time.time() - float(rep.get("observed_at") or 0.0)), 3),
                }
        return out


def default_state_path() -> Path:
    """Cooldown state file — global because rate limits bind to provider
    API keys, not workspaces. ``BOTEX_RATE_LIMIT_STATE`` overrides (tests)."""
    env = os.environ.get("BOTEX_RATE_LIMIT_STATE")
    if env:
        return Path(env)
    return Path.home() / ".botex" / "rate_limits_state.json"


_shared_limiter: Optional[ProviderRateLimiter] = None
_shared_guard = threading.Lock()


def get_rate_limiter() -> ProviderRateLimiter:
    """Process-wide limiter, lazily built once from the ``rate_limits`` config.

    Mirrors ``server._TASK_SEMAPHORE``: config is read once at first use --
    changing ``rate_limits`` takes effect on the next worker process.
    """
    global _shared_limiter
    if _shared_limiter is None:
        with _shared_guard:
            if _shared_limiter is None:
                _shared_limiter = ProviderRateLimiter.from_config()
    return _shared_limiter


def reset_rate_limiter() -> None:
    """Drop the shared limiter (test isolation / config reload boundary)."""
    global _shared_limiter
    with _shared_guard:
        _shared_limiter = None
