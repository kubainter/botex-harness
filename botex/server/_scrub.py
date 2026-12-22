# SPDX-License-Identifier: Apache-2.0
"""Recursive and streaming secret-scrubbing helpers shared by MCP and Cloud servers."""

from __future__ import annotations

import re
from typing import Any, Optional, Tuple

from botex.tools.security import mask_secrets


def mask_secrets_recursive(val: Any) -> Any:
    """Recursively mask secrets across dictionaries, lists, and strings."""
    if isinstance(val, str):
        return mask_secrets(val)
    elif isinstance(val, dict):
        return {k: mask_secrets_recursive(v) for k, v in val.items()}
    elif isinstance(val, list):
        return [mask_secrets_recursive(item) for item in val]
    return val


# Candidate secret patterns at the end of a string
# These are incomplete tokens that, if continued, could match _SECRET_PATTERNS
_CANDIDATE_PATTERNS = [
    # OpenRouter / OpenAI: sk- or sk-proj- followed by secret chars
    re.compile(r"(?:\b|_)sk-[a-zA-Z0-9\-_]*$"),
    # AWS Access Key ID: AKIA followed by uppercase alnum
    re.compile(r"\bAKIA[0-9A-Z]*$"),
    # Provider prefixes: ghp_, gho_, xoxb-, nvapi-, etc.
    re.compile(
        r"\b(ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|glpat-|xox[bapors]-|"
        r"sk_live_|sk_test_|rk_live_|AIza|npm_|pypi-|nvapi-)[A-Za-z0-9_\-]*$"
    ),
    # Bearer tokens: bearer or bearer followed by token chars
    re.compile(r"(?i)\bbearer(?:\s+[a-zA-Z0-9\-_\.]*)?$"),
    # AWS secret access key config line
    re.compile(r"(?i)aws[_\-]?secret[_\-]?access[_\-]?key\s*[=:]\s*\S*$"),
    # Generic passwords/tokens in config with optional space/separator
    re.compile(
        r'(?i)\b(password|passwd|token|secret|api[_\-]?key|auth[_\-]?key)\s*(?:[=:]\s*["\']?[^\s"\']*)?$'
    ),
    # PEM key blocks and preamble prefixes
    re.compile(r"-----BEGIN[A-Z0-9 ]*(?:PRIVATE KEY-----)?.*?$", re.DOTALL),
    re.compile(r"-----(?:B(?:E(?:G(?:I(?:N)?)?)?)?)?$", re.IGNORECASE),
    # Redaction tag lookahead to prevent literal tag splitting mid-boundary
    re.compile(r"\[(?:R|RE|RED|REDA|REDAC|REDACT|REDACTE|REDACTED)?$", re.IGNORECASE),
    # Long base64 token that could reach 40+ chars
    re.compile(r"(?<![a-zA-Z0-9/+])[a-zA-Z0-9/+]{20,}$"),
]

# Secret keywords and provider prefixes whose sub-prefixes must be withheld during streaming
_CANDIDATE_PREFIX_WORDS = (
    "github_pat_",
    "glpat-",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "sk_live_",
    "sk_test_",
    "rk_live_",
    "AIza",
    "npm_",
    "pypi-",
    "nvapi-",
    "sk-",
    "AKIA",
    "bearer",
    "password",
    "passwd",
    "token",
    "secret",
    "api_key",
    "api-key",
    "apikey",
    "auth_key",
    "auth-key",
    "authkey",
    "aws_secret_access_key",
    "aws-secret-access-key",
    "awssecretaccesskey",
)

_ALL_SHORT_PREFIXES = sorted(
    {w[:i].lower() for w in _CANDIDATE_PREFIX_WORDS for i in range(1, len(w) + 1)},
    key=lambda s: (-len(s), s),
)

# Short candidate prefixes at word boundaries that could become one of the above
_SHORT_CANDIDATE_PATTERN = re.compile(
    r"(?:\b|_)(?:" + "|".join(re.escape(p) for p in _ALL_SHORT_PREFIXES) + r")$",
    re.IGNORECASE,
)


