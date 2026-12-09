"""Hermetic Proactive Swarm Watch policy engine and event contract (Plan 072).

Shared by BoteX Cloud (policy validation & event construction) and ``botex.voice``
(rate-limiting, digest bundling, quiet hours, DND, bystander privacy, deep-link
sanitization). Contains zero network I/O and zero secret access.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from botex.tools.security import mask_secrets

ALLOWED_WATCH_KINDS: Tuple[str, ...] = (
    "order_done",
    "order_blocked",
    "approval_required",
)
_WATCH_KIND_MAP: Dict[str, str] = {k: k for k in ALLOWED_WATCH_KINDS}

ALLOWED_DELIVERY_MODES: Tuple[str, ...] = (
    "silent_osd",
    "chime_osd",
    "spoken",
)
_DELIVERY_MODE_MAP: Dict[str, str] = {m: m for m in ALLOWED_DELIVERY_MODES}

ALLOWED_SEVERITIES: Tuple[str, ...] = ("info", "warning", "action")
_SEVERITY_MAP: Dict[str, str] = {s: s for s in ALLOWED_SEVERITIES}

_DEEP_LINK_VIEW_MAP: Dict[str, str] = {
    "tasks": "tasks",
    "approvals": "approvals",
    "truth": "truth",
}
_DEEP_LINK_PARAM_MAP: Dict[str, str] = {
    "order": "order",
    "task": "task",
    "id": "id",
}
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

MIN_RATE_LIMIT_SECONDS = 5
MAX_RATE_LIMIT_SECONDS = 300
DEFAULT_RATE_LIMIT_SECONDS = 30
MAX_TITLE_CHARS = 120
MAX_SUMMARY_CHARS = 240
MAX_DIGEST_BUFFER = 20

BYSTANDER_GENERIC_PL = "Masz nowe zdarzenie w roju."


def _parse_hhmm(raw: Optional[str]) -> Optional[int]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    m = _HHMM_RE.match(text)
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _normalize_hhmm(raw: Optional[str]) -> Optional[str]:
    minutes = _parse_hhmm(raw)
    if minutes is None:
        return None
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def is_in_quiet_hours(
    start_hhmm: Optional[str],
    end_hhmm: Optional[str],
    *,
    now_minutes: Optional[int] = None,
) -> bool:
    """Return True if ``now_minutes`` falls inside ``[start, end)`` (supports midnight wrap)."""
    start_m = _parse_hhmm(start_hhmm)
    end_m = _parse_hhmm(end_hhmm)
    if start_m is None or end_m is None or start_m == end_m:
        return False
    if now_minutes is None:
        dt = datetime.now()
        current = dt.hour * 60 + dt.minute
    else:
        current = int(now_minutes) % 1440
    if start_m < end_m:
        return start_m <= current < end_m
    return current >= start_m or current < end_m


def sanitize_deep_link_hash(raw: Any) -> str:
    """Validate and rebuild an allowlisted PWA ``#view`` or ``#view?key=id`` hash."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith("#"):
        text = text[1:]
    if not text or any(ch in text for ch in ("\r", "\n", " ", "\t", "\\", "/")):
        return ""
    if "?" in text:
        view_raw, query_raw = text.split("?", 1)
    else:
        view_raw, query_raw = text, ""
    view = _DEEP_LINK_VIEW_MAP.get(view_raw.strip().lower())
    if view is None:
        return ""
    if not query_raw:
        return f"#{view}"
    if "&" in query_raw or "=" not in query_raw:
        return f"#{view}"
    key_raw, val_raw = query_raw.split("=", 1)
    key = _DEEP_LINK_PARAM_MAP.get(key_raw.strip().lower())
    val = val_raw.strip()
    if key is None or not _SAFE_ID_RE.match(val):
        return f"#{view}"
    return f"#{view}?{key}={val}"


def build_safe_pwa_url(base_url: str, deep_link_hash: str) -> str:
    """Combine a validated ``http(s)`` PWA base URL with an allowlisted hash fragment."""
    raw_base = str(base_url or "").strip()
    if not raw_base:
        return ""
    parsed = urlparse(raw_base)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    clean_base = raw_base.split("#", 1)[0].rstrip("/")
    clean_hash = sanitize_deep_link_hash(deep_link_hash)
    if not clean_hash:
        return clean_base
    return f"{clean_base}/{clean_hash}"


def _clean_text(raw: Any, limit: int) -> str:
    text = " ".join(str(raw or "").split())
    if not text:
        return ""
    masked = mask_secrets(text)
    if len(masked) > limit:
        return masked[: max(1, limit - 1)].rstrip() + "…"
    return masked


