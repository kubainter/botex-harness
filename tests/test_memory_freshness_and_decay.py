# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Unit tests for frontmatter expires enforcement and >90d context recency decay."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from botex.memory import memory
from botex.ops.curator.tag_taxonomy import (
    _STALENESS_PROTECTED,
    _parse_expires_ts,
    soft_deprecate_stale_notes,
)


def _write_note(
    mem_dir: Path,
    memory_id: str,
    *,
    title: str,
    body: str,
    kind: str = "context",
    status: str = "active",
    tags: list[str] | None = None,
    timestamp: str = "2026-12-01T12:00:00+00:00",
    expires: str | None = None,
    compiled_truth: bool = False,
    origin: str = "agent",
    project: str = "alpha",
) -> Path:
    mem_dir.mkdir(parents=True, exist_ok=True)
    meta: dict[str, object] = {
        "schema": memory.SCHEMA_VERSION,
        "id": memory_id,
        "title": title,
        "kind": kind,
        "status": status,
        "tags": tags or [],
        "timestamp": timestamp,
        "origin": origin,
        "project": project,
    }
    if expires is not None:
        meta["expires"] = expires
    if compiled_truth:
        meta["compiled_truth"] = True
    doc = memory._serialize_frontmatter(meta, body)
    path = mem_dir / f"{memory_id}.md"
    path.write_text(doc, encoding="utf-8")
    return path


def _note_status(mem_dir: Path, memory_id: str) -> str:
    raw = (mem_dir / f"{memory_id}.md").read_text(encoding="utf-8")
    meta, _ = memory._parse_frontmatter(raw)
    return str(meta.get("status") or "")


def _rewrite_note_metadata(mem_dir: Path, memory_id: str, **updates: object) -> None:
    path = mem_dir / f"{memory_id}.md"
    meta, body = memory._parse_frontmatter(path.read_text(encoding="utf-8"))
    meta.update(updates)
    path.write_text(memory._serialize_frontmatter(meta, body), encoding="utf-8")


def _iso_days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def test_parse_expires_ts_edge_cases() -> None:
    assert _parse_expires_ts(None) is None
    assert _parse_expires_ts(True) is None
    assert _parse_expires_ts(False) is None
    assert _parse_expires_ts(20260101) is None
    assert _parse_expires_ts("") is None
    assert _parse_expires_ts("not-a-date") is None

    eod = _parse_expires_ts("2026-01-15")
    assert eod == datetime(2026, 1, 15, 23, 59, 59, tzinfo=timezone.utc).timestamp()

    zulu = _parse_expires_ts("2026-01-15T10:30:00Z")
    assert zulu == datetime(2026, 1, 15, 10, 30, 0, tzinfo=timezone.utc).timestamp()

    naive = _parse_expires_ts("2026-01-15T10:30:00")
    assert naive == zulu


def test_soft_deprecate_honors_explicit_expires(tmp_path: Path) -> None:
    mem_dir = tmp_path / ".botex" / "memory"
    _write_note(
        mem_dir,
        "mem_exp_past",
        title="Expired temp note",
        body="Short-lived handoff context.",
        expires="2020-01-01",
    )
    _write_note(
        mem_dir,
        "mem_exp_future",
        title="Future temp note",
        body="Still valid.",
        expires="2099-12-31",
    )
    _write_note(
        mem_dir,
        "mem_exp_bad",
        title="Malformed expires",
        body="Must not crash or expire.",
        expires="not-a-date",
    )
    memory.sync_memory_index(mem_dir)

    dry = soft_deprecate_stale_notes(str(tmp_path), scope="local", dry_run=True)
    assert dry["expired_notes"] == 1
    assert _note_status(mem_dir, "mem_exp_past") == "active"

    res = soft_deprecate_stale_notes(str(tmp_path), scope="local", dry_run=False)
    assert res["expired_notes"] == 1
    assert _note_status(mem_dir, "mem_exp_past") == "deprecated"
    assert _note_status(mem_dir, "mem_exp_future") == "active"
    assert _note_status(mem_dir, "mem_exp_bad") == "active"


