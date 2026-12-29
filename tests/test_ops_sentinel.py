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
    assert saved[0]["project"] == "ops"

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


def test_check_journal_errors_detects_chat_warnings(monkeypatch) -> None:
    from types import SimpleNamespace

    from botex.ops.ops_sentinel import build_sentinel_status_markdown, check_journal_errors

    sample_log = "\n".join(
        [
            "Dec 14 18:00:01 vps botex: WARNING: chat provider error: session=s1 provider=groq model=m status=413 phase=request error_class=provider_error code=request_too_large",
            "Dec 14 18:01:02 vps botex: WARNING: chat preflight error: session=s1 provider=openrouter model=m2 phase=preflight error_class=price_block code=paid_consent_required",
            "Dec 14 18:02:00 vps botex: INFO: healthy request",
        ]
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.subprocess.run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=sample_log, stderr=""),
    )
    res = check_journal_errors()
    assert res["available"] is True
    assert res["error_count"] == 0
    assert res["chat_error_count"] == 2
    assert len(res["chat_error_samples"]) == 2

    md = build_sentinel_status_markdown(
        {
            "overall_status": "HEALTHY",
            "checked_at_utc": "2026-12-14T18:00:00+00:00",
            "stale_after_utc": "2026-12-15T06:00:00+00:00",
            "degraded_checks": [],
            "deploy_drift": {"head": "75c5766", "origin_main": "75c5766", "in_sync": True},
            "providers": {
                "configured_providers": ["groq"],
                "missing_auth_providers": [],
                "recent_runs": 0,
                "recent_errors_by_provider": {},
            },
            "swarm": {"registered_bots": 1, "active_leases": 0},
            "journal": res,
        }
    )
    assert "## Chat Mode Errors (12h)" in md
    assert "Matched chat error lines: `2`" in md


def test_run_ops_sentinel_saves_memory_in_ops_namespace(tmp_path: Path, monkeypatch) -> None:
    from botex.ops.ops_sentinel import OPS_SENTINEL_NAMESPACE

    captured: dict = {}

    def _fake_save_memory(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "memory_id": kwargs.get("memory_id")}

    monkeypatch.setattr("botex.memory.save_memory", _fake_save_memory)
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_deploy_drift",
        lambda ws: {"ok": True, "in_sync": True, "head": "75c5766", "origin_main": "75c5766"},
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_providers_and_recent_errors",
        lambda cfg=None: {
            "configured_providers": ["groq"],
            "missing_auth_providers": [],
            "window_hours": 12.0,
            "recent_runs": 0,
            "recent_errors_by_provider": {},
            "recent_failure_kinds": {},
        },
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_journal_errors",
        lambda: {
            "available": True,
            "error_count": 0,
            "samples": [],
            "chat_error_count": 3,
            "chat_error_samples": ["WARNING: chat provider error: ..."],
        },
    )

    db_path = tmp_path / "swarm.db"
    run_ops_sentinel(
        workspace_dir=str(tmp_path),
        db_path=db_path,
        save_to_vault=True,
        refresh_brief=True,
    )
    assert captured["project"] == OPS_SENTINEL_NAMESPACE
    assert captured["scope"] == "global"
    brief = get_bot_brief(OPS_SENTINEL_SLUG, db_path=db_path)
    assert brief is not None
    assert "chat_errors=3" in brief["content"]


