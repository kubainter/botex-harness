# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Contract tests for proposal-gated deep research and thin voice client (Plan 130)."""

from __future__ import annotations

import ast
import json
import re
import sqlite3
from pathlib import Path

import pytest

import botex.core.deep_research as deep_research
from botex.core.deep_research import (
    DEEP_RESEARCH_ORIGIN,
    MAX_OSD_SUMMARY_CHARS,
    run_deep_research,
)


def _seed_workspace(root: Path) -> None:
    docs = root / "docs"
    plans = root / "plans"
    docs.mkdir(parents=True)
    plans.mkdir(parents=True)
    (docs / "mesh.md").write_text(
        "# Mesh Architecture\n\nQuantum mesh routing uses bounded hops and cited local evidence.\n",
        encoding="utf-8",
    )
    (plans / "mesh-plan.md").write_text(
        "# Mesh Plan\n\nThe quantum mesh routing rollout keeps human review mandatory.\n",
        encoding="utf-8",
    )


def test_deep_research_writes_only_proposal_artifact_and_pending_hitl_row(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    secret = "sk-abcdefghijklmnopqrstuvwxyz"

    def recall_fn(query: str):
        return [
            {
                "memory_id": "mem_mesh",
                "title": "Prior mesh decision",
                "content": f"Quantum mesh routing recall note with api_key={secret}",
            }
        ]

    def fetch_fn(url: str) -> str:
        if "bad" in url:
            raise RuntimeError("fetch failed")
        return (
            "<html><head><title>Quantum Mesh Paper</title></head>"
            "<body>Quantum mesh routing web evidence with citations.</body></html>"
        )

    db_path = tmp_path / ".botex" / "memory" / ".truth_proposals.db"
    result = run_deep_research(
        "quantum mesh routing",
        workspace_root=tmp_path,
        recall_fn=recall_fn,
        fetch_fn=fetch_fn,
        urls=["https://example.com/paper", "https://bad.example.com/"],
        proposal_db_path=db_path,
        max_hops=2,
        max_sources=5,
        max_duration_s=30,
    )

    assert result.status == "completed"
    assert result.slug == "quantum-mesh-routing"
    assert result.artifact_ref.startswith(".botex/proposals/research/quantum-mesh-routing-")
    assert result.artifact_ref.endswith(".md")
    artifact = tmp_path / Path(result.artifact_ref)
    assert artifact.is_file()
    assert artifact.resolve().is_relative_to(
        (tmp_path / ".botex" / "proposals" / "research").resolve()
    )

    assert len(result.osd_summary) <= MAX_OSD_SUMMARY_CHARS
    assert len(result.spoken_summary) <= MAX_OSD_SUMMARY_CHARS
    assert not any(mark in result.spoken_summary for mark in ("*", "#", "`"))
    assert not re.search(r"https?://|www\.", result.spoken_summary, re.IGNORECASE)

    assert 1 <= len(result.citations) <= 5
    sources = {citation.source for citation in result.citations}
    assert "docs/mesh.md" in sources
    assert "https://example.com/paper" in sources
    assert any(source == "memory:mem_mesh" for source in sources)
    report = artifact.read_text(encoding="utf-8")
    assert "## Citations" in report
    assert secret not in report
    assert all(secret not in citation.snippet for citation in result.citations)

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT id, status, applied, sources, prompt_version, model, truth_text "
            "FROM truth_proposals"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    row = rows[0]
    assert row[0] == result.proposal_id
    assert row[1] == "pending"
    assert row[2] == 0
    assert json.loads(row[3]) == [DEEP_RESEARCH_ORIGIN]
    assert row[4] == DEEP_RESEARCH_ORIGIN
    assert row[5] == DEEP_RESEARCH_ORIGIN
    assert "active Memory Vault note" in row[6]

    memory_root = tmp_path / ".botex" / "memory"
    active_notes = list(memory_root.rglob("*.md")) if memory_root.exists() else []
    assert active_notes == []


def test_fetch_url_ssrf_guard_is_used_when_fetch_fn_is_none(tmp_path: Path, monkeypatch) -> None:
    calls = []

    async def fake_fetch_url(url: str, *, net_cfg: dict, max_bytes: int | None = None):
        calls.append((url, dict(net_cfg), max_bytes))
        return {"ok": True, "content": "# Guarded\nSSRF guarded web evidence."}

    monkeypatch.setattr(deep_research, "fetch_url", fake_fetch_url)
    result = run_deep_research(
        "guarded web research",
        workspace_root=tmp_path,
        urls=["https://example.com/guarded"],
        max_hops=1,
        max_sources=2,
    )
    assert len(calls) == 1
    assert calls[0][1]["enabled"] is True
    assert calls[0][1]["policy"] == "caller"
    assert any(citation.source == "https://example.com/guarded" for citation in result.citations)

    monkeypatch.undo()
    private = run_deep_research(
        "private address research",
        workspace_root=tmp_path,
        urls=["http://127.0.0.1/internal"],
        max_hops=1,
        max_sources=2,
    )
    assert all("127.0.0.1" not in citation.source for citation in private.citations)


def test_scan_never_follows_symlinked_secret_files(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    secret_file = tmp_path / "secrets.md"
    secret_file.write_text("BOTEX_TOKEN=secret-value quantum\n", encoding="utf-8")
    try:
        (docs / "linked.md").symlink_to(secret_file)
    except OSError:
        pytest.skip("symlink creation unavailable on this host")
    result = run_deep_research(
        "quantum",
        workspace_root=tmp_path,
        max_hops=1,
        max_sources=2,
    )
    assert result.citations == ()
    report = (tmp_path / Path(result.artifact_ref)).read_text(encoding="utf-8")
    assert "secret-value" not in report


def test_report_write_rejects_symlinked_botex_escape(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (tmp_path / ".botex").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable on this host")
    with pytest.raises(ValueError, match="research_artifact_path_escape"):
        run_deep_research("artifact escape", workspace_root=tmp_path, max_hops=1)
    assert list(outside.rglob("*.md")) == []


def test_bounds_slug_and_tts_clean_output_for_hostile_topic(tmp_path: Path) -> None:
    result = run_deep_research(
        "../../Quantum **Research** https://example.com/#`x`",
        workspace_root=tmp_path,
        max_hops=99,
        max_sources=99,
        max_duration_s=999,
    )
    assert re.fullmatch(r"[a-z0-9-]+", result.slug)
    assert ".." not in result.slug
    assert len(result.citations) <= 8
    assert len(result.osd_summary) <= MAX_OSD_SUMMARY_CHARS
    assert not any(mark in result.spoken_summary for mark in ("*", "#", "`"))
    assert not re.search(r"https?://|www\.", result.spoken_summary, re.IGNORECASE)
    assert (tmp_path / Path(result.artifact_ref)).is_file()


def test_thin_voice_client_and_research_module_import_ast() -> None:
    forbidden_voice_imports = ("botex.mcp_bridge", "botex.core.deep_research")
    for py_file in Path("botex/voice").glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(forbidden_voice_imports)
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(forbidden_voice_imports)

    for module_path in (Path("botex/edge/mcp_assistant.py"), Path("botex/core/deep_research.py")):
        tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("botex.providers", "botex.voice"))
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(("botex.providers", "botex.voice"))

    research_tree = ast.parse(
        Path("botex/core/deep_research.py").read_text(encoding="utf-8"),
        filename="botex/core/deep_research.py",
    )
    for node in ast.walk(research_tree):
        if isinstance(node, ast.Call):
            assert not (isinstance(node.func, ast.Name) and node.func.id == "save_memory")
            assert not (isinstance(node.func, ast.Attribute) and node.func.attr == "save_memory")