def test_soft_deprecate_expires_respects_protected_notes(tmp_path: Path) -> None:
    mem_dir = tmp_path / ".botex" / "memory"
    _write_note(
        mem_dir,
        "mem_exp_truth",
        title="Compiled truth",
        body="Protected compiled truth.",
        expires="2020-01-01",
        compiled_truth=True,
    )
    _write_note(
        mem_dir,
        "mem_exp_curated",
        title="Human curated",
        body="Protected human curated note.",
        expires="2020-01-01",
        tags=["human-curated"],
    )
    _write_note(
        mem_dir,
        "mem_exp_frozen",
        title="Frozen note",
        body="Protected frozen note.",
        expires="2020-01-01",
        tags=["frozen"],
    )
    memory.sync_memory_index(mem_dir)

    res = soft_deprecate_stale_notes(str(tmp_path), scope="local", dry_run=False)
    assert res["expired_notes"] == 0
    for mid in ("mem_exp_truth", "mem_exp_curated", "mem_exp_frozen"):
        assert _note_status(mem_dir, mid) == "active"


def test_soft_deprecate_honors_source_provenance_protection(tmp_path: Path) -> None:
    """save_memory provenance lives in `source`; human-origin notes stay protected."""
    mem_dir = tmp_path / ".botex" / "memory"
    res = memory.save_memory(
        workspace_dir=str(tmp_path),
        memory_id="mem_source_human",
        title="Human provenance note",
        content="Operator-authored durable context.",
        kind="context",
        status="active",
        origin="human",
        scope="local",
    )
    assert res["ok"] is True
    raw = (mem_dir / "mem_source_human.md").read_text(encoding="utf-8")
    meta, _ = memory._parse_frontmatter(raw)
    assert meta.get("source") == "human"

    _rewrite_note_metadata(
        mem_dir,
        "mem_source_human",
        timestamp=_iso_days_ago(120),
        expires="2020-01-01",
    )
    result = soft_deprecate_stale_notes(str(tmp_path), scope="local", dry_run=False)
    assert result["expired_notes"] == 0
    assert _note_status(mem_dir, "mem_source_human") == "active"


def test_soft_deprecate_ages_unconfirmed_candidate_lessons(tmp_path: Path) -> None:
    """Unconfirmed lesson candidates age out; expires, envfacts, and curated notes do not."""
    mem_dir = tmp_path / ".botex" / "memory"
    _write_note(
        mem_dir,
        "mem_candidate_old",
        title="Old unconfirmed lesson",
        body="Stale candidate lesson.",
        kind="lesson",
        status="candidate",
        timestamp=_iso_days_ago(40),
    )
    _write_note(
        mem_dir,
        "mem_candidate_young",
        title="Young unconfirmed lesson",
        body="Fresh candidate lesson.",
        kind="lesson",
        status="candidate",
        timestamp=_iso_days_ago(10),
    )
    _write_note(
        mem_dir,
        "mem_candidate_expired",
        title="Explicitly expired candidate",
        body="Candidate with explicit expiry.",
        kind="lesson",
        status="candidate",
        timestamp=_iso_days_ago(2),
        expires="2020-01-01",
    )
    _write_note(
        mem_dir,
        "mem_candidate_envfact",
        title="Deterministic envfact candidate",
        body="Envfact candidate lesson.",
        kind="lesson",
        status="candidate",
        tags=["envfact"],
        timestamp=_iso_days_ago(40),
    )
    _write_note(
        mem_dir,
        "mem_candidate_curated",
        title="Human-curated candidate",
        body="Curated candidate lesson.",
        kind="lesson",
        status="candidate",
        tags=["human-curated"],
        timestamp=_iso_days_ago(40),
    )
    memory.sync_memory_index(mem_dir)

    res = soft_deprecate_stale_notes(str(tmp_path), scope="local", dry_run=False)
    assert res["deprecated_stale_candidates"] == 1
    assert res["expired_notes"] == 1
    assert _note_status(mem_dir, "mem_candidate_old") == "deprecated"
    assert _note_status(mem_dir, "mem_candidate_young") == "candidate"
    assert _note_status(mem_dir, "mem_candidate_expired") == "deprecated"
    assert _note_status(mem_dir, "mem_candidate_envfact") == "candidate"
    assert _note_status(mem_dir, "mem_candidate_curated") == "candidate"