def test_run_ops_sentinel_no_deploy_window_skips_reconciliation(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("BOTEX_DEPLOY_PREV_SHA", raising=False)
    monkeypatch.delenv("BOTEX_DEPLOY_HEAD_SHA", raising=False)
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_deploy_drift",
        lambda ws: {"ok": True, "in_sync": True, "head": "abc1234", "origin_main": "abc1234"},
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_providers_and_recent_errors",
        lambda cfg=None: {
            "configured_providers": ["groq"],
            "missing_auth_providers": [],
            "window_hours": 12.0,
            "recent_runs": 0,
            "recent_errors_by_provider": {},
            "recent_failure_kinds": {},
        },
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_journal_errors",
        lambda: {"available": False, "error_count": 0, "samples": []},
    )
    db_path = tmp_path / "swarm.db"
    res = run_ops_sentinel(
        workspace_dir=str(tmp_path),
        db_path=db_path,
        save_to_vault=False,
        refresh_brief=True,
    )
    assert res["overall_status"] == "HEALTHY"
    assert res["memory_reconciliation"]["state"] == "skipped"
    md = build_sentinel_status_markdown(res)
    assert "memory_reconciliation: pending=0 added=0 overdue=0 state=skipped" in md


def test_run_ops_sentinel_skipped_window_surfaces_persisted_queue_counts(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("BOTEX_DEPLOY_PREV_SHA", raising=False)
    monkeypatch.delenv("BOTEX_DEPLOY_HEAD_SHA", raising=False)
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_deploy_drift",
        lambda ws: {"ok": True, "in_sync": True, "head": "abc1234", "origin_main": "abc1234"},
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_providers_and_recent_errors",
        lambda cfg=None: {
            "configured_providers": ["groq"],
            "missing_auth_providers": [],
            "window_hours": 12.0,
            "recent_runs": 0,
            "recent_errors_by_provider": {},
            "recent_failure_kinds": {},
        },
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_journal_errors",
        lambda: {"available": False, "error_count": 0, "samples": []},
    )
    monkeypatch.setattr(
        "botex.ops.memory_reconciliation.load_queue",
        lambda ws: {
            "metrics": {"pending_count": 42, "overdue_count": 7, "dropped_count": 3},
            "entries": [],
        },
    )
    db_path = tmp_path / "swarm.db"
    res = run_ops_sentinel(
        workspace_dir=str(tmp_path),
        db_path=db_path,
        save_to_vault=False,
        refresh_brief=True,
    )
    assert res["memory_reconciliation"]["state"] == "skipped"
    assert res["memory_reconciliation"]["pending_count"] == 42
    assert res["memory_reconciliation"]["overdue_count"] == 7
    assert res["memory_reconciliation"]["dropped_count"] == 3
    md = build_sentinel_status_markdown(res)
    assert "memory_reconciliation: pending=42 added=0 overdue=7 state=skipped" in md
    brief = get_bot_brief(OPS_SENTINEL_SLUG, db_path=db_path)
    assert brief is not None
    assert "pending=42 added=0 overdue=7 state=skipped" in brief["content"]


def test_run_ops_sentinel_reports_compact_reconciliation_and_no_body(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("BOTEX_DEPLOY_PREV_SHA", "aaa1111")
    monkeypatch.setenv("BOTEX_DEPLOY_HEAD_SHA", "bbb2222")
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_deploy_drift",
        lambda ws: {"ok": True, "in_sync": True, "head": "bbb2222", "origin_main": "bbb2222"},
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_providers_and_recent_errors",
        lambda cfg=None: {
            "configured_providers": ["groq"],
            "missing_auth_providers": [],
            "window_hours": 12.0,
            "recent_runs": 0,
            "recent_errors_by_provider": {},
            "recent_failure_kinds": {},
        },
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_journal_errors",
        lambda: {"available": False, "error_count": 0, "samples": []},
    )
    monkeypatch.setattr(
        "botex.ops.memory_reconciliation.reconcile_deploy_memory",
        lambda ws, b, h, project="": {
            "ok": True,
            "entries_added": 2,
            "entries_updated": 0,
            "pending_count": 2,
            "overdue_count": 0,
            "error": None,
        },
    )
    monkeypatch.setattr(
        "botex.ops.memory_reconciliation.load_queue",
        lambda ws: {
            "entries": [
                {
                    "memory_id": "mem_1",
                    "classification": "probably_stale",
                    "status": "pending",
                    "body": "SECRET_FULL_BODY_MUST_NOT_APPEAR",
                }
            ]
        },
    )
    db_path = tmp_path / "swarm.db"
    res = run_ops_sentinel(
        workspace_dir=str(tmp_path),
        db_path=db_path,
        save_to_vault=False,
        refresh_brief=True,
    )
    # Pending queue items are operational bookkeeping, not a degraded incident.
    assert res["overall_status"] == "HEALTHY"
    md = build_sentinel_status_markdown(res)
    assert "memory_reconciliation: pending=2 added=2 overdue=0 state=ok" in md
    assert "`mem_1` [probably_stale]" in md
    assert "SECRET_FULL_BODY_MUST_NOT_APPEAR" not in md


