"""Offline Tier-0 voice trace evaluator for ``botex ears --eval``.

Pure stdlib, read-only module: aggregates correlated ``voice_turn`` rows from
``.agent_analytics.jsonl`` by ``turn_id`` and emits an advisory report. Never
imports providers/network libraries and never mutates runtime configuration.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

REC_INSUFFICIENT_DATA = "insufficient_data"
REC_LOCAL_UNHEALTHY = "local_unhealthy"
REC_KEEP_SHADOW = "keep_shadow"
REC_ELIGIBLE_FOR_ACTIVE = "eligible_for_active"


def _nearest_rank_percentile(values: List[int], pct: float) -> Optional[int]:
    if not values:
        return None
    ordered = sorted(values)
    idx = math.ceil((pct / 100.0) * len(ordered)) - 1
    idx = max(0, min(idx, len(ordered) - 1))
    return ordered[idx]


def _as_nonneg_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = int(round(float(val)))
    except (TypeError, ValueError):
        return None
    return num if num >= 0 else None


def _parse_iso_utc(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def load_voice_rows(
    path: Path,
    *,
    since_days: int = 7,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Read ``voice_turn`` rows from a JSONL analytics ledger within ``since_days``."""
    ledger = Path(path)
    if not ledger.exists():
        return []

    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    else:
        ref_now = ref_now.astimezone(timezone.utc)
    cutoff = ref_now - timedelta(days=max(0, int(since_days))) if since_days > 0 else None

    rows: List[Dict[str, Any]] = []
    with ledger.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            raw = line.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("event") != "voice_turn":
                continue
            if cutoff is not None:
                ts = _parse_iso_utc(obj.get("ts"))
                if ts is None or ts < cutoff:
                    continue
            rows.append(obj)
    return rows