def test_soft_deprecate_ages_stale_auto_meta_harness_lessons_only(tmp_path: Path) -> None:
    """Only meta-harness-tagged auto lessons age out; durable custom lesson IDs stay active."""
    mem_dir = tmp_path / ".botex" / "memory"
    _write_note(
        mem_dir,
        "lesson_auto_old",
        title="Old auto lesson",
        body="Auto-generated meta-harness lesson.",
        kind="lesson",
        status="active",
        tags=["meta-harness", "lesson"],
        timestamp=_iso_days_ago(70),
    )
    _write_note(
        mem_dir,
        "lesson_devin_acp_write_newlines",
        title="Durable custom lesson",
        body="Agent-authored durable lesson.",
        kind="lesson",
        status="active",
        tags=["lesson"],
        timestamp=_iso_days_ago(70),
    )
    _write_note(
        mem_dir,
        "lesson_envfact_old",
        title="Old envfact lesson",
        body="Deterministic environment fact.",
        kind="lesson",
        status="active",
        tags=["meta-harness", "lesson", "envfact"],
        timestamp=_iso_days_ago(70),
    )
    _write_note(
        mem_dir,
        "lesson_auto_young",
        title="Young auto lesson",
        body="Recent auto-generated meta-harness lesson.",
        kind="lesson",
        status="active",
        tags=["meta-harness", "lesson"],
        timestamp=_iso_days_ago(30),
    )
    memory.sync_memory_index(mem_dir)

    res = soft_deprecate_stale_notes(str(tmp_path), scope="local", dry_run=False)
    assert res["stale_auto_lessons"] == 1
    assert _note_status(mem_dir, "lesson_auto_old") == "deprecated"
    assert _note_status(mem_dir, "lesson_devin_acp_write_newlines") == "active"
    assert _note_status(mem_dir, "lesson_envfact_old") == "active"
    assert _note_status(mem_dir, "lesson_auto_young") == "active"


def test_context_recency_multiplier_bounds_and_exemptions() -> None:
    now = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)

    def _ts(days_ago: float) -> str:
        return (now - timedelta(days=days_ago)).isoformat()

    assert (
        memory._context_recency_multiplier({"kind": "context", "timestamp": _ts(30)}, now_dt=now)
        == 1.0
    )
    assert (
        memory._context_recency_multiplier({"kind": "context", "timestamp": _ts(90)}, now_dt=now)
        == 1.0
    )
    assert memory._context_recency_multiplier(
        {"kind": "context", "timestamp": _ts(180)}, now_dt=now
    ) == pytest.approx(0.85, abs=1e-6)
    assert memory._context_recency_multiplier(
        {"kind": "context", "timestamp": _ts(400)}, now_dt=now
    ) == pytest.approx(0.70, abs=1e-6)

    # Non-context kinds are never decayed
    for kind in ("decision", "lesson", "belief", "heuristic", "handoff"):
        assert (
            memory._context_recency_multiplier({"kind": kind, "timestamp": _ts(400)}, now_dt=now)
            == 1.0
        )

    # Protected flags and tags are exempt
    assert (
        memory._context_recency_multiplier(
            {"kind": "context", "timestamp": _ts(400), "compiled_truth": True}, now_dt=now
        )
        == 1.0
    )
    for tag in ("human-curated", "swarm-constitution", "#pinned", "frozen"):
        assert (
            memory._context_recency_multiplier(
                {"kind": "context", "timestamp": _ts(400), "tags": [tag]}, now_dt=now
            )
            == 1.0
        )

    # Missing or unparseable timestamp never penalizes
    assert memory._context_recency_multiplier({"kind": "context"}, now_dt=now) == 1.0
    assert (
        memory._context_recency_multiplier({"kind": "context", "timestamp": "bad-ts"}, now_dt=now)
        == 1.0
    )