def _find_candidate_suffix_len(text: str) -> int:
    """Return the length of the trailing candidate secret suffix that should be withheld, or 0."""
    max_len = 0
    for pat in _CANDIDATE_PATTERNS:
        m = pat.search(text)
        if m:
            c_len = len(text) - m.start()
            if c_len > max_len:
                max_len = c_len
    m_short = _SHORT_CANDIDATE_PATTERN.search(text)
    if m_short:
        c_len = len(text) - m_short.start()
        if c_len > max_len:
            max_len = c_len
    return max_len


def _slice_masked_delta(
    masked_combined: str,
    masked_carry: str,
    carry_emitted_len: Optional[int] = None,
    combined: Optional[str] = None,
) -> str:
    """Slice emitted delta from masked combined text accounting for redactions across boundary."""
    if len(masked_combined) == 0:
        return ""
    if carry_emitted_len is None:
        prev_cand_len = _find_candidate_suffix_len(masked_carry) if masked_carry else 0
        carry_emitted_len = max(0, len(masked_carry) - prev_cand_len)
    if carry_emitted_len == 0:
        return masked_combined

    tag = "[REDACTED]"
    tag_len = len(tag)
    idx = 0
    while True:
        pos = masked_combined.find(tag, idx)
        if pos == -1:
            break
        # Boundary condition fix: only prepend tag if this is a newly masked secret,
        # not a literal tag that was already present in unmasked combined text.
        if pos < carry_emitted_len <= pos + tag_len:
            is_literal_in_combined = (
                combined is not None
                and pos + tag_len <= len(combined)
                and combined[pos : pos + tag_len] == tag
            )
            tag_already_emitted = (
                pos + tag_len <= len(masked_carry) and masked_carry[pos : pos + tag_len] == tag
            )
            if not is_literal_in_combined and not tag_already_emitted:
                remainder = masked_combined[pos + tag_len :]
                return tag + remainder
        idx = pos + 1

    if len(masked_combined) <= carry_emitted_len:
        return ""

    return masked_combined[carry_emitted_len:]


def mask_stream_chunk(chunk: Any, carry: str = "", buffer_size: int = 128) -> Tuple[Any, str]:
    """Mask secrets in streaming chunks with candidate secret withholding and carry buffer."""
    if not isinstance(chunk, dict):
        return chunk, carry
    ctype = chunk.get("type")
    if ctype in ("content_chunk", "chunk", "reasoning_chunk") and "delta" in chunk:
        delta = str(chunk["delta"])
        combined = carry + delta
        masked_combined = mask_secrets(combined)
        masked_carry = mask_secrets(carry)

        prev_cand_len = _find_candidate_suffix_len(masked_carry) if masked_carry else 0
        carry_emitted_len = max(0, len(masked_carry) - prev_cand_len)

        curr_cand_len = _find_candidate_suffix_len(masked_combined)
        if curr_cand_len > 0:
            safe_masked_combined = masked_combined[:-curr_cand_len]
        else:
            safe_masked_combined = masked_combined

        emit_delta = _slice_masked_delta(
            safe_masked_combined, masked_carry, carry_emitted_len, combined=combined
        )
        new_carry = combined[-buffer_size:] if buffer_size > 0 else ""
        res = dict(chunk)
        res["delta"] = emit_delta
        if "accumulated" in res:
            res["accumulated"] = mask_secrets(str(res["accumulated"]))
        return res, new_carry

    # Stream completion / flush: if chunk is terminal ('done', 'finish', etc.), flush any pending text
    if ctype in ("done", "finish") and carry:
        prev_cand_len = _find_candidate_suffix_len(carry)
        flushed = ""
        if prev_cand_len > 0:
            masked_carry = mask_secrets(carry)
            flushed = masked_carry[-prev_cand_len:]
        carry = ""
        masked = mask_secrets_recursive(chunk)
        if flushed:
            if "delta" in masked:
                masked["delta"] = flushed + str(masked["delta"])
            else:
                masked["delta"] = flushed
        return masked, carry

    masked = mask_secrets_recursive(chunk)
    return masked, carry


__all__ = [
    "mask_secrets_recursive",
    "mask_stream_chunk",
    "_CANDIDATE_PATTERNS",
    "_CANDIDATE_PREFIX_WORDS",
    "_ALL_SHORT_PREFIXES",
    "_SHORT_CANDIDATE_PATTERN",
    "_find_candidate_suffix_len",
    "_slice_masked_delta",
]
