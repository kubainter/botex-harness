# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)

from pathlib import Path
from unittest.mock import patch

from botex.core.review_preflight import (
    preflight_review_scope,
    review_preflight_payload,
)


def _cfg(**review_preflight: object) -> dict:
    return {"review_preflight": dict(review_preflight)}


def test_non_review_recipes_ignored():
    files = [f"mod_{i}.py" for i in range(10)]
    for recipe in ("tdd", "", "build-resolver"):
        res = preflight_review_scope(recipe=recipe, files=files, config=_cfg(mode="reject"))
        assert res.ok is True
        assert res.warnings == ()
        assert res.suggested_shards == ()
        assert res.diff_first_hint is False


def test_off_mode_bypasses_checks():
    files = [f"mod_{i}.py" for i in range(10)]
    res = preflight_review_scope(recipe="reviewer", files=files, config=_cfg(mode="off"))
    assert res.ok is True
    assert res.mode == "off"
    assert res.warnings == ()
    assert res.suggested_shards == ()


def test_oversized_warn_mode_edge_skips_local_stat():
    files = [f"f{i}.py" for i in range(8)]
    with patch.object(Path, "stat", side_effect=AssertionError("must not stat edge://")):
        res = preflight_review_scope(
            recipe="security-reviewer",
            files=files,
            workspace_dir="edge://host_a0c38e32/ws_0ed3aef2fe7a",
            allow_git_read=True,
            config=_cfg(),
        )
    assert res.ok is True
    assert res.mode == "warn"
    assert res.status == "OK"
    assert res.warnings
    assert res.total_bytes is None
    assert len(res.suggested_shards) == 3
    flattened = [p for shard in res.suggested_shards for p in shard]
    assert flattened == files


def test_oversized_reject_mode_returns_config_error_and_shards():
    files = [f"f{i}.py" for i in range(8)]
    res = preflight_review_scope(
        recipe="security-reviewer",
        files=files,
        workspace_dir="edge://host/ws",
        allow_git_read=True,
        config=_cfg(mode="reject"),
    )
    assert res.ok is False
    assert res.status == "CONFIG_ERROR"
    assert res.failure_kind == "scope_too_large"
    assert res.error_code == "review_scope_too_large"
    assert len(res.suggested_shards) == 3

    payload = review_preflight_payload(res, task_id="t1")
    assert payload["ok"] is False
    assert payload["error_code"] == "review_scope_too_large"
    assert payload["cost_usd"] == 0.0
    assert payload["prompt_tokens"] == 0
    assert payload["completion_tokens"] == 0
    assert payload["files_touched"] == []
    assert payload["steps"] == 0
    assert [p for shard in payload["suggested_shards"] for p in shard] == files


def test_local_byte_budget_isolates_giant_file(tmp_path: Path):
    (tmp_path / "runner.py").write_bytes(b"a" * 180_000)
    (tmp_path / "app.py").write_bytes(b"b" * 50_000)
    (tmp_path / "small.py").write_bytes(b"c" * 2_000)

    res = preflight_review_scope(
        recipe="reviewer",
        files=["small.py", "runner.py", "app.py"],
        workspace_dir=str(tmp_path),
        allow_git_read=True,
        config=_cfg(mode="warn", max_files=4, max_total_bytes=200_000),
    )
    assert res.ok is True
    assert res.total_bytes == 232_000
    assert res.suggested_shards == (("runner.py",), ("app.py", "small.py"))


def test_path_traversal_containment_skips_outside_file(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"x" * 250_000)
    (ws / "ok.py").write_bytes(b"y" * 100)

    res = preflight_review_scope(
        recipe="reviewer",
        files=["ok.py", "../secret.txt"],
        workspace_dir=str(ws),
        allow_git_read=True,
        config=_cfg(mode="reject", max_files=4, max_total_bytes=200_000),
    )
    assert res.ok is True
    assert res.total_bytes == 100
    assert res.suggested_shards == ()


def test_diff_first_hint_cleared_by_allow_git_read():
    no_diff = preflight_review_scope(
        recipe="reviewer",
        files=["a.py"],
        allow_git_read=False,
        allow_exec=False,
        config=_cfg(),
    )
    assert no_diff.diff_first_hint is True
    assert any("git diff" in w for w in no_diff.warnings)

    with_git = preflight_review_scope(
        recipe="reviewer",
        files=["a.py"],
        allow_git_read=True,
        allow_exec=False,
        config=_cfg(),
    )
    assert with_git.diff_first_hint is False
    assert not any("git diff" in w for w in with_git.warnings)


def test_unknown_mode_normalizes_statically_to_warn():
    files = [f"f{i}.py" for i in range(6)]
    res = preflight_review_scope(
        recipe="reviewer",
        files=files,
        workspace_dir="edge://host/ws",
        config=_cfg(mode="bogus; DROP TABLE"),
    )
    assert res.mode == "warn"
    assert res.ok is True
    assert len(res.suggested_shards) == 2