def evaluate_voice_traces(
    rows: Iterable[Mapping[str, Any]],
    *,
    min_samples: int = 20,
    ttfb_budget_ms: int = 2500,
) -> Dict[str, Any]:
    """Aggregate correlated ``voice_turn`` rows per intent and compute recommendations."""
    total_rows = 0
    uncorrelated_rows = 0
    turns_by_id: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)

    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if row.get("event") != "voice_turn":
            continue
        total_rows += 1
        tid = str(row.get("turn_id") or "").strip().lower()
        if not tid:
            uncorrelated_rows += 1
            continue
        turns_by_id[tid].append(row)

    turns_by_intent: Dict[str, List[List[Mapping[str, Any]]]] = defaultdict(list)
    for turn_rows in turns_by_id.values():
        intent = "CONVERSATION"
        for r in turn_rows:
            cand = str(r.get("intent_kind") or "").strip().upper()
            if cand:
                intent = cand
                break
        turns_by_intent[intent].append(turn_rows)

    intents_out: Dict[str, Dict[str, Any]] = {}
    for intent in sorted(turns_by_intent.keys()):
        turn_groups = turns_by_intent[intent]
        turn_count = len(turn_groups)

        cloud_ttfbs: List[int] = []
        local_ttfbs: List[int] = []
        shadow_total = 0
        shadow_ok = 0
        barge_in_turns = 0
        retry_turns = 0
        cancel_turns = 0
        thumbs_up = 0
        thumbs_down = 0
        model_cold_turns = 0
        cooldown_turns = 0
        cpu_offload_true = 0
        cpu_offload_total = 0

        for group in turn_groups:
            has_barge_in = False
            has_retry = False
            has_cancel = False
            has_up = False
            has_down = False
            has_model_cold = False
            has_cooldown = False

            for r in group:
                is_shadow = ("shadow_local_ok" in r and r.get("shadow_local_ok") is not None) or (
                    "shadow_local_ttfb_ms" in r and r.get("shadow_local_ttfb_ms") is not None
                )
                tier = str(r.get("tier") or "").strip().lower()

                if is_shadow:
                    if r.get("shadow_local_ok") is not None:
                        shadow_total += 1
                        if bool(r.get("shadow_local_ok")):
                            shadow_ok += 1
                    s_ttfb = _as_nonneg_int(r.get("shadow_local_ttfb_ms"))
                    if s_ttfb is not None:
                        local_ttfbs.append(s_ttfb)
                elif tier == "cloud":
                    c_ttfb = _as_nonneg_int(r.get("ttfb_ms"))
                    if c_ttfb is not None:
                        cloud_ttfbs.append(c_ttfb)
                elif tier == "local":
                    l_ttfb = _as_nonneg_int(r.get("ttfb_ms"))
                    if l_ttfb is not None:
                        local_ttfbs.append(l_ttfb)

                if r.get("local_cpu_offload") is not None:
                    cpu_offload_total += 1
                    if bool(r.get("local_cpu_offload")):
                        cpu_offload_true += 1

                esc = str(r.get("escalated_reason") or "").strip().lower()
                if esc == "model_cold":
                    has_model_cold = True
                elif esc == "local_cooldown":
                    has_cooldown = True

                if bool(r.get("barge_in")):
                    has_barge_in = True
                fb = str(r.get("feedback") or "").strip().lower()
                if fb == "retry":
                    has_retry = True
                elif fb == "cancel":
                    has_cancel = True
                elif fb == "up":
                    has_up = True
                elif fb == "down":
                    has_down = True

            if has_barge_in:
                barge_in_turns += 1
            if has_retry:
                retry_turns += 1
            if has_cancel:
                cancel_turns += 1
            if has_up:
                thumbs_up += 1
            if has_down:
                thumbs_down += 1
            if has_model_cold:
                model_cold_turns += 1
            if has_cooldown:
                cooldown_turns += 1

        cloud_p50 = _nearest_rank_percentile(cloud_ttfbs, 50)
        cloud_p95 = _nearest_rank_percentile(cloud_ttfbs, 95)
        local_p50 = _nearest_rank_percentile(local_ttfbs, 50)
        local_p95 = _nearest_rank_percentile(local_ttfbs, 95)
        shadow_ok_rate: Optional[float] = (shadow_ok / shadow_total) if shadow_total > 0 else None
        barge_in_rate = (barge_in_turns / turn_count) if turn_count > 0 else 0.0
        retry_rate = (retry_turns / turn_count) if turn_count > 0 else 0.0
        cancel_rate = (cancel_turns / turn_count) if turn_count > 0 else 0.0
        model_cold_rate = (model_cold_turns / turn_count) if turn_count > 0 else 0.0
        cooldown_rate = (cooldown_turns / turn_count) if turn_count > 0 else 0.0
        cpu_offload_rate: Optional[float] = (
            (cpu_offload_true / cpu_offload_total) if cpu_offload_total > 0 else None
        )

        thumbs_total = thumbs_up + thumbs_down
        if shadow_total < min_samples:
            recommendation = REC_INSUFFICIENT_DATA
        elif shadow_ok_rate is not None and shadow_ok_rate < 0.95:
            recommendation = REC_LOCAL_UNHEALTHY
        elif cpu_offload_rate is not None and cpu_offload_rate > 0.5:
            recommendation = REC_KEEP_SHADOW
        elif (
            local_p95 is not None
            and cloud_p95 is not None
            and local_p95 <= ttfb_budget_ms
            and local_p95 <= cloud_p95 * 1.10
            and (thumbs_total < 5 or (thumbs_down / thumbs_total) <= 0.10)
        ):
            recommendation = REC_ELIGIBLE_FOR_ACTIVE
        else:
            recommendation = REC_KEEP_SHADOW

        intents_out[intent] = {
            "turns": turn_count,
            "shadow_samples": shadow_total,
            "cloud_ttfb_p50": cloud_p50,
            "cloud_ttfb_p95": cloud_p95,
            "local_ttfb_p50": local_p50,
            "local_ttfb_p95": local_p95,
            "shadow_ok_rate": round(shadow_ok_rate, 4) if shadow_ok_rate is not None else None,
            "barge_in_rate": round(barge_in_rate, 4),
            "retry_rate": round(retry_rate, 4),
            "cancel_rate": round(cancel_rate, 4),
            "model_cold_rate": round(model_cold_rate, 4),
            "cooldown_rate": round(cooldown_rate, 4),
            "cpu_offload_rate": (
                round(cpu_offload_rate, 4) if cpu_offload_rate is not None else None
            ),
            "thumbs_up": thumbs_up,
            "thumbs_down": thumbs_down,
            "recommendation": recommendation,
        }

    return {
        "total_rows": total_rows,
        "correlated_turns": len(turns_by_id),
        "uncorrelated_rows": uncorrelated_rows,
        "min_samples": int(min_samples),
        "ttfb_budget_ms": int(ttfb_budget_ms),
        "intents": intents_out,
    }