@dataclass(frozen=True)
class SwarmWatchPolicy:
    enabled: bool = True
    dnd: bool = False
    delivery_mode: str = "silent_osd"
    bystander_privacy: bool = False
    quiet_hours_start: Optional[str] = None
    quiet_hours_end: Optional[str] = None
    rate_limit_seconds: int = DEFAULT_RATE_LIMIT_SECONDS
    allowed_kinds: Tuple[str, ...] = ALLOWED_WATCH_KINDS

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "dnd": bool(self.dnd),
            "delivery_mode": _DELIVERY_MODE_MAP.get(self.delivery_mode, "silent_osd"),
            "bystander_privacy": bool(self.bystander_privacy),
            "quiet_hours_start": _normalize_hhmm(self.quiet_hours_start),
            "quiet_hours_end": _normalize_hhmm(self.quiet_hours_end),
            "rate_limit_seconds": max(
                MIN_RATE_LIMIT_SECONDS,
                min(MAX_RATE_LIMIT_SECONDS, int(self.rate_limit_seconds)),
            ),
            "allowed_kinds": [
                _WATCH_KIND_MAP[k] for k in self.allowed_kinds if k in _WATCH_KIND_MAP
            ],
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "SwarmWatchPolicy":
        raw = data if isinstance(data, dict) else {}
        mode_norm = str(raw.get("delivery_mode") or "silent_osd").strip().lower()
        delivery_mode = _DELIVERY_MODE_MAP.get(mode_norm, "silent_osd")

        raw_rate = raw.get("rate_limit_seconds", DEFAULT_RATE_LIMIT_SECONDS)
        if isinstance(raw_rate, bool):
            rate = DEFAULT_RATE_LIMIT_SECONDS
        else:
            try:
                rate = int(raw_rate)
            except (TypeError, ValueError):
                rate = DEFAULT_RATE_LIMIT_SECONDS
        rate = max(MIN_RATE_LIMIT_SECONDS, min(MAX_RATE_LIMIT_SECONDS, rate))

        raw_kinds = raw.get("allowed_kinds")
        if isinstance(raw_kinds, (list, tuple, set)):
            kinds_list: List[str] = []
            for item in raw_kinds:
                mapped = _WATCH_KIND_MAP.get(str(item or "").strip().lower())
                if mapped is not None and mapped not in kinds_list:
                    kinds_list.append(mapped)
            allowed_kinds = tuple(kinds_list)
        else:
            allowed_kinds = ALLOWED_WATCH_KINDS

        return cls(
            enabled=bool(raw.get("enabled", True)),
            dnd=bool(raw.get("dnd", False)),
            delivery_mode=delivery_mode,
            bystander_privacy=bool(raw.get("bystander_privacy", False)),
            quiet_hours_start=_normalize_hhmm(raw.get("quiet_hours_start")),
            quiet_hours_end=_normalize_hhmm(raw.get("quiet_hours_end")),
            rate_limit_seconds=rate,
            allowed_kinds=allowed_kinds,
        )


@dataclass(frozen=True)
class SwarmWatchEvent:
    event_id: str
    kind: str
    severity: str
    title: str
    summary: str = ""
    deep_link_hash: str = ""
    order_id: str = ""
    created_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": "swarm_watch_event",
            "event_id": self.event_id,
            "kind": self.kind,
            "severity": self.severity,
            "title": self.title,
            "summary": self.summary,
            "deep_link_hash": self.deep_link_hash,
            "order_id": self.order_id,
            "created_at": float(self.created_at),
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> Optional["SwarmWatchEvent"]:
        if not isinstance(data, dict):
            return None
        kind = _WATCH_KIND_MAP.get(str(data.get("kind") or "").strip().lower())
        if kind is None:
            return None
        sev = _SEVERITY_MAP.get(str(data.get("severity") or "info").strip().lower(), "info")
        event_id = _clean_text(data.get("event_id") or "", 64)
        title = _clean_text(data.get("title") or "", MAX_TITLE_CHARS)
        if not title:
            return None
        summary = _clean_text(data.get("summary") or "", MAX_SUMMARY_CHARS)
        order_id = _clean_text(data.get("order_id") or "", 80)
        deep_link_hash = sanitize_deep_link_hash(data.get("deep_link_hash"))
        try:
            created_at = float(data.get("created_at") or 0.0)
        except (TypeError, ValueError):
            created_at = 0.0
        return cls(
            event_id=event_id or f"sw_{int(created_at or time.time())}",
            kind=kind,
            severity=sev,
            title=title,
            summary=summary,
            deep_link_hash=deep_link_hash,
            order_id=order_id,
            created_at=created_at,
        )


