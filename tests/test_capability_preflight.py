# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)

from types import SimpleNamespace

from botex.core.capability_preflight import (
    preflight_result_payload,
    preflight_task_capabilities,
)
from botex.core.tool_executor import LocalToolExecutor, edge_executor_capability_ceiling


def _cfg(exec_enabled: bool = False) -> dict:
    return {
        "exec": {
            "enabled": exec_enabled,
            "allowlist": ["pytest"],
            "deny_args": ["pytest --forbidden"],
        }
    }


def test_readonly_verify_command_missing_exec_zero_cost_payload():
    res = preflight_task_capabilities(mode="readonly", verify_command="pytest -q", config=_cfg())
    assert not res.ok
    assert res.status == "CONFIG_ERROR"
    assert res.failure_kind == "capability_missing"
    assert res.error_code == "capability_missing"
    assert res.missing_capabilities == ("exec",)
    payload = preflight_result_payload(res, task_id="t1")
    assert payload["cost_usd"] == 0.0
    assert payload["prompt_tokens"] == 0
    assert payload["completion_tokens"] == 0
    assert payload["files_touched"] == []
    assert payload["steps"] == 0


def test_edit_verify_command_exec_master_switch_disabled():
    res = preflight_task_capabilities(mode="edit", verify_command="pytest -q", config=_cfg())
    assert not res.ok
    assert res.missing_capabilities == ("exec",)


def test_full_verify_command_exec_master_switch_disabled():
    res = preflight_task_capabilities(mode="full", verify_command="pytest -q", config=_cfg())
    assert not res.ok
    assert res.missing_capabilities == ("exec",)


def test_full_verify_command_policy_valid_passes_when_exec_enabled():
    res = preflight_task_capabilities(
        mode="full", verify_command="pytest -q", config=_cfg(exec_enabled=True)
    )
    assert res.ok


def test_full_verify_command_policy_invalid_fails_before_ok():
    res = preflight_task_capabilities(
        mode="full",
        verify_command="pytest --forbidden",
        config=_cfg(exec_enabled=True),
    )
    assert not res.ok
    assert res.error_code == "invalid_verify_command"
    assert res.failure_kind == "security_or_policy_block"


def test_output_path_write_requirement():
    denied = preflight_task_capabilities(mode="readonly", output_path="out.md", config=_cfg())
    assert not denied.ok
    assert denied.missing_capabilities == ("write",)
    allowed = preflight_task_capabilities(mode="edit", output_path="out.md", config=_cfg())
    assert allowed.ok


def test_requires_exec_and_tdd_require_exec_but_build_resolver_does_not():
    explicit = preflight_task_capabilities(mode="edit", requires_exec=True, config=_cfg())
    assert not explicit.ok
    assert explicit.missing_capabilities == ("exec",)

    tdd = preflight_task_capabilities(mode="edit", recipe="tdd", config=_cfg())
    assert not tdd.ok
    assert tdd.missing_capabilities == ("exec",)

    build = preflight_task_capabilities(mode="edit", recipe="build-resolver", config=_cfg())
    assert build.ok


def test_edge_requires_exec_enforces_advertised_ceiling():
    base = {"mode": "full", "requires_exec": True, "config": _cfg(exec_enabled=True)}
    for edge_caps in (
        {},
        {"allow_exec": False, "allowed_tools": ["run_command"]},
        {"allow_exec": True, "allowed_tools": []},
    ):
        res = preflight_task_capabilities(**base, edge_capabilities=edge_caps)
        assert not res.ok
        assert res.missing_capabilities == ("exec",)

    allowed = preflight_task_capabilities(
        **base,
        edge_capabilities={"allow_exec": True, "allowed_tools": ["run_command"]},
    )
    assert allowed.ok


def test_edge_tdd_requires_mutation_tool():
    res = preflight_task_capabilities(
        mode="full",
        recipe="tdd",
        edge_capabilities={"allow_exec": True, "allowed_tools": ["run_command"]},
        config=_cfg(exec_enabled=True),
    )
    assert not res.ok
    assert res.missing_capabilities == ("write",)