def _fmt_ms(val: Optional[int]) -> str:
    return f"{val} ms" if val is not None else "-"


def _fmt_pct(val: Optional[float]) -> str:
    return f"{round(val * 100)}%" if val is not None else "-"


def format_report(result: Mapping[str, Any], *, locale: str = "pl") -> str:
    """Render a concise plain-text advisory summary of ``evaluate_voice_traces``."""
    is_pl = str(locale or "pl").strip().lower().startswith("pl")
    intents = result.get("intents") or {}
    correlated = int(result.get("correlated_turns") or 0)
    uncorrelated = int(result.get("uncorrelated_rows") or 0)

    lines: List[str] = []
    if is_pl:
        lines.append(
            f"BoteX Ears Tier-0 Eval — tury: {correlated} (nieskorelowane wiersze: {uncorrelated})"
        )
    else:
        lines.append(
            f"BoteX Ears Tier-0 Eval — turns: {correlated} (uncorrelated rows: {uncorrelated})"
        )

    if not intents:
        lines.append(
            "Brak danych głosowych w wybranym oknie."
            if is_pl
            else "No correlated voice turns in the selected window."
        )
    else:
        lines.append(
            f"{'INTENT':<16} {'TURNS':>5} {'LOCAL p50/p95':>15} {'CLOUD p50/p95':>15} "
            f"{'OK':>5} {'UP/DN':>7} {'REC'}"
        )
        summary_lines: List[str] = []
        for intent, stats in intents.items():
            loc_pair = (
                f"{_fmt_ms(stats.get('local_ttfb_p50'))}/{_fmt_ms(stats.get('local_ttfb_p95'))}"
            )
            cld_pair = (
                f"{_fmt_ms(stats.get('cloud_ttfb_p50'))}/{_fmt_ms(stats.get('cloud_ttfb_p95'))}"
            )
            ok_str = _fmt_pct(stats.get("shadow_ok_rate"))
            up_dn = f"{int(stats.get('thumbs_up') or 0)}/{int(stats.get('thumbs_down') or 0)}"
            rec = str(stats.get("recommendation") or REC_KEEP_SHADOW)
            lines.append(
                f"{intent:<16} {int(stats.get('turns') or 0):>5} {loc_pair:>15} "
                f"{cld_pair:>15} {ok_str:>5} {up_dn:>7} {rec}"
            )
            summary_lines.append(
                f"{intent}: {rec} (local p95 {_fmt_ms(stats.get('local_ttfb_p95'))} "
                f"vs cloud p95 {_fmt_ms(stats.get('cloud_ttfb_p95'))}, ok {ok_str})"
            )
            summary_lines.append(
                f"  {intent} signals: cold {_fmt_pct(stats.get('model_cold_rate'))}, "
                f"cooldown {_fmt_pct(stats.get('cooldown_rate'))}, "
                f"cpu_offload {_fmt_pct(stats.get('cpu_offload_rate'))}"
            )
        lines.append("")
        lines.extend(summary_lines)

    lines.append("")
    if is_pl:
        lines.append(
            "Raport wyłącznie doradczy. Aby włączyć lokalny tor, ustaw ręcznie: "
            "BOTEX_EDGE_LOCAL_LANE_MODE=active"
        )
    else:
        lines.append(
            "Advisory only. To enable the local lane manually, set: "
            "BOTEX_EDGE_LOCAL_LANE_MODE=active"
        )
    return "\n".join(lines)


__all__ = [
    "REC_ELIGIBLE_FOR_ACTIVE",
    "REC_INSUFFICIENT_DATA",
    "REC_KEEP_SHADOW",
    "REC_LOCAL_UNHEALTHY",
    "evaluate_voice_traces",
    "format_report",
    "load_voice_rows",
]
