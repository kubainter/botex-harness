# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Unit tests for pure reconnect-redispatch eligibility selection."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from botex.core.work_orders import select_redispatch_candidates

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _iso_hours_before(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).isoformat()


def _order(order_id: str = "ord-ok", **overrides) -> dict:
    order = {
        "order_id": order_id,
        "status": "QUEUED",
        "host_id": "host-a",
        "workspace_id": "ws-a",
        "auto_dispatch_on_reconnect": True,
        "created_at": _iso_hours_before(1),
    }
    order.update(overrides)
    return order


def _select(orders, host_id: str = "host-a", workspace_ids=None, **kwargs) -> list[dict]:
    params = {"now": NOW}
    params.update(kwargs)
    return select_redispatch_candidates(
        orders,
        host_id,
        {"ws-a"} if workspace_ids is None else workspace_ids,
        **params,
    )


def test_selects_explicit_opt_in_with_normalized_status_and_stripped_host() -> None:
    order = _order(status="qUeUeD", host_id="  host-a  ")
    assert _select([order], host_id=" host-a ") == [order]


def test_selects_opt_in_from_nested_payload() -> None:
    order = _order()
    order.pop("auto_dispatch_on_reconnect")
    order["payload"] = {"auto_dispatch_on_reconnect": True}
    assert _select([order]) == [order]

    nested_wins = _order(auto_dispatch_on_reconnect=False)
    nested_wins["payload"] = {"auto_dispatch_on_reconnect": True}
    assert _select([nested_wins]) == [nested_wins]


@pytest.mark.parametrize("flag", [False, None, 0, 1, "true", "yes"])
def test_requires_strict_boolean_opt_in(flag) -> None:
    order = _order(auto_dispatch_on_reconnect=flag)
    assert _select([order]) == []


def test_missing_opt_in_is_never_selected() -> None:
    order = _order()
    order.pop("auto_dispatch_on_reconnect")
    assert _select([order]) == []

    payload_without_flag = _order(payload={"unrelated": True})
    payload_without_flag.pop("auto_dispatch_on_reconnect")
    assert _select([payload_without_flag]) == []


@pytest.mark.parametrize(
    "status",
    [
        "PAUSED",
        "CANCELLED",
        "RUNNING",
        "DONE",
        "FAILED",
        "BLOCKED",
        "NEEDS_HUMAN",
        "FENCED",
        "STUCK",
        "TRIAGED",
        "HANDOFF",
        "VERIFYING",
        "UNKNOWN",
        "",
    ],
)
def test_non_queued_statuses_are_excluded(status: str) -> None:
    assert _select([_order(status=status)]) == []


@pytest.mark.parametrize("host_id", ["host-b", "host-a-extra", "", "   "])
def test_wrong_host_id_is_excluded(host_id: str) -> None:
    assert _select([_order(host_id=host_id)]) == []


def test_missing_host_id_is_excluded() -> None:
    order = _order()
    order.pop("host_id")
    assert _select([order]) == []


@pytest.mark.parametrize("workspace_id", ["ws-b", "WS-A", "", "   "])
def test_wrong_workspace_id_is_excluded(workspace_id: str) -> None:
    assert _select([_order(workspace_id=workspace_id)]) == []


def test_missing_workspace_without_fallback_is_excluded() -> None:
    order = _order()
    order.pop("workspace_id")
    assert _select([order]) == []


def test_workspace_fallback_is_accepted_when_workspace_id_is_missing_or_blank() -> None:
    missing = _order(order_id="ord-missing")
    missing.pop("workspace_id")
    missing["workspace"] = "ws-a"
    blank = _order(order_id="ord-blank", workspace_id=" ", workspace="ws-a")
    result = _select([missing, blank])
    assert [order["order_id"] for order in result] == ["ord-blank", "ord-missing"]


def test_workspace_must_be_registered_on_reconnecting_session() -> None:
    order = _order()
    assert select_redispatch_candidates([order], "host-a", {"other-ws"}, now=NOW) == []
    assert select_redispatch_candidates([order], "host-a", [], now=NOW) == []


def test_expired_ttl_is_excluded_and_exact_boundary_is_retained() -> None:
    expired = _order(
        order_id="ord-expired",
        created_at=(NOW - timedelta(hours=24, seconds=1)).isoformat(),
    )
    boundary = _order(
        order_id="ord-boundary",
        created_at=(NOW - timedelta(hours=24)).isoformat(),
    )
    assert _select([expired, boundary], ttl_hours=24.0) == [boundary]


@pytest.mark.parametrize("created_at", [None, "", "not-a-timestamp", "2026-13-40T99:99:99Z"])
def test_missing_or_unparseable_created_at_is_excluded(created_at) -> None:
    order = _order(created_at=created_at)
    assert _select([order]) == []

    missing = _order()
    missing.pop("created_at")
    assert _select([missing]) == []


def test_nonpositive_ttl_disables_age_exclusion() -> None:
    ancient = _order(created_at=(NOW - timedelta(days=3650)).isoformat())
    assert _select([ancient], ttl_hours=0) == [ancient]
    assert _select([ancient], ttl_hours=-1) == [ancient]


def test_z_suffix_and_timezone_offsets_are_compared_as_instants() -> None:
    zulu = _order(order_id="ord-zulu", created_at="2026-12-01T09:00:00Z")
    offset = _order(order_id="ord-offset", created_at="2026-12-01T12:00:00+02:00")
    assert _select([offset, zulu]) == [zulu, offset]


def test_deterministic_created_at_ordering_and_order_id_tie_break() -> None:
    newest = _order(order_id="ord-newest", created_at=_iso_hours_before(1))
    tie_b = _order(order_id="ord-tie-b", created_at=_iso_hours_before(3))
    tie_a = _order(order_id="ord-tie-a", created_at=_iso_hours_before(3))
    oldest = _order(order_id="ord-oldest", created_at=_iso_hours_before(5))

    result = _select([newest, tie_b, oldest, tie_a], max_count=10)
    assert [order["order_id"] for order in result] == [
        "ord-oldest",
        "ord-tie-a",
        "ord-tie-b",
        "ord-newest",
    ]


def test_max_count_caps_after_deterministic_sorting() -> None:
    orders = [
        _order(order_id=f"ord-{idx}", created_at=_iso_hours_before(10 - idx)) for idx in range(5)
    ]
    result = _select(list(reversed(orders)), max_count=3)
    assert [order["order_id"] for order in result] == ["ord-0", "ord-1", "ord-2"]


@pytest.mark.parametrize("max_count", [0, -1, -100])
def test_nonpositive_max_count_returns_empty(max_count: int) -> None:
    assert _select([_order()], max_count=max_count) == []


def test_selection_is_pure_and_does_not_mutate_orders() -> None:
    order = _order(payload={"auto_dispatch_on_reconnect": True})
    before = dict(order)
    assert _select([order]) == [order]
    assert order == before
