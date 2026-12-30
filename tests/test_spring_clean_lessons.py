# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Unit tests for scripts/spring_clean_lessons.py (Plan 176 Step 3)."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from botex.memory import memory  # noqa: E402
from scripts import spring_clean_lessons  # noqa: E402

HEALTHY_LESSON = (
    "Always run the full pytest suite before merging any patch so memory "
    "vault indexing regressions are caught early in CI."
)
TAUTOLOGY_LESSON = "Model corrected patch syntax in subsequent turn"


def _seed_vault(tmp_path, monkeypatch):
    """Seed isolated local + global lesson notes; return (local_dir, global_dir, ids)."""
    local_dir = tmp_path / "workspace"
    local_dir.mkdir(parents=True)
    global_dir = tmp_path / "global_memory"
    monkeypatch.setattr(memory, "get_global_memory_dir", lambda: global_dir)
    monkeypatch.setattr(memory, "get_swarm_memory_dir", lambda: None)

    def _save(
        title, *, scope="local", status="active", content=HEALTHY_LESSON, tags=None, origin="botex"
    ):
        res = memory.save_memory(
            workspace_dir=str(local_dir),
            title=title,
            content=content,
            kind="lesson",
            tags=list(tags or []),
            origin=origin,
            scope=scope,
            status=status,
        )
        assert res.get("ok"), res
        return str(res["id"])

    ids = {}
    # 1. Active engine noise -> legacy_engine_noise
    ids["engine_noise"] = _save(
        "Model nemotron failed with MAX_TURNS",
        content="Switched to fallback model",
    )
    # 2. Candidate tautology -> legacy_engine_noise
    ids["tautology"] = _save(
        "Lesson: patch syntax follow-up",
        status="candidate",
        content=TAUTOLOGY_LESSON,
    )
    # 3. Protected origin/tags -> protected
    ids["protected"] = _save(
        "Human curated deployment invariant",
        origin="human",
        tags=["human-curated"],
    )
    # 4. envfact lesson -> protected
    ids["envfact"] = _save("Environment fact about proxy", tags=["envfact"])
    # 5. Genuine global candidate -> stranded_global_candidate
    ids["global_candidate"] = _save(
        "Global candidate lesson on retries",
        scope="global",
        status="candidate",
    )
    # 6. Healthy active lesson -> healthy
    ids["healthy"] = _save("Verify pytest suite before merge")
    return local_dir, global_dir, ids


def _status_of(local_dir, global_dir, mid, scope):
    res = memory.read_memory(workspace_dir=str(local_dir), memory_id=mid, scope=scope)
    assert res.get("ok"), res
    return str((res.get("metadata") or {}).get("status") or "")


def _md_file_count(local_mem, global_dir):
    return len(list(local_mem.glob("*.md"))) + len(list(global_dir.glob("*.md")))


def test_spring_clean_lessons_dry_run_and_apply(tmp_path, monkeypatch, capsys):
    local_dir, global_dir, ids = _seed_vault(tmp_path, monkeypatch)
    local_mem = local_dir / ".botex" / "memory"
    files_before = _md_file_count(local_mem, global_dir)
    assert files_before == 6

    # --- Classification buckets ---
    result = spring_clean_lessons.classify_lessons(workspace_dir=str(local_dir), scope="all")
    assert result.get("ok"), result
    buckets = {name: {item["id"] for item in items} for name, items in result["buckets"].items()}
    assert buckets["legacy_engine_noise"] == {ids["engine_noise"], ids["tautology"]}
    assert buckets["protected"] == {ids["protected"], ids["envfact"]}
    assert buckets["stranded_global_candidate"] == {ids["global_candidate"]}
    assert buckets["healthy"] == {ids["healthy"]}
    assert buckets["local_candidate"] == set()

    # --- Dry run modifies 0 files and 0 statuses ---
    rc = spring_clean_lessons.main(["--workspace-dir", str(local_dir), "--dry-run"])
    assert rc == 0
    assert _md_file_count(local_mem, global_dir) == files_before
    for key, scope in (
        ("engine_noise", "local"),
        ("tautology", "local"),
        ("protected", "local"),
        ("envfact", "local"),
        ("healthy", "local"),
        ("global_candidate", "global"),
    ):
        expected = "candidate" if key in ("tautology", "global_candidate") else "active"
        assert _status_of(local_dir, global_dir, ids[key], scope) == expected

    # --- --apply WITHOUT --confirm-soft-deprecate: exit 2, nothing modified ---
    capsys.readouterr()
    rc = spring_clean_lessons.main(["--workspace-dir", str(local_dir), "--apply"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "--confirm-soft-deprecate" in err
    assert _md_file_count(local_mem, global_dir) == files_before
    assert _status_of(local_dir, global_dir, ids["engine_noise"], "local") == "active"
    assert _status_of(local_dir, global_dir, ids["tautology"], "local") == "candidate"

    # --- --apply --confirm-soft-deprecate: soft-deprecate ONLY legacy_engine_noise ---
    rc = spring_clean_lessons.main(
        ["--workspace-dir", str(local_dir), "--apply", "--confirm-soft-deprecate"]
    )
    assert rc == 0
    # Zero destruction: every .md file remains on disk.
    assert _md_file_count(local_mem, global_dir) == files_before
    assert _status_of(local_dir, global_dir, ids["engine_noise"], "local") == "deprecated"
    assert _status_of(local_dir, global_dir, ids["tautology"], "local") == "deprecated"
    for key in ("protected", "envfact", "healthy"):
        assert _status_of(local_dir, global_dir, ids[key], "local") == "active"
    assert _status_of(local_dir, global_dir, ids["global_candidate"], "global") == "candidate"


def test_render_report_is_deterministic_and_masks_titles(tmp_path, monkeypatch):
    local_dir, _global_dir, ids = _seed_vault(tmp_path, monkeypatch)
    result = spring_clean_lessons.classify_lessons(workspace_dir=str(local_dir), scope="all")
    assert result.get("ok"), result

    report_a = spring_clean_lessons.render_report(result)
    report_b = spring_clean_lessons.render_report(result)
    assert report_a == report_b

    apply_report = spring_clean_lessons.render_report(
        result, apply=True, deprecated_ids=[ids["engine_noise"], ids["tautology"]]
    )
    assert "APPLY" in apply_report
    assert ids["engine_noise"] in apply_report
    assert ids["tautology"] in apply_report
    # Titles are masked and truncated to 100 chars.
    for line in apply_report.splitlines():
        if line.startswith("| local |") or line.startswith("| global |"):
            assert len(line.split("|")[-2].strip()) <= 100
