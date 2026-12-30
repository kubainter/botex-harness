# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Unit tests for Plan 176 advisory cross-note consistency audit and Curator wiring."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from botex.memory import memory
from botex.ops.curator import cross_note_audit as cna
from botex.ops.curator.curator_service import CuratorService
from botex.ops.curator.prompts import (
    CROSS_NOTE_AUDIT_SYSTEM_PROMPT,
    RECONCILIATION_TRIAGE_SYSTEM_PROMPT,
    build_cross_note_audit_prompt,
)


def _write_note(
    mem_dir: Path,
    memory_id: str,
    *,
    title: str,
    body: str,
    project: str = "botex",
    kind: str = "lesson",
    status: str = "active",
    tags: list[str] | None = None,
    origin: str = "agent",
    timestamp: str = "2026-12-01T12:00:00+00:00",
    compiled_truth: bool = False,
) -> Path:
    mem_dir.mkdir(parents=True, exist_ok=True)
    meta: dict[str, object] = {
        "schema": memory.SCHEMA_VERSION,
        "id": memory_id,
        "title": title,
        "kind": kind,
        "status": status,
        "project": project,
        "tags": tags or [],
        "origin": origin,
        "timestamp": timestamp,
    }
    if compiled_truth:
        meta["compiled_truth"] = True
    path = mem_dir / f"{memory_id}.md"
    path.write_text(memory._serialize_frontmatter(meta, body), encoding="utf-8")
    return path


def test_select_cross_note_pairs_ranks_same_project_path_and_topic_overlap(tmp_path: Path) -> None:
    mem_dir = tmp_path / ".botex" / "memory"
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)

    # High-score pair: shared path + shared topic + overlapping title tokens
    _write_note(
        mem_dir,
        "lesson_old_auth",
        title="JWT middleware token validation flow",
        body="Old auth guidance.",
        project="botex",
        kind="lesson",
        tags=["path:botex/server/auth.py", "auth", "jwt"],
        timestamp=t0.isoformat(),
    )
    _write_note(
        mem_dir,
        "decision_new_auth",
        title="JWT middleware token validation policy",
        body="New authoritative auth decision.",
        project="botex",
        kind="decision",
        origin="human",  # Protected newer decision is allowed as note_b ground truth!
        tags=["path:botex/server/auth.py", "auth", "jwt", "human-curated"],
        timestamp=(t0 + timedelta(days=5)).isoformat(),
    )

    # Protected older note must NEVER be selected as note_a mutation target
    _write_note(
        mem_dir,
        "lesson_protected_old",
        title="JWT middleware token validation frozen rule",
        body="Protected human note.",
        project="botex",
        kind="lesson",
        origin="human",
        tags=["path:botex/server/auth.py", "auth", "jwt"],
        timestamp=(t0 - timedelta(days=5)).isoformat(),
    )

    # Cross-project note with identical tags must NOT pair with botex notes
    _write_note(
        mem_dir,
        "lesson_other_project",
        title="JWT middleware token validation flow",
        body="Different project.",
        project="other-app",
        kind="lesson",
        tags=["path:botex/server/auth.py", "auth", "jwt"],
        timestamp=(t0 + timedelta(days=2)).isoformat(),
    )

    pairs = cna.select_cross_note_pairs(str(tmp_path), scope="local", max_pairs=10)
    pair_ids = [(a["id"], b["id"]) for a, b in pairs]
    assert pair_ids == [("lesson_old_auth", "decision_new_auth")]

    # Stamp pair into cross_note_seen.json and confirm cooldown_days skips it
    ph = cna.pair_hash(pairs[0][0], pairs[0][1])
    cna._save_seen(str(tmp_path), {ph: time.time()}, now_ts=time.time())
    assert cna.select_cross_note_pairs(str(tmp_path), scope="local", cooldown_days=14) == []
    # Cooldown disabled (0) still returns the pair
    assert len(cna.select_cross_note_pairs(str(tmp_path), scope="local", cooldown_days=0)) == 1


