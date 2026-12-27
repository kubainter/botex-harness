# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Plan 150: mode/recipe-gated skill triage and taxonomy accuracy.

Regression matrix for the arena finding that `mode="readonly"` runs logged
`plans-status-synthesis`/`tdd-verification` in `applied_skills` despite both
being inapplicable to read-only audits.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"


def _names(matched):
    return {str(s.get("name") or "") for s in matched}


def test_readonly_reviewer_excludes_exec_and_explicit_only_skills():
    """readonly + reviewer recipe: exec-requiring and explicit-only skills stay out."""
    from botex.skills.skills import triage_skills_for_task

    matched = triage_skills_for_task(
        task="Review the test suite for coverage gaps",
        files=["tests/test_foo.py"],
        taxonomy="analysis",
        max_skills=10,
        skills_dir=SKILLS_DIR,
        mode="readonly",
        recipe="reviewer",
        allow_exec=False,
    )
    names = _names(matched)
    assert "tdd-verification" not in names
    assert "plans-status-synthesis" not in names


def test_full_mode_with_exec_includes_tdd_verification():
    from botex.skills.skills import triage_skills_for_task

    matched = triage_skills_for_task(
        task="fix failing tests",
        files=["tests/test_botex.py"],
        taxonomy="test",
        max_skills=10,
        skills_dir=SKILLS_DIR,
        mode="full",
        allow_exec=True,
    )
    assert "tdd-verification" in _names(matched)


def test_edit_mode_without_exec_excludes_tdd_verification():
    from botex.skills.skills import triage_skills_for_task

    matched = triage_skills_for_task(
        task="fix failing tests",
        files=["tests/test_botex.py"],
        taxonomy="test",
        max_skills=10,
        skills_dir=SKILLS_DIR,
        mode="edit",
        allow_exec=False,
    )
    assert "tdd-verification" not in _names(matched)


def test_explicit_mention_does_not_override_autoinject_false():
    """`autoinject: false` skips the skill even when explicitly named in the task."""
    from botex.skills.skills import triage_skills_for_task

    matched = triage_skills_for_task(
        task="run plans-status-synthesis on this repo",
        files=[],
        taxonomy="analysis",
        max_skills=10,
        skills_dir=SKILLS_DIR,
        mode="readonly",
    )
    assert "plans-status-synthesis" not in _names(matched)


def test_modeless_call_keeps_legacy_ungated_triage():
    """Backward compat: callers omitting `mode` are not `requires_exec`-gated,
    but `autoinject: false` still applies."""
    from botex.skills.skills import triage_skills_for_task

    matched = triage_skills_for_task(
        task="fix failing tests",
        files=["tests/test_botex.py"],
        taxonomy="test",
        max_skills=10,
        skills_dir=SKILLS_DIR,
    )
    names = _names(matched)
    assert "tdd-verification" in names
    assert "plans-status-synthesis" not in names


def test_recipe_and_leading_verb_taxonomy_classification():
    from botex.core.meta_harness import classify_task_taxonomy

    assert classify_task_taxonomy("Review docker bug test", recipe="reviewer") == "analysis"
    assert classify_task_taxonomy("Audit docker config for bug") == "analysis"
    assert classify_task_taxonomy("Fix failing docker test") != "analysis"
    assert (
        classify_task_taxonomy("Fix failing docker test", recipe="security-reviewer") == "analysis"
    )
    # Non-analysis recipes keep the legacy keyword pipeline.
    assert classify_task_taxonomy("Deploy systemd services to vps", recipe="tdd") == "infra"


def test_engine_fallback_never_fabricates_applied_skills(tmp_path):
    """Absent `applied_skills` defaults to [] — post-hoc re-triage is forbidden."""
    import botex.engine as engine

    async def fake_impl(*args, **kwargs):
        return {"ok": True, "status": "DONE", "task_id": "t150a", "files_touched": []}

    async def _run():
        with patch.object(engine, "_run_botex_task_once_impl", side_effect=fake_impl):
            return await engine._run_botex_task_once(
                "audit plans-status-synthesis and tdd-verification on tests/test_x.py",
                ["tests/test_x.py"],
                str(tmp_path),
                "m1",
                mode="readonly",
            )

    result = asyncio.run(_run())
    assert result["applied_skills"] == []


def test_engine_fallback_reports_only_injected_skills(tmp_path):
    """Skills genuinely injected during the attempt propagate via contrastive_out."""
    import botex.engine as engine

    async def fake_impl(*args, **kwargs):
        ct_out = kwargs.get("contrastive_out")
        if isinstance(ct_out, dict):
            ct_out["applied_skills"] = ["code-review"]
        return {"ok": False, "status": "ABORTED", "task_id": "t150b"}

    async def _run():
        with patch.object(engine, "_run_botex_task_once_impl", side_effect=fake_impl):
            return await engine._run_botex_task_once(
                "review code", [], str(tmp_path), "m1", mode="readonly"
            )

    result = asyncio.run(_run())
    assert result["applied_skills"] == ["code-review"]
