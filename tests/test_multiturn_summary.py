# SPDX-License-Identifier: Apache-2.0
"""Tests for multi-turn substantive summary preservation (Plan 133)."""

from __future__ import annotations

from botex.core.engine import resolve_deliverable_summary


def test_preserves_substantive_turn1_when_turn2_is_short_ack() -> None:
    turn1 = (
        "## Architectural Position\n"
        "Use a non-destructive sidecar compaction dict on ChatSession with a fold-depth cap of 1, "
        "always summarizing verbatim turns rather than recursively compressing prior summaries. "
        "Protect custom system prompts by embedding the untrusted-data directive directly inside "
        "the <untrusted_compacted_history> envelope."
    )
    assert len(turn1) >= 200
    turn2 = "The architectural position is summarized above."
    messages = [
        {"role": "user", "content": "Review Plan 116."},
        {"role": "assistant", "content": turn1},
        {"role": "user", "content": "Finish."},
        {"role": "assistant", "content": f"STATUS: DONE\n{turn2}"},
    ]
    resolved = resolve_deliverable_summary(turn2, messages)
    assert turn1 in resolved
    assert turn2 in resolved


def test_substantive_final_turn_is_unchanged() -> None:
    final = (
        "Full final analysis explaining the root cause, the minimal patch applied across the "
        "three modules, the security invariants checked, and the exact verification commands "
        "executed to confirm zero regressions across the affected test suites."
    )
    assert len(final) >= 200
    messages = [
        {"role": "user", "content": "Analyze."},
        {"role": "assistant", "content": "Earlier draft text " * 20},
        {"role": "assistant", "content": f"STATUS: DONE\n{final}"},
    ]
    assert resolve_deliverable_summary(final, messages) == final


def test_short_final_without_substantive_prior_returns_current() -> None:
    messages = [
        {"role": "user", "content": "Ping"},
        {"role": "assistant", "content": "STATUS: DONE\nPong."},
    ]
    assert resolve_deliverable_summary("Pong.", messages) == "Pong."