def test_select_cross_note_pairs_scales_under_one_second_for_1000_notes(tmp_path: Path) -> None:
    """Plan 176 STOP guard: selector must stay well under 1s on 1,000 synthetic notes."""
    mem_dir = tmp_path / ".botex" / "memory"
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    for i in range(1000):
        proj = f"proj_{i % 10}"
        topic = f"topic_{i % 25}"
        _write_note(
            mem_dir,
            f"lesson_perf_{i:04d}",
            title=f"Worker caching rule {topic} variant {i}",
            body="Synthetic note body.",
            project=proj,
            tags=[f"path:src/{topic}.py", topic, "caching"],
            timestamp=(t0 + timedelta(minutes=i)).isoformat(),
        )

    started = time.perf_counter()
    pairs = cna.select_cross_note_pairs(str(tmp_path), scope="local", max_pairs=10)
    elapsed = time.perf_counter() - started
    assert len(pairs) == 10
    assert elapsed < 1.0, f"select_cross_note_pairs took {elapsed:.2f}s (> 1.0s limit)"


def test_parse_cross_note_verdict_allowlist_and_date_validation() -> None:
    for rel in ("distinct", "duplicate", "contradicts", "supersedes", "suggest_expires"):
        raw = json.dumps(
            {
                "relation": rel.upper(),
                "target_id": "lesson_01",
                "suggested_expires": "2027-01-15" if rel == "suggest_expires" else "",
                "reason": "Grounded reason with secret sk-1234567890abcdef1234567890.",
            }
        )
        parsed = cna.parse_cross_note_verdict(f"```json\n{raw}\n```")
        assert parsed is not None
        assert parsed["relation"] == rel
        assert parsed["target_id"] == "lesson_01"
        assert "sk-1234567890abcdef1234567890" not in parsed["reason"]

    # Invalid relation rejected
    assert (
        cna.parse_cross_note_verdict(
            json.dumps(
                {
                    "relation": "delete_now",
                    "target_id": "lesson_01",
                    "suggested_expires": "",
                    "reason": "bad",
                }
            )
        )
        is None
    )
    # Impossible calendar date rejected
    assert (
        cna.parse_cross_note_verdict(
            json.dumps(
                {
                    "relation": "suggest_expires",
                    "target_id": "lesson_01",
                    "suggested_expires": "2026-02-30",
                    "reason": "invalid date",
                }
            )
        )
        is None
    )
    # Path traversal target_id rejected
    assert (
        cna.parse_cross_note_verdict(
            json.dumps(
                {
                    "relation": "duplicate",
                    "target_id": "../secret",
                    "suggested_expires": "",
                    "reason": "bad id",
                }
            )
        )
        is None
    )
    assert cna.parse_cross_note_verdict(None) is None
    assert cna.parse_cross_note_verdict("not json") is None


def test_run_cross_note_audit_is_strictly_advisory(tmp_path: Path) -> None:
    mem_dir = tmp_path / ".botex" / "memory"
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    p_a = _write_note(
        mem_dir,
        "lesson_old_port",
        title="Gateway binds port 8000",
        body="Always bind gateway to port 8000.",
        tags=["path:botex/server/server_cloud.py", "gateway", "port"],
        timestamp=t0.isoformat(),
    )
    p_b = _write_note(
        mem_dir,
        "lesson_new_port",
        title="Gateway binds port 8765",
        body="Gateway now binds port 8765 by default.",
        tags=["path:botex/server/server_cloud.py", "gateway", "port"],
        timestamp=(t0 + timedelta(days=3)).isoformat(),
    )
    before_a = p_a.read_bytes()
    before_b = p_b.read_bytes()

    captured_prompts: list[str] = []

    async def _fake_infer(prompt: str) -> str:
        captured_prompts.append(prompt)
        return json.dumps(
            {
                "relation": "contradicts",
                "target_id": "lesson_old_port",
                "suggested_expires": "",
                "reason": "Note A states port 8000 while Note B states port 8765.",
            }
        )

    # Dry-run writes neither advisory nor seen state
    dry_stats = asyncio.run(
        cna.run_cross_note_audit(str(tmp_path), _fake_infer, scope="local", dry_run=True)
    )
    assert dry_stats["pairs_evaluated"] == 1
    assert dry_stats["contradictions"] == 1
    assert dry_stats["advisories_written"] == 0
    assert not (tmp_path / ".botex" / "curator" / "cross_note_advisory.json").exists()
    assert not (tmp_path / ".botex" / "curator" / "cross_note_seen.json").exists()

    # Live run writes advisory JSON & seen JSON while leaving .md files byte-identical
    stats = asyncio.run(
        cna.run_cross_note_audit(str(tmp_path), _fake_infer, scope="local", dry_run=False)
    )
    assert stats["pairs_evaluated"] == 1
    assert stats["contradictions"] == 1
    assert stats["advisories_written"] == 1
    assert p_a.read_bytes() == before_a
    assert p_b.read_bytes() == before_b
    assert "<note_a " in captured_prompts[0] and "</note_a>" in captured_prompts[0]
    assert "<note_b " in captured_prompts[0] and "</note_b>" in captured_prompts[0]

    adv_data = json.loads(
        (tmp_path / ".botex" / "curator" / "cross_note_advisory.json").read_text(encoding="utf-8")
    )
    assert len(adv_data["entries"]) == 1
    assert adv_data["entries"][0]["relation"] == "contradicts"
    assert adv_data["entries"][0]["target_id"] == "lesson_old_port"
    assert adv_data["entries"][0]["status"] == "pending_review"