def test_edge_verify_command_fails_closed_even_when_exec_is_allowed():
    res = preflight_task_capabilities(
        mode="full",
        verify_command="pytest -q",
        edge_capabilities={"allow_exec": True, "allowed_tools": ["run_command"]},
        config=_cfg(exec_enabled=True),
    )
    assert not res.ok
    assert res.error_code == "edge_verify_unsupported"


def test_edge_output_path_requires_create_file():
    res = preflight_task_capabilities(
        mode="full",
        output_path="out.md",
        edge_capabilities={"allow_exec": True, "allowed_tools": ["apply_patch"]},
        config=_cfg(exec_enabled=True),
    )
    assert not res.ok
    assert res.missing_capabilities == ("write",)


def test_edge_executor_capability_ceiling_identity_and_copy():
    assert edge_executor_capability_ceiling(None) is None
    assert edge_executor_capability_ceiling(LocalToolExecutor()) is None

    advertised = {"allow_exec": True, "allowed_tools": ["run_command"]}
    executor = SimpleNamespace(
        _session=SimpleNamespace(device_id="dev1", workspace_id="ws1", capabilities=advertised)
    )
    ceiling = edge_executor_capability_ceiling(executor)
    assert ceiling == advertised
    assert ceiling is not advertised
    ceiling["allowed_tools"].append("create_file")
    assert advertised["allowed_tools"] == ["run_command"]

    malformed = SimpleNamespace(
        _session=SimpleNamespace(device_id="dev1", workspace_id="ws1", capabilities="bad")
    )
    assert edge_executor_capability_ceiling(malformed) == {}


def test_readonly_without_hard_requirements_passes():
    assert preflight_task_capabilities(mode="readonly", config=_cfg()).ok


def test_edge_verify_truth_table_opt_in_tdd_and_requires_exec():
    ready_caps = {
        "allow_exec": False,
        "allow_edge_verify": True,
        "allowed_tools": ["apply_patch", "create_file", "edge_verify", "edge_rollback"],
    }
    # 1. verify_command allowed when edge_verify_ready (no allow_exec needed)
    res_ok = preflight_task_capabilities(
        mode="edit",
        verify_command="pytest -q",
        edge_capabilities=ready_caps,
        config=_cfg(exec_enabled=True),
    )
    assert res_ok.ok

    # 2. Missing edge_rollback tool => fails closed edge_verify_unsupported
    partial_caps = {
        "allow_edge_verify": True,
        "allowed_tools": ["apply_patch", "create_file", "edge_verify"],
    }
    res_partial = preflight_task_capabilities(
        mode="edit",
        verify_command="pytest -q",
        edge_capabilities=partial_caps,
        config=_cfg(exec_enabled=True),
    )
    assert not res_partial.ok and res_partial.error_code == "edge_verify_unsupported"

    # 3. recipe="tdd" satisfied via opt-in edge_verify without allow_exec (Decision 2)
    res_tdd = preflight_task_capabilities(
        mode="edit",
        recipe="tdd",
        edge_capabilities=ready_caps,
        config=_cfg(exec_enabled=True),
    )
    assert res_tdd.ok

    # 4. recipe="tdd" without allow_edge_verify or allow_exec => capability_missing: exec
    res_tdd_fail = preflight_task_capabilities(
        mode="edit",
        recipe="tdd",
        edge_capabilities={"allow_exec": False, "allowed_tools": ["apply_patch", "create_file"]},
        config=_cfg(exec_enabled=True),
    )
    assert not res_tdd_fail.ok and res_tdd_fail.missing_capabilities == ("exec",)

    # 5. requires_exec=True STILL requires allow_exec + run_command (not satisfied by edge_verify)
    res_req = preflight_task_capabilities(
        mode="edit",
        requires_exec=True,
        edge_capabilities=ready_caps,
        config=_cfg(exec_enabled=True),
    )
    assert not res_req.ok and res_req.missing_capabilities == ("exec",)
