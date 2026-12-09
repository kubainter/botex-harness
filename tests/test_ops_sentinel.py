from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from botex.core.swarm_store import get_bot, get_bot_brief
from botex.ops.curator.tasks import DEFAULT_TASKS
from botex.ops.ops_sentinel import (
    OPS_SENTINEL_INTERVAL_S,
    OPS_SENTINEL_MEMORY_ID,
    OPS_SENTINEL_SLUG,
    build_sentinel_status_markdown,
    ensure_ops_sentinel_registered,
    run_ops_sentinel,
)


def test_ops_sentinel_registered_in_default_tasks() -> None:
    tasks = {t.name: t for t in DEFAULT_TASKS}
    assert "ops_sentinel" in tasks
    assert tasks["ops_sentinel"].interval_s == OPS_SENTINEL_INTERVAL_S == 43200.0


def test_ensure_ops_sentinel_registered_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "swarm.db"

    first = ensure_ops_sentinel_registered(db_path=db_path)
    second = ensure_ops_sentinel_registered(db_path=db_path)
    assert first["ok"] is True
    assert second["ok"] is True

    bot = get_bot(OPS_SENTINEL_SLUG, db_path=db_path)
    assert bot is not None
    assert bot["slug"] == OPS_SENTINEL_SLUG
    assert bot["namespace"] == "ops"
    assert bot["status"] == "active"


def test_run_ops_sentinel_healthy_and_upserts_brief(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "swarm.db"

    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_deploy_drift",
        lambda ws: {"ok": True, "in_sync": True, "head": "abc1234", "origin_main": "abc1234"},
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_providers_and_recent_errors",
        lambda cfg=None: {
            "configured_providers": ["vertex", "openrouter"],
            "missing_auth_providers": [],
            "window_hours": 12.0,
            "recent_runs": 5,
            "recent_errors_by_provider": {},
            "recent_failure_kinds": {},
        },
    )

    saved: list[dict] = []

    def _fake_save_memory(**kwargs):
        saved.append(kwargs)
        return {"ok": True, "memory_id": kwargs.get("memory_id", OPS_SENTINEL_MEMORY_ID)}

    from botex import memory as mem_mod

    monkeypatch.setattr(mem_mod, "save_memory", _fake_save_memory)

    res = run_ops_sentinel(workspace_dir=str(tmp_path), db_path=db_path)
    assert res["ok"] is True
    assert res["overall_status"] == "HEALTHY"
    assert res["degraded_checks"] == []
    assert res["memory_id"] == OPS_SENTINEL_MEMORY_ID
    assert len(saved) == 1
    assert saved[0]["memory_id"] == OPS_SENTINEL_MEMORY_ID
    assert saved[0]["scope"] == "global"
    assert saved[0]["project"] == "swarm"

    brief = get_bot_brief(OPS_SENTINEL_SLUG, db_path=db_path)
    assert brief is not None
    assert "HEALTHY" in brief["content"]
    assert "abc1234" in brief["content"]


def test_run_ops_sentinel_detects_degraded_drift_and_errors(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "swarm.db"

    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_deploy_drift",
        lambda ws: {"ok": True, "in_sync": False, "head": "1111111", "origin_main": "2222222"},
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_providers_and_recent_errors",
        lambda cfg=None: {
            "configured_providers": ["vertex"],
            "missing_auth_providers": [],
            "window_hours": 12.0,
            "recent_runs": 3,
            "recent_errors_by_provider": {"vertex": 2},
            "recent_failure_kinds": {"vertex:provider_policy_denied": 2},
        },
    )

    res = run_ops_sentinel(
        workspace_dir=str(tmp_path),
        db_path=db_path,
        save_to_vault=False,
        refresh_brief=True,
    )
    assert res["overall_status"] == "DEGRADED"
    assert "deploy_drift" in res["degraded_checks"]
    assert "provider_errors" in res["degraded_checks"]


def test_build_sentinel_status_markdown_contains_key_sections() -> None:
    now = datetime.now(timezone.utc).isoformat()
    md = build_sentinel_status_markdown(
        {
            "overall_status": "HEALTHY",
            "checked_at_utc": now,
            "stale_after_utc": now,
            "degraded_checks": [],
            "deploy_drift": {"head": "919e9fc", "origin_main": "919e9fc", "in_sync": True},
            "providers": {
                "configured_providers": ["vertex"],
                "missing_auth_providers": [],
                "recent_runs": 4,
                "recent_errors_by_provider": {},
            },
            "swarm": {"registered_bots": 1, "active_leases": 0},
        }
    )
    assert "# Ops Sentinel Status: HEALTHY" in md
    assert "`919e9fc`" in md
    assert "Registered bots: `1`" in md


def test_run_ops_sentinel_flags_journal_errors(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "swarm.db"
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_deploy_drift",
        lambda ws: {"ok": True, "in_sync": True, "head": "abc1234", "origin_main": "abc1234"},
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_providers_and_recent_errors",
        lambda cfg=None: {
            "configured_providers": ["vertex"],
            "missing_auth_providers": [],
            "window_hours": 12.0,
            "recent_runs": 1,
            "recent_errors_by_provider": {},
            "recent_failure_kinds": {},
        },
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_journal_errors",
        lambda: {
            "available": True,
            "error_count": 2,
            "samples": ["pydantic_core.ValidationError: SubagentTaskResult"],
        },
    )

    res = run_ops_sentinel(
        workspace_dir=str(tmp_path),
        db_path=db_path,
        save_to_vault=False,
        refresh_brief=True,
    )
    assert res["overall_status"] == "DEGRADED"
    assert "journal_errors" in res["degraded_checks"]
    brief = get_bot_brief(OPS_SENTINEL_SLUG, db_path=db_path)
    assert brief is not None
    assert "journal_errors=2" in brief["content"]