def test_search_memory_ranks_fresh_context_above_stale_context(tmp_path: Path) -> None:
    mem_dir = tmp_path / ".botex" / "memory"
    now = datetime.now(timezone.utc)
    stale_ts = (now - timedelta(days=200)).isoformat()
    fresh_ts = (now - timedelta(days=1)).isoformat()

    text = "Deployment architecture notes for alpha service"
    _write_note(
        mem_dir,
        "mem_ctx_stale",
        title="Alpha architecture",
        body=text,
        kind="context",
        timestamp=stale_ts,
    )
    _write_note(
        mem_dir,
        "mem_ctx_fresh",
        title="Alpha architecture",
        body=text,
        kind="context",
        timestamp=fresh_ts,
    )
    memory.sync_memory_index(mem_dir)

    res = memory.search_memory(
        workspace_dir=str(tmp_path),
        scope="local",
        query="Deployment architecture alpha",
    )
    assert res["ok"] is True
    ids = [m["id"] for m in res["memories"]]
    assert ids[:2] == ["mem_ctx_fresh", "mem_ctx_stale"]

    # When the 200-day note is compiled_truth=True, it must NOT be penalized below its RRF score.
    _write_note(
        mem_dir,
        "mem_ctx_stale",
        title="Alpha architecture",
        body=text + " deployment architecture alpha canonical",
        kind="context",
        timestamp=stale_ts,
        compiled_truth=True,
    )
    memory.sync_memory_index(mem_dir)
    res_truth = memory.search_memory(
        workspace_dir=str(tmp_path),
        scope="local",
        query="Deployment architecture alpha",
    )
    assert res_truth["ok"] is True
    assert (
        memory._context_recency_multiplier(
            next(m for m in res_truth["memories"] if m["id"] == "mem_ctx_stale")
        )
        == 1.0
    )
    assert res_truth["memories"][0]["id"] == "mem_ctx_stale"


def test_soft_deprecate_expires_decision_boundary_origin_and_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem_dir = tmp_path / ".botex" / "memory"
    boundary_ts = _parse_expires_ts("2026-06-01")
    assert boundary_ts is not None

    _write_note(
        mem_dir,
        "mem_exp_decision",
        title="Time-boxed decision",
        body="Temporary decision with explicit expiry.",
        kind="decision",
        expires="2026-05-31",
    )
    _write_note(
        mem_dir,
        "mem_exp_exact",
        title="Boundary expiry",
        body="Expires exactly at ref_now.",
        kind="context",
        expires="2026-06-01",
    )
    _write_note(
        mem_dir,
        "mem_exp_human_origin",
        title="Human origin note",
        body="Protected by origin=human.",
        kind="context",
        origin="human",
        expires="2020-01-01",
    )
    memory.sync_memory_index(mem_dir)

    res = soft_deprecate_stale_notes(
        str(tmp_path), scope="local", dry_run=False, now_ts=boundary_ts
    )
    assert res["expired_notes"] == 1
    assert _note_status(mem_dir, "mem_exp_decision") == "deprecated"
    assert _note_status(mem_dir, "mem_exp_exact") == "active"
    assert _note_status(mem_dir, "mem_exp_human_origin") == "active"

    # Failed set_memory_status must not inflate expired_notes
    _write_note(
        mem_dir,
        "mem_exp_fail",
        title="Will fail write",
        body="Simulates write failure.",
        kind="context",
        expires="2020-01-01",
    )
    monkeypatch.setattr(memory, "set_memory_status", lambda *a, **kw: False)
    res_fail = soft_deprecate_stale_notes(
        str(tmp_path), scope="local", dry_run=False, now_ts=boundary_ts
    )
    assert res_fail["expired_notes"] == 0
    assert _note_status(mem_dir, "mem_exp_fail") == "active"


def test_protected_tag_sets_stay_aligned() -> None:
    assert _STALENESS_PROTECTED <= memory._RECENCY_DECAY_PROTECTED_TAGS
