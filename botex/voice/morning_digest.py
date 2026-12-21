# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Deterministic zero-LLM morning digest compiler for BoteX Ears (Plan 128).

Builds a spoken Piper TTS summary and a sticky markdown OSD card strictly from
existing local artifacts (``ops-sentinel.md``, pre-compiled ``recall-brief``
headlines, and pending HITL count). Zero network or LLM calls.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple

from botex.tools.security import mask_secrets
from botex.voice.swarm_watch import SwarmWatchPolicy, _parse_hhmm, is_in_quiet_hours

_SENTINEL_STATUS_RE = re.compile(r"ops\s+sentinel\s*\(\s*([A-Za-z_]+)", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_MD_NOISE_RE = re.compile(r"[`*_#>~]+")
_WS_RE = re.compile(r"\s+")
_MAX_HEADLINE_CHARS = 120
_MAX_SENTINEL_CHARS = 220
_MAX_HEADLINES = 3

__all__ = [
    "MorningDigestResult",
    "compile_morning_digest",
    "should_fire_scheduled_digest",
]


@dataclass(frozen=True)
class MorningDigestResult:
    title: str
    markdown_body: str
    spoken_summary: str
    sentinel_status: str
    pending_hitl_count: int
    generated_at_iso: str


def _strip_frontmatter(text: str) -> str:
    stripped = (text or "").lstrip("\ufeff")
    if not stripped.startswith("---"):
        return stripped
    lines = stripped.splitlines()
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return "\n".join(lines[idx + 1 :]).strip()
    return stripped


def _truncate(text: str, limit: int) -> str:
    cleaned = _WS_RE.sub(" ", text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _to_spoken_text(text: str) -> str:
    cleaned = _MD_LINK_RE.sub(r"\1", text or "")
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = _MD_NOISE_RE.sub(" ", cleaned)
    return _WS_RE.sub(" ", cleaned).strip()


def _parse_sentinel_brief(path: Path, *, is_pl: bool) -> Tuple[str, str]:
    missing_msg = (
        "Brak lokalnego briefu ops-sentinel." if is_pl else "Missing local ops-sentinel brief."
    )
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return "MISSING", missing_msg

    body = _strip_frontmatter(raw)
    if not body:
        return "MISSING", missing_msg

    masked = mask_secrets(body)
    first_line = next((ln.strip() for ln in masked.splitlines() if ln.strip()), "")
    if not first_line:
        return "MISSING", missing_msg

    match = _SENTINEL_STATUS_RE.search(first_line)
    status = match.group(1).upper() if match else "UNKNOWN"
    return status, _truncate(first_line, _MAX_SENTINEL_CHARS)


def _extract_recall_headlines(text: str, limit: int = _MAX_HEADLINES) -> List[str]:
    body = _strip_frontmatter(text or "")
    if not body:
        return []
    headlines: List[str] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            candidate = line.lstrip("#").strip()
        elif line.startswith(("- ", "* ")):
            candidate = line[2:].strip()
        else:
            continue
        if not candidate:
            continue
        masked = mask_secrets(candidate)
        headlines.append(_truncate(masked, _MAX_HEADLINE_CHARS))
        if len(headlines) >= max(0, int(limit)):
            break
    return headlines


def _safe_non_negative_int(raw: int) -> int:
    if isinstance(raw, bool):
        return 0
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return 0
    return val if val >= 0 else 0


def compile_morning_digest(
    *,
    sentinel_brief_path: Path,
    recall_brief_text: str = "",
    pending_hitl_count: int = 0,
    locale: str = "pl-PL",
) -> MorningDigestResult:
    """Compile a deterministic morning briefing from local swarm artifacts."""
    is_pl = str(locale or "pl-PL").strip().lower().startswith("pl")
    hitl_count = _safe_non_negative_int(pending_hitl_count)
    sentinel_status, sentinel_line = _parse_sentinel_brief(Path(sentinel_brief_path), is_pl=is_pl)
    headlines = _extract_recall_headlines(recall_brief_text, limit=_MAX_HEADLINES)
    generated_at_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    if is_pl:
        title = "Poranny briefing BoteX"
        sections = [
            f"### Ops Sentinel ({sentinel_status})",
            sentinel_line,
            "",
            "### Najważniejsze z recall-brief",
        ]
        if headlines:
            sections.extend(f"- {item}" for item in headlines)
        else:
            sections.append("- Brak zapisanych nagłówków z lokalnego recall-brief.")
        sections.extend(
            [
                "",
                "### Kolejka HITL",
                f"- Oczekujące propozycje do zatwierdzenia: {hitl_count}.",
            ]
        )
        spoken_parts = [
            f"Dzień dobry. Status ops sentinel: {sentinel_status}.",
        ]
        if sentinel_status == "MISSING":
            spoken_parts = ["Dzień dobry. Brak lokalnego briefu ops sentinel."]
        spoken_parts.append(f"Oczekujące propozycje do zatwierdzenia: {hitl_count}.")
        if headlines:
            joined = "; ".join(_to_spoken_text(h) for h in headlines)
            spoken_parts.append(f"Główne tematy: {joined}.")
    else:
        title = "BoteX Morning Digest"
        sections = [
            f"### Ops Sentinel ({sentinel_status})",
            sentinel_line,
            "",
            "### Recall Brief Highlights",
        ]
        if headlines:
            sections.extend(f"- {item}" for item in headlines)
        else:
            sections.append("- No headlines found in local recall-brief.")
        sections.extend(
            [
                "",
                "### HITL Queue",
                f"- Pending proposals awaiting review: {hitl_count}.",
            ]
        )
        spoken_parts = [
            f"Good morning. Ops sentinel status: {sentinel_status}.",
        ]
        if sentinel_status == "MISSING":
            spoken_parts = ["Good morning. Local ops sentinel brief is missing."]
        spoken_parts.append(f"Pending review proposals: {hitl_count}.")
        if headlines:
            joined = "; ".join(_to_spoken_text(h) for h in headlines)
            spoken_parts.append(f"Top highlights: {joined}.")

    markdown_body = "\n".join(sections).strip()
    spoken_summary = _to_spoken_text(" ".join(spoken_parts))
    return MorningDigestResult(
        title=title,
        markdown_body=markdown_body,
        spoken_summary=spoken_summary,
        sentinel_status=sentinel_status,
        pending_hitl_count=hitl_count,
        generated_at_iso=generated_at_iso,
    )


def should_fire_scheduled_digest(
    *,
    now_local: datetime,
    target_hhmm: str,
    last_fired_date: Optional[date],
    watch_policy: SwarmWatchPolicy,
) -> bool:
    """Return True at most once per local calendar day outside DND/quiet hours."""
    target_minutes = _parse_hhmm(target_hhmm)
    if target_minutes is None:
        return False
    if watch_policy.dnd:
        return False
    today = now_local.date()
    if last_fired_date is not None and last_fired_date == today:
        return False
    now_minutes = now_local.hour * 60 + now_local.minute
    if now_minutes < target_minutes:
        return False
    if is_in_quiet_hours(
        watch_policy.quiet_hours_start,
        watch_policy.quiet_hours_end,
        now_minutes=now_minutes,
    ):
        return False
    return True
