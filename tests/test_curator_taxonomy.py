# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from botex.memory import memory
from botex.ops.curator import tag_taxonomy, tasks


def _write_note(
    mem_dir: Path,
    memory_id: str,
    *,
    kind: str = "handoff",
    status: str = "active",
    tags: list[str] | None = None,
    project: str = "",
    origin: str = "agent",
    compiled_truth: bool = False,
    age_days: int = 0,
    body: str = "Body text.",
) -> Path:
    ts = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat()
    meta = {
        "id": memory_id,
        "title": f"Title {memory_id}",
        "kind": kind,
        "status": status,
        "tags": tags or [],
        "timestamp": ts,
        "origin": origin,
    }
    if project:
        meta["project"] = project
    if compiled_truth:
        meta["compiled_truth"] = True
    p = mem_dir / f"{memory_id}.md"
    p.write_text(memory._serialize_frontmatter(meta, body), encoding="utf-8")
    if age_days > 0:
        old_ts = (datetime.now(timezone.utc) - timedelta(days=age_days)).timestamp()
        os.utime(p, (old_ts, old_ts))
    return p


def test_canonicalize_tags_aliases_and_project_extraction():
    tags, project = tag_taxonomy.canonicalize_tags(
        [
            "Oracle-VPS",
            "task_report",
            "ws:acme-panel",
            "path:botex/ops",
            "vps",
            "context_guard",
        ]
    )
    assert tags == ["vps", "task-receipt", "path:botex/ops", "context-guard"]
    assert project == "acme-panel"

    tags2, project2 = tag_taxonomy.canonicalize_tags(
        ["project:other", "botex_cloud"],
        project="existing-proj",
    )
    assert tags2 == ["botex"]
    assert project2 == "existing-proj"


def test_normalize_vault_tags_skips_frozen_and_updates_frontmatter(tmp_path: Path):
    mem_dir = tmp_path / ".botex" / "memory"
    mem_dir.mkdir(parents=True)

    normal_p = _write_note(
        mem_dir,
        "note_normal",
        tags=["Oracle-VPS", "task_report", "ws:alpha"],
        project="",
    )
    frozen_p = _write_note(
        mem_dir,
        "note_frozen",
        tags=["Oracle-VPS", "frozen"],
        project="",
    )

    dry_stats = tag_taxonomy.normalize_vault_tags(str(tmp_path), scope="local", dry_run=True)
    assert dry_stats == {
        "scanned": 2,
        "updated": 1,
        "tags_normalized": 1,
        "projects_inferred": 1,
    }
    meta_before, _ = memory._parse_frontmatter(normal_p.read_text(encoding="utf-8"))
    assert "Oracle-VPS" in meta_before["tags"]

    stats = tag_taxonomy.normalize_vault_tags(str(tmp_path), scope="local", dry_run=False)
    assert stats == {
        "scanned": 2,
        "updated": 1,
        "tags_normalized": 1,
        "projects_inferred": 1,
    }

    meta_after, _ = memory._parse_frontmatter(normal_p.read_text(encoding="utf-8"))
    assert meta_after["tags"] == ["vps", "task-receipt"]
    assert meta_after["project"] == "alpha"

    meta_frozen, _ = memory._parse_frontmatter(frozen_p.read_text(encoding="utf-8"))
    assert meta_frozen["tags"] == ["Oracle-VPS", "frozen"]


def test_soft_deprecate_stale_receipts_and_superseded_handoffs(tmp_path: Path):
    mem_dir = tmp_path / ".botex" / "memory"
    mem_dir.mkdir(parents=True)

    old_receipt = _write_note(
        mem_dir,
        "mem_receipt_old",
        kind="handoff",
        tags=["task-receipt"],
        age_days=30,
    )
    old_handoff = _write_note(
        mem_dir,
        "mem_handoff_old",
        kind="handoff",
        project="swarm",
        tags=["vps", "security"],
        age_days=60,
    )
    _write_note(
        mem_dir,
        "mem_handoff_new",
        kind="handoff",
        project="swarm",
        tags=["vps", "security", "audit"],
        age_days=2,
    )
    old_unique = _write_note(
        mem_dir,
        "mem_unique_old",
        kind="context",
        project="swarm",
        tags=["unique-topic-only"],
        age_days=60,
    )
    old_decision = _write_note(
        mem_dir,
        "mem_decision_old",
        kind="decision",
        project="swarm",
        tags=["vps", "security"],
        age_days=90,
    )
    old_truth = _write_note(
        mem_dir,
        "mem_truth_old",
        kind="context",
        project="swarm",
        tags=["vps", "security"],
        compiled_truth=True,
        age_days=90,
    )

    stats = tag_taxonomy.soft_deprecate_stale_notes(str(tmp_path), scope="local")
    assert stats["deprecated_receipts"] == 1
    assert stats["superseded_handoffs"] == 1
    assert stats["needs_review_count"] == 1

    m_rec, _ = memory._parse_frontmatter(old_receipt.read_text(encoding="utf-8"))
    assert m_rec["status"] == "deprecated"

    m_h, _ = memory._parse_frontmatter(old_handoff.read_text(encoding="utf-8"))
    assert m_h["status"] == "superseded"
    assert m_h["superseded_by"] == "mem_handoff_new"

    m_uniq, _ = memory._parse_frontmatter(old_unique.read_text(encoding="utf-8"))
    assert m_uniq["status"] == "active"

    m_dec, _ = memory._parse_frontmatter(old_decision.read_text(encoding="utf-8"))
    assert m_dec["status"] == "active"

    m_truth, _ = memory._parse_frontmatter(old_truth.read_text(encoding="utf-8"))
    assert m_truth["status"] == "active"


def test_curator_tasks_registered():
    by_name = {t.name: t for t in tasks.DEFAULT_TASKS}
    assert "tag_taxonomy_sync" in by_name
    assert "staleness_hygiene" in by_name
    assert by_name["tag_taxonomy_sync"].interval_s == 86400.0
    assert by_name["staleness_hygiene"].interval_s == 86400.0