def test_run_ops_sentinel_isolates_reconciliation_exception(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BOTEX_DEPLOY_PREV_SHA", "aaa1111")
    monkeypatch.setenv("BOTEX_DEPLOY_HEAD_SHA", "bbb2222")
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_deploy_drift",
        lambda ws: {"ok": True, "in_sync": True, "head": "bbb2222", "origin_main": "bbb2222"},
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_providers_and_recent_errors",
        lambda cfg=None: {
            "configured_providers": ["groq"],
            "missing_auth_providers": [],
            "window_hours": 12.0,
            "recent_runs": 0,
            "recent_errors_by_provider": {},
            "recent_failure_kinds": {},
        },
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_journal_errors",
        lambda: {"available": False, "error_count": 0, "samples": []},
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("botex.ops.memory_reconciliation.reconcile_deploy_memory", _boom)
    db_path = tmp_path / "swarm.db"
    res = run_ops_sentinel(
        workspace_dir=str(tmp_path),
        db_path=db_path,
        save_to_vault=False,
        refresh_brief=True,
    )
    assert res["ok"] is True
    assert res["memory_reconciliation"]["state"] == "error"
    assert "memory_reconciliation_error" in res["degraded_checks"]
    assert res["overall_status"] == "DEGRADED"


def test_ops_sentinel_attribution_summary_and_unknown_quota_healthy(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    now_iso = datetime.now(timezone.utc).isoformat()
    sample_records = [
        {
            "timestamp": now_iso,
            "task_id": "t1",
            "chain_id": "ch1",
            "chain_attempt_index": 0,
            "provider": "alpha",
            "model": "alpha/m1",
            "status": "DONE",
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "cost_usd": 0.0,
            "cost_source": "free",
        },
        {
            "timestamp": now_iso,
            "task_id": "t2",
            "chain_id": "ch1",
            "chain_attempt_index": 1,
            "provider": "beta",
            "model": "beta/m2",
            "status": "DONE",
            "prompt_tokens": 200,
            "completion_tokens": 100,
            "cost_usd": 0.01,
            "cost_source": "api_inline",
        },
        "malformed-row",
    ]
    monkeypatch.setattr("botex.providers.analytics.load_analytics", lambda: sample_records)
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_deploy_drift",
        lambda _ws: {"in_sync": True, "head": "abc", "origin_main": "abc"},
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_journal_errors",
        lambda: {"available": False, "error_count": 0, "samples": []},
    )
    db_path = tmp_path / "swarm.db"
    res = run_ops_sentinel(
        workspace_dir=str(tmp_path),
        db_path=db_path,
        cfg={"providers": {}, "secrets": {}},
        save_to_vault=False,
        refresh_brief=False,
    )
    assert res["overall_status"] == "HEALTHY"
    assert res["degraded_checks"] == []
    attr = res["providers"]["attribution"]
    assert attr["schema_version"] == 1
    assert attr["runs"] == 2
    assert attr["done_rate"] == 1.0
    assert attr["fallback_chains"] == 1
    assert attr["multi_attempt_rate"] == 1.0
    assert attr["quota_unknown_ratio"] == 1.0
    assert attr["throttle_observed_count"] == 0
    assert attr["total_tokens"] == 450
    md = build_sentinel_status_markdown(res)
    assert "## Provider Attribution" in md
    section = md.split("## Provider Attribution", 1)[1].split("\n## ", 1)[0]
    section_lines = [line for line in section.splitlines() if line.strip()]
    assert len(section_lines) <= 7


def test_ops_sentinel_attribution_omits_raw_error_text(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from botex.ops.ops_sentinel import check_providers_and_recent_errors

    now_iso = datetime.now(timezone.utc).isoformat()
    sample_records = [
        {
            "timestamp": now_iso,
            "task_id": "t-err",
            "provider": "alpha",
            "model": "alpha/m1",
            "status": "API_ERROR",
            "failure_kind": "provider_rate_limited",
            "summary": "SUPER_SECRET_RAW_ERROR_12345",
        }
    ]
    monkeypatch.setattr("botex.providers.analytics.load_analytics", lambda: sample_records)
    prov = check_providers_and_recent_errors(cfg={"providers": {}, "secrets": {}})
    attr = prov["attribution"]
    assert attr["throttle_observed_count"] == 1
    assert attr["top_provider_failures"][0]["rate_limit_count"] == 1
    assert "SUPER_SECRET_RAW_ERROR_12345" not in repr(attr)
    md = build_sentinel_status_markdown(
        {
            "overall_status": "DEGRADED",
            "providers": prov,
            "deploy_drift": {},
            "swarm": {},
            "journal": {},
        }
    )
    assert "SUPER_SECRET_RAW_ERROR_12345" not in md


def test_collect_ops_log_digest_aggregates_http_and_auth_flow_and_strips_query_secrets(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from botex.ops.ops_sentinel import collect_ops_log_digest

    sample_log = "\n".join(
        [
            '2026-12-24T22:00:01+00:00 vps botex: INFO:     127.0.0.1:54321 - "GET /api/approvals HTTP/1.1" 200 OK',
            '2026-12-24T22:00:02+00:00 vps botex: INFO:     127.0.0.1:54321 - "GET /gate HTTP/1.1" 200 OK',
            '2026-12-24T22:00:03+00:00 vps botex: INFO:     127.0.0.1:54321 - "GET /gate HTTP/1.1" 200 OK',
            '2026-12-24T22:00:04+00:00 vps botex: INFO:     127.0.0.1:54321 - "POST /api/approvals/unfreeze-64dd162837/decide?token=sk-abcdefghijklmnop HTTP/1.1" 403 Forbidden',
            '2026-12-24T22:00:05+00:00 vps botex: INFO:     127.0.0.1:54321 - "POST /api/approvals/unfreeze-64dd162837/decide?token=sk-abcdefghijklmnop HTTP/1.1" 403 Forbidden',
            '2026-12-24T22:00:06+00:00 vps botex: INFO:     127.0.0.1:54321 - "POST /api/approvals/unfreeze-64dd162837/decide?token=sk-abcdefghijklmnop HTTP/1.1" 403 Forbidden',
            '2026-12-24T22:00:07+00:00 vps botex: INFO:     127.0.0.1:54321 - "POST /api/approvals/unfreeze-64dd162837/decide?token=sk-abcdefghijklmnop HTTP/1.1" 403 Forbidden',
        ]
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.subprocess.run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=sample_log, stderr=""),
    )
    res = collect_ops_log_digest(service="botex-cloud", window_minutes=30, min_status=400)
    assert res["ok"] is True
    assert res["available"] is True
    assert res["service"] == "botex-cloud.service"
    assert res["http_4xx_count"] == 4
    assert res["http_5xx_count"] == 0
    assert res["auth_flow"] == {
        "gate_get": 2,
        "gate_post": 0,
        "http_401": 0,
        "http_403": 4,
    }
    assert res["http_routes"] == [
        {
            "method": "POST",
            "path": "/api/approvals/unfreeze-64dd162837/decide",
            "status": 403,
            "count": 4,
            "last_seen": "2026-12-24T22:00:07+00:00",
        }
    ]
    serialized = repr(res)
    assert "?token=" not in serialized
    assert "sk-abcdefghijklmnop" not in serialized
    assert "127.0.0.1:54321" not in serialized


def test_collect_ops_log_digest_rejects_unallowlisted_service_without_subprocess(
    monkeypatch,
) -> None:
    from botex.ops.ops_sentinel import collect_ops_log_digest

    called = {"count": 0}

    def _fail_subprocess(*args, **kwargs):
        called["count"] += 1
        raise AssertionError("subprocess.run must not be called for invalid service")

    monkeypatch.setattr("botex.ops.ops_sentinel.subprocess.run", _fail_subprocess)
    res = collect_ops_log_digest(service="ssh; rm -rf /")
    assert res["ok"] is False
    assert res["error"] == "INVALID_SERVICE"
    assert "botex-cloud" in res["allowed_services"]
    assert called["count"] == 0


def test_collect_ops_log_digest_contains_filter_masks_secrets_and_client_ip(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from botex.ops.ops_sentinel import collect_ops_log_digest

    sample_log = "\n".join(
        [
            "2026-12-24T22:10:00+00:00 vps botex: ERROR: 10.0.0.5:41234 auth failed bearer=Bearer abcdef1234567890xyz123 key=sk-proj1234567890abcdef tok=btx_live_9876543210abcdef",
            '2026-12-24T22:10:01+00:00 vps botex: INFO: 192.168.1.9:55555 - "POST /api/approvals/1/decide?token=sk-proj1234567890abcdef HTTP/1.1" 403 Forbidden',
        ]
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.subprocess.run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=sample_log, stderr=""),
    )
    res = collect_ops_log_digest(contains="auth failed", window_minutes=True, max_samples=5)  # type: ignore[arg-type]
    assert res["ok"] is True
    assert res["window_minutes"] == 30
    assert res["matched_count"] == 1
    assert len(res["matched_lines"]) == 1
    line = res["matched_lines"][0]
    assert "[client]" in line
    assert "10.0.0.5:41234" not in line
    assert "abcdef1234567890xyz123" not in line
    assert "sk-proj1234567890abcdef" not in line
    assert "btx_live_9876543210abcdef" not in line
    assert "[REDACTED]" in line


def test_run_ops_sentinel_degrades_on_http_5xx_not_4xx(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "swarm.db"
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_deploy_drift",
        lambda ws: {"ok": True, "in_sync": True, "head": "abc1234", "origin_main": "abc1234"},
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_providers_and_recent_errors",
        lambda cfg=None: {
            "configured_providers": ["groq"],
            "missing_auth_providers": [],
            "window_hours": 12.0,
            "recent_runs": 0,
            "recent_errors_by_provider": {},
            "recent_failure_kinds": {},
        },
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_journal_errors",
        lambda: {
            "available": True,
            "error_count": 0,
            "samples": [],
            "chat_error_count": 0,
            "chat_error_samples": [],
            "http_4xx_count": 12,
            "http_5xx_count": 0,
            "http_5xx_routes": [],
        },
    )
    res_4xx = run_ops_sentinel(
        workspace_dir=str(tmp_path),
        db_path=db_path,
        save_to_vault=False,
        refresh_brief=True,
    )
    assert res_4xx["overall_status"] == "HEALTHY"
    assert "journal_http_5xx" not in res_4xx["degraded_checks"]
    brief = get_bot_brief(OPS_SENTINEL_SLUG, db_path=db_path)
    assert brief is not None
    assert "http_4xx=12" in brief["content"]
    assert "http_5xx=0" in brief["content"]

    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_journal_errors",
        lambda: {
            "available": True,
            "error_count": 0,
            "samples": [],
            "chat_error_count": 0,
            "chat_error_samples": [],
            "http_4xx_count": 2,
            "http_5xx_count": 3,
            "http_5xx_routes": [
                {
                    "method": "POST",
                    "path": "/api/tasks",
                    "status": 500,
                    "count": 3,
                    "last_seen": "",
                }
            ],
        },
    )
    res_5xx = run_ops_sentinel(
        workspace_dir=str(tmp_path),
        db_path=db_path,
        save_to_vault=False,
        refresh_brief=True,
    )
    assert res_5xx["overall_status"] == "DEGRADED"
    assert "journal_http_5xx" in res_5xx["degraded_checks"]
    md = build_sentinel_status_markdown(res_5xx)
    assert "`4xx=2` | `5xx=3`" in md
    assert "HTTP 500 POST /api/tasks" in md


def _patch_sentinel_baseline(monkeypatch) -> None:
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_deploy_drift",
        lambda ws: {"ok": True, "in_sync": True, "head": "abc1234", "origin_main": "abc1234"},
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_providers_and_recent_errors",
        lambda cfg=None: {
            "configured_providers": ["groq"],
            "missing_auth_providers": [],
            "window_hours": 12.0,
            "recent_runs": 0,
            "recent_errors_by_provider": {},
            "recent_failure_kinds": {},
        },
    )
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_journal_errors",
        lambda: {"available": False, "error_count": 0, "samples": []},
    )


