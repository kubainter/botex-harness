from __future__ import annotations

from pydantic import TypeAdapter

from server import SubagentTaskResult


def test_subagent_task_result_accepts_null_failure_kind_on_done() -> None:
    adapter = TypeAdapter(SubagentTaskResult)
    payload = {
        "ok": True,
        "task_id": "8cf2b059",
        "status": "DONE",
        "failure_kind": None,
        "summary": "OK",
        "files_touched": [],
        "steps": 1,
        "duration_s": 5.22,
        "cost_usd": 0.00464,
        "lines_added": 0,
        "lines_removed": 0,
        "attempts": [
            {
                "model": "google/gemini-3.1-pro-preview",
                "task_id": "8cf2b059",
                "status": "DONE",
                "failure_kind": None,
                "duration_s": 5.22,
                "cost_usd": 0.00464,
                "rolled_back": False,
                "rollback_verified": None,
                "zdr_enforced": False,
            }
        ],
        "fallback_from": None,
        "zdr_enforced": False,
    }
    validated = adapter.validate_python(payload)
    assert validated["ok"] is True
    assert validated["failure_kind"] is None
    assert validated["attempts"][0]["failure_kind"] is None
    assert validated["attempts"][0]["rollback_verified"] is None


def test_subagent_task_result_accepts_null_rollback_verified_on_api_error() -> None:
    adapter = TypeAdapter(SubagentTaskResult)
    payload = {
        "ok": False,
        "task_id": "230fdfb0",
        "status": "API_ERROR",
        "failure_kind": "provider_policy_denied",
        "message": "Error code: 403",
        "files_touched": [],
        "rollback_verified": None,
        "steps": 1,
        "duration_s": 0.73,
        "cost_usd": 0.0,
    }
    validated = adapter.validate_python(payload)
    assert validated["ok"] is False
    assert validated["failure_kind"] == "provider_policy_denied"
    assert validated["rollback_verified"] is None


def test_subagent_task_result_json_schema_preserves_keys() -> None:
    schema = TypeAdapter(SubagentTaskResult).json_schema()
    props = schema["properties"]
    for key in (
        "ok",
        "task_id",
        "status",
        "failure_kind",
        "rollback_verified",
        "attempts",
        "fallback_from",
    ):
        assert key in props
