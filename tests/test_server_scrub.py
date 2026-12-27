# SPDX-License-Identifier: Apache-2.0

# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)

"""Direct characterization tests for botex/server/_scrub.py secret scrubbing."""

from __future__ import annotations


from botex.server import _scrub


def _synthetic_sk_token() -> str:

    return "sk-" + ("DUMMY" * 6) + "12345"


def _synthetic_github_token() -> str:

    return "ghp_" + ("dummy" * 6)


def test_mask_secrets_recursive_masks_nested_provider_tokens_and_preserves_keys():

    sk_token = _synthetic_sk_token()

    github_token = _synthetic_github_token()

    payload = {
        "top": f"token is {sk_token}",
        "nested": {
            "providers": [github_token, {"note": f"Bearer {sk_token}"}, 42],
            "clean": "ordinary text",
        },
    }

    masked = _scrub.mask_secrets_recursive(payload)

    assert masked["top"] == "token is [REDACTED]"

    assert masked["nested"]["providers"][0] == "[REDACTED]"

    assert masked["nested"]["providers"][1]["note"] == "Bearer [REDACTED]"

    assert masked["nested"]["providers"][2] == 42

    assert masked["nested"]["clean"] == "ordinary text"

    assert list(masked.keys()) == list(payload.keys())

    assert list(masked["nested"].keys()) == list(payload["nested"].keys())

    assert sk_token not in str(masked)

    assert github_token not in str(masked)


def test_mask_secrets_recursive_passes_scalars_through_unchanged():

    for scalar in (7, -2.5, True, False, None):
        assert _scrub.mask_secrets_recursive(scalar) is scalar


def test_find_candidate_suffix_len_detects_only_incomplete_secret_shapes():

    assert _scrub._find_candidate_suffix_len("ordinary streaming prose") == 0

    base64_tail = "A1b2" * 6

    candidates = (
        "sk-",
        "AKIA",
        "ghp_",
        "bearer ",
        "-----BEG",
        "[REDAC",
        base64_tail,
    )

    for text in candidates:
        assert _scrub._find_candidate_suffix_len(text) > 0, text


def test_mask_stream_chunk_non_dict_input_passes_through_with_carry():

    carry = "pending carry"

    for chunk in ("plain text", 7, -2.5, False, None, ["not", "a", "dict"]):
        result, returned_carry = _scrub.mask_stream_chunk(chunk, carry=carry)

        assert result is chunk

        assert returned_carry is carry


def test_mask_stream_chunk_redacts_secret_split_across_three_chunks():

    secret = _synthetic_sk_token()

    first = secret[:9]

    middle = secret[9:20]

    suffix = secret[20:]

    chunks = (
        "Here is " + first,
        middle,
        suffix + " trailing",
    )

    carry = ""

    emitted = []

    for delta in chunks:
        result, carry = _scrub.mask_stream_chunk(
            {"type": "content_chunk", "delta": delta}, carry=carry
        )

        emitted.append(result["delta"])

    combined = "".join(emitted)

    assert combined == "Here is [REDACTED] trailing"

    assert combined.count("[REDACTED]") == 1

    assert secret not in combined

    assert first not in combined

    assert middle not in combined

    assert suffix not in combined


def test_mask_stream_chunk_emits_literal_redacted_tag_once_across_boundary():

    carry = ""

    emitted = []

    for delta in ("abc [REDACT", "ED] xyz"):
        result, carry = _scrub.mask_stream_chunk(
            {"type": "content_chunk", "delta": delta}, carry=carry
        )

        emitted.append(result["delta"])

    combined = "".join(emitted)

    assert combined == "abc [REDACTED] xyz"

    assert combined.count("[REDACTED]") == 1


def test_mask_stream_chunk_masks_accumulated_field_on_delta_chunk():

    secret = _synthetic_sk_token()

    chunk = {
        "type": "reasoning_chunk",
        "delta": "clean reasoning",
        "accumulated": f"prefix {secret} suffix",
    }

    result, _carry = _scrub.mask_stream_chunk(chunk, carry="")

    assert result["delta"] == "clean reasoning"

    assert result["accumulated"] == "prefix [REDACTED] suffix"

    assert secret not in result["accumulated"]


def test_mask_stream_chunk_terminal_chunks_flush_masked_carry_and_clear_it():

    secret = _synthetic_sk_token()

    for chunk_type in ("done", "finish"):
        result, carry = _scrub.mask_stream_chunk({"type": chunk_type, "delta": "END"}, carry=secret)

        assert result["delta"] == "[REDACTED]END"

        assert secret not in result["delta"]

        assert carry == ""


def test_mask_stream_chunk_recursively_masks_non_streaming_dict_and_keeps_carry():

    secret = _synthetic_sk_token()

    chunk = {"type": "tool_call", "args": {"token": secret}}

    result, carry = _scrub.mask_stream_chunk(chunk, carry="unchanged carry")

    assert result == {"type": "tool_call", "args": {"token": "[REDACTED]"}}

    assert secret not in str(result)

    assert carry == "unchanged carry"


def test_mask_stream_chunk_buffer_size_zero_returns_empty_carry():

    result, carry = _scrub.mask_stream_chunk(
        {"type": "content_chunk", "delta": "visible text"}, carry="", buffer_size=0
    )

    assert result["delta"] == "visible text"

    assert carry == ""