@dataclass(frozen=True)
class SwarmWatchDecision:
    deliver: bool
    reason: str
    delivery_mode: str = "none"
    osd_title: str = ""
    osd_body: str = ""
    tts_text: str = ""
    deep_link_hash: str = ""
    bundled_count: int = 1
    metadata: Dict[str, Any] = field(default_factory=dict)


class SwarmWatchFilter:
    """Stateful anti-fatigue filter enforcing allowlist, DND, quiet hours, rate limit & digest."""

    def __init__(self, policy: Optional[SwarmWatchPolicy] = None) -> None:
        self._policy = policy or SwarmWatchPolicy()
        self._last_delivered_ts: Dict[str, float] = {}
        self._pending_digest: Dict[str, List[SwarmWatchEvent]] = {}

    @property
    def policy(self) -> SwarmWatchPolicy:
        return self._policy

    def update_policy(self, policy: SwarmWatchPolicy) -> None:
        self._policy = policy

    def pending_digest_count(self, kind: Optional[str] = None) -> int:
        if kind is not None:
            return len(self._pending_digest.get(kind, []))
        return sum(len(items) for items in self._pending_digest.values())

    def evaluate(
        self,
        event: SwarmWatchEvent,
        *,
        now_ts: Optional[float] = None,
        now_minutes: Optional[int] = None,
    ) -> SwarmWatchDecision:
        pol = self._policy
        if not pol.enabled:
            return SwarmWatchDecision(deliver=False, reason="disabled")
        if event.kind not in pol.allowed_kinds:
            return SwarmWatchDecision(deliver=False, reason="kind_filtered")
        if pol.dnd:
            return SwarmWatchDecision(deliver=False, reason="dnd")
        if is_in_quiet_hours(
            pol.quiet_hours_start,
            pol.quiet_hours_end,
            now_minutes=now_minutes,
        ):
            return SwarmWatchDecision(deliver=False, reason="quiet_hours")

        ts = time.monotonic() if now_ts is None else float(now_ts)
        last_ts = self._last_delivered_ts.get(event.kind)
        if last_ts is not None and (ts - last_ts) < pol.rate_limit_seconds:
            buf = self._pending_digest.setdefault(event.kind, [])
            if len(buf) < MAX_DIGEST_BUFFER:
                buf.append(event)
            return SwarmWatchDecision(
                deliver=False,
                reason="rate_limited",
                bundled_count=len(buf),
            )

        buffered = self._pending_digest.pop(event.kind, [])
        self._last_delivered_ts[event.kind] = ts
        bundled_count = 1 + len(buffered)
        is_digest = bundled_count > 1

        if is_digest:
            osd_title = f"Rój: {bundled_count} nowych zdarzeń"
            osd_body = event.title
            reason = "digest"
        else:
            osd_title = event.title
            osd_body = event.summary
            reason = "ok"

        delivery_mode = _DELIVERY_MODE_MAP.get(pol.delivery_mode, "silent_osd")
        tts_text = ""
        if delivery_mode == "spoken":
            if pol.bystander_privacy:
                tts_text = BYSTANDER_GENERIC_PL
            elif is_digest:
                tts_text = f"Masz {bundled_count} nowych zdarzeń w roju."
            else:
                tts_text = event.title

        return SwarmWatchDecision(
            deliver=True,
            reason=reason,
            delivery_mode=delivery_mode,
            osd_title=osd_title,
            osd_body=osd_body,
            tts_text=tts_text,
            deep_link_hash=sanitize_deep_link_hash(event.deep_link_hash),
            bundled_count=bundled_count,
            metadata={"event_id": event.event_id, "kind": event.kind, "order_id": event.order_id},
        )


__all__ = [
    "ALLOWED_DELIVERY_MODES",
    "ALLOWED_SEVERITIES",
    "ALLOWED_WATCH_KINDS",
    "BYSTANDER_GENERIC_PL",
    "DEFAULT_RATE_LIMIT_SECONDS",
    "MAX_RATE_LIMIT_SECONDS",
    "MIN_RATE_LIMIT_SECONDS",
    "SwarmWatchDecision",
    "SwarmWatchEvent",
    "SwarmWatchFilter",
    "SwarmWatchPolicy",
    "build_safe_pwa_url",
    "is_in_quiet_hours",
    "sanitize_deep_link_hash",
]