def test_check_catalog_drift_counts_absent_entries(tmp_path: Path) -> None:
    import json

    from botex.ops.ops_sentinel import check_catalog_drift

    report = tmp_path / "catalog_drift.json"
    report.write_text(
        json.dumps(
            {
                "generated_at": 123.0,
                "drift": [
                    {
                        "provider": "openrouter-free",
                        "model_id": "dead/x:free",
                        "present_in_catalog": False,
                    },
                    {
                        "provider": "openrouter-free",
                        "model_id": "live/y:free",
                        "present_in_catalog": True,
                    },
                    {"provider": "nvidia", "model_id": "z", "present_in_catalog": None},
                ],
                "summary": {"drifted": 1},
            }
        ),
        encoding="utf-8",
    )
    res = check_catalog_drift(report_path=report)
    assert res["available"] is True
    assert res["drifted"] == 1

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    assert check_catalog_drift(report_path=corrupt)["drifted"] == 0
    missing = check_catalog_drift(report_path=tmp_path / "missing.json")
    assert missing["available"] is False
    assert missing["drifted"] == 0


def test_run_ops_sentinel_surfaces_catalog_drift(tmp_path: Path, monkeypatch) -> None:
    _patch_sentinel_baseline(monkeypatch)
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_catalog_drift",
        lambda: {"available": True, "drifted": 3, "generated_at": 1.0},
    )
    db_path = tmp_path / "swarm.db"
    res = run_ops_sentinel(
        workspace_dir=str(tmp_path),
        db_path=db_path,
        save_to_vault=False,
        refresh_brief=True,
    )
    assert res["ok"] is True
    assert res["catalog_drift"]["drifted"] == 3
    # Drift is informational — it must not degrade the overall status.
    assert res["overall_status"] == "HEALTHY"
    md = build_sentinel_status_markdown(res)
    assert "drift=3" in md
    brief = get_bot_brief(OPS_SENTINEL_SLUG, db_path=db_path)
    assert brief is not None
    assert "drifted_models=3" in brief["content"]


def test_run_ops_sentinel_catalog_drift_quiet_when_zero(tmp_path: Path, monkeypatch) -> None:
    _patch_sentinel_baseline(monkeypatch)
    monkeypatch.setattr(
        "botex.ops.ops_sentinel.check_catalog_drift",
        lambda: {"available": True, "drifted": 0, "generated_at": 1.0},
    )
    db_path = tmp_path / "swarm.db"
    res = run_ops_sentinel(
        workspace_dir=str(tmp_path),
        db_path=db_path,
        save_to_vault=False,
        refresh_brief=True,
    )
    md = build_sentinel_status_markdown(res)
    assert "Catalog drift" not in md
    assert "`drift=" not in md
    brief = get_bot_brief(OPS_SENTINEL_SLUG, db_path=db_path)
    assert brief is not None
    assert "drifted_models" not in brief["content"]