def test_run_cross_note_audit_bails_on_consecutive_infra_errors(tmp_path: Path) -> None:
    mem_dir = tmp_path / ".botex" / "memory"
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    for i in range(4):
        _write_note(
            mem_dir,
            f"lesson_err_{i}",
            title=f"Retry loop guidance variant {i}",
            body=f"Body {i}",
            tags=["path:botex/core/engine.py", "retry", "engine"],
            timestamp=(t0 + timedelta(days=i)).isoformat(),
        )

    calls = 0

    async def _failing_infer(prompt: str) -> str | None:
        nonlocal calls
        calls += 1
        return None if calls == 1 else "not-valid-json"

    stats = asyncio.run(
        cna.run_cross_note_audit(
            str(tmp_path), _failing_infer, scope="local", max_pairs=6, dry_run=False
        )
    )
    assert calls == 2
    assert stats["infra_errors"] == 2
    assert stats["pairs_evaluated"] == 0
    assert stats["deferred"] == stats["pairs_selected"]
    assert not (tmp_path / ".botex" / "curator" / "cross_note_seen.json").exists()


def test_curator_infer_json_and_beacon_cross_note_stats(tmp_path: Path, monkeypatch) -> None:
    service = CuratorService(workspace_dir=str(tmp_path))
    seen_system_prompts: list[str] = []

    monkeypatch.setattr(service, "_available_provider_lanes", lambda: ["local-bielik"])

    async def _fake_local(prompt: str, *, system_prompt: str = ""):
        seen_system_prompts.append(system_prompt)
        return '{"ok": true}'

    monkeypatch.setattr(service, "_try_local_llm_inference", _fake_local)

    out_reconcile = asyncio.run(service._infer_reconciliation_triage("p1"))
    out_cross = asyncio.run(
        service._infer_curator_json("p2", system_prompt=CROSS_NOTE_AUDIT_SYSTEM_PROMPT)
    )
    assert out_reconcile == '{"ok": true}'
    assert out_cross == '{"ok": true}'
    assert seen_system_prompts == [
        RECONCILIATION_TRIAGE_SYSTEM_PROMPT,
        CROSS_NOTE_AUDIT_SYSTEM_PROMPT,
    ]

    # Prompt builder wraps untrusted bodies and truncates safely
    prompt = build_cross_note_audit_prompt(
        {"id": "a1", "title": "Old", "kind": "lesson", "project": "botex"},
        "x" * 3000,
        {"id": "b1", "title": "New", "kind": "decision", "project": "botex"},
        "y" * 3000,
    )
    assert "<note_a " in prompt and "</note_a>" in prompt
    assert "<note_b " in prompt and "</note_b>" in prompt

    md = service._render_beacon_markdown(
        run_id="run_test_176",
        timestamp_str="2026-12-30 15:00 UTC",
        tier_used="local-bielik",
        duration=4.2,
        health={"total_nodes": 5, "total_edges": 2, "orphans": [], "broken_links": []},
        analysis={
            "cross_note_stats": {
                "pairs_evaluated": 4,
                "duplicates": 1,
                "contradictions": 2,
                "supersessions": 0,
                "expires_suggested": 1,
                "deferred": 0,
            }
        },
    )
    assert "### Higiena Taksonomii i Starzenia Wiedzy" in md
    assert "Cross-note audit:" in md
    assert "pairs_evaluated=**4**" in md
    assert "contradictions=**2**" in md
    assert "expires_suggested=**1**" in md
