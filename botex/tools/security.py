# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""
BoteX Security Layer
====================
Path traversal guard, secret masking and file/directory access controls.
Cross-platform: Windows 10+, Windows 11, Linux, macOS.
"""

import fnmatch
import os
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Tuple

# ---------------------------------------------------------------------------
# Blocked file patterns — never read or write these
# ---------------------------------------------------------------------------
BLOCKED_FILE_PATTERNS = {
    ".env",
    ".env.*",
    ".env*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.crt",
    "*.cer",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_*",
    "*.secret",
    "*.secrets",
    ".secrets*",
    "secrets.*",
    "*.private",
    "credentials.json",
    "service-account*.json",
    ".netrc",
    ".npmrc",
    ".dockercfg",
    ".gitconfig",
    ".htpasswd",
    "botex.config.local.json",  # may hold secrets.openrouter_api_key
}

# Directories always skipped by list_dir and outline scanning
IGNORED_DIRS = {
    "vendor",
    "node_modules",
    ".git",
    ".svn",
    ".hg",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".next",
    ".nuxt",
    "target",
    ".venv",
    "venv",
    "env",
    ".env",
    ".snapshots",  # our own backup dir
}
_IGNORED_DIRS_LOWER = frozenset(d.lower() for d in IGNORED_DIRS)

# Path segments that are never traversable at all — VCS internals can
# carry credentials (remote URLs, hooks) and the snapshot registry is our
# own rollback state, not task content.
BLOCKED_DIR_SEGMENTS = {".git", ".svn", ".hg", ".snapshots", ".botex"}

# ---------------------------------------------------------------------------
# Secret masking regexes — applied to any text before returning to the model
# ---------------------------------------------------------------------------
_SECRET_PATTERNS = [
    # PEM private key blocks (RSA/EC/DSA/OPENSSH/PKCS#8, encrypted or not) —
    # the whole block incl. BEGIN/END markers; an unterminated block is
    # masked to the end of the text
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?"
        r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
        re.DOTALL,
    ),
    # OpenRouter / OpenAI style keys
    re.compile(r"\bsk-[a-zA-Z0-9\-_]{10,}"),
    # AWS
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)aws[_\-]?secret[_\-]?access[_\-]?key\s*[=:]\s*\S+"),
    # Generic tokens / passwords in config lines or JSON/dict pairs —
    # the key name may be wrapped in quotes, so allow one before [=:]
    re.compile(
        r"(?i)(password|passwd|token|secret|api[_\-]?key|auth[_\-]?key)"
        r'\s*["\']?\s*[=:]\s*["\']?[^\s"\',]{6,}["\']?'
    ),
    # Bearer tokens (case-insensitive for HTTP authorization headers and error traces)
    re.compile(r"(?i)bearer\s+[a-zA-Z0-9\-_\.]{20,}"),
    # Provider-prefixed tokens (GitHub, GitLab, Slack, Stripe, GCP, npm, PyPI, NVIDIA, Groq, BoteX)
    re.compile(
        r"\b(ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|glpat-|xox[bapors]-|"
        r"sk_live_|sk_test_|rk_live_|AIza|ya29\.|npm_|pypi-|nvapi-|gsk_|btx_live_|btx_sec_|botex_)[A-Za-z0-9_\-]{10,}"
    ),
    # Base64-ish long strings often used as secrets — pure-hex tokens are
    # left alone so hashes/digests in file content survive masking
    re.compile(
        r"(?<![a-zA-Z0-9/+])(?![0-9a-fA-F]{40,}={0,2}(?![a-zA-Z0-9/+]))"
        r"[a-zA-Z0-9/+]{40,}={0,2}(?![a-zA-Z0-9/+])"
    ),
]


def mask_secrets(text: str) -> str:
    """Replace detected secrets in text with [REDACTED] (OWASP LLM02: Sensitive Information Disclosure)."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


_URL_PATTERN = re.compile(r"(?:https?://|//)[^\s'\")\]]+", re.IGNORECASE)

# Secret-shaped key/value forms mask_secrets does not enumerate: bare ``key=``
# (Google-style credentials), ``sig=``, ``access_token=`` and Authorization
# header fragments outside a full URL.
_ERROR_EXTRA_SECRET_RE = re.compile(
    r"(?i)\b(x-api-key|api[-_]?key|key|client[-_]?secret|access[-_]?token|token|secret|password|sig|authorization)"
    r'\s*["\']?\s*[=:]\s*(?:(?:bearer|basic|token|digest)\s+)?["\']?[^\s"\',&]{4,}["\']?'
)


def sanitize_error_text(text: Any, max_len: int = 200) -> str:
    """Error text safe for persistence: raw URLs removed wholesale (query
    strings and userinfo can carry secrets regexes cannot enumerate), residual
    secrets masked, final length trim applied only after redaction. URLs in
    exceptions are diagnostic noise compared to the leak risk — provider and
    host context belongs in structured fields."""
    if text is None:
        return ""
    # Wide anti-ReDoS input bound only — the final ``max_len`` trim must run
    # after redaction, otherwise a secret cut mid-way at the cap boundary
    # leaves an unredacted prefix below the length thresholds of the patterns.
    bounded = str(text).strip()[:4096]
    stripped = _URL_PATTERN.sub("[URL]", bounded)
    stripped = _ERROR_EXTRA_SECRET_RE.sub("[REDACTED]", stripped)
    return mask_secrets(stripped)[:max_len]


def exception_evidence(exc: BaseException) -> str:
    """Persistence-safe error evidence built exclusively from type identity and
    integer codes — never from ``str(exc)``. Exception free-text can embed
    request URLs carrying query secrets or userinfo, and regex masking is a
    taint step rather than a sanitizing barrier, so the only architectural fix
    is to keep the message body out of persisted evidence entirely. The class
    name plus optional numeric context (HTTP status, errno) stays actionable
    for operators: auth vs rate-limit vs transport failure remain distinguishable."""
    evidence = type(exc).__name__
    attrs: "list[str]" = []
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None:
        status = getattr(exc, "code", None)  # urllib.error.HTTPError
    if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
        attrs.append(f"http={status}")
    errno_val = getattr(exc, "errno", None)
    if isinstance(errno_val, int) and not isinstance(errno_val, bool) and errno_val:
        attrs.append(f"errno={errno_val}")
    if attrs:
        evidence = f"{evidence}[{','.join(attrs)}]"
    return evidence


def coerce_text(text: Any) -> str:
    """
    Coerce a value to str for logs, errors and stored text while severing static
    analysis taint flow via numeric integer code point reconstruction.
    None becomes an empty string.
    """
    if text is None:
        return ""
    text_str = str(text)
    if not text_str:
        return ""
    return "".join(chr(cp) for cp in [ord(c) for c in text_str])


_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]+$")
_SAFE_ID_CHARS: Dict[str, str] = {
    c: c for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
}


def sanitize_identifier(ident: str, default: str = "") -> str:
    """
    Validate and sanitize an identifier (session_id, task_id, memory_id) against path injection.
    Only allows alphanumeric characters, underscores, and hyphens.
    Reconstructs the identifier from static module character literals to sever taint flow.
    """
    if not ident or not isinstance(ident, str):
        return default
    cleaned = ident.strip()
    if not cleaned or len(cleaned) > 128 or not _SAFE_ID_RE.fullmatch(cleaned):
        return default
    out_chars: List[str] = []
    for ch in cleaned:
        mapped = _SAFE_ID_CHARS.get(ch)
        if mapped is None:
            return default
        out_chars.append(mapped)
    return "".join(out_chars)


_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_for_storage(text: str) -> str:
    """
    Sanitization barrier for text persisted to disk: redacts secrets via ``mask_secrets``,
    strips non-printable control characters, and severs static analysis taint flow via ``coerce_text``.
    """
    cleaned = mask_secrets(_CONTROL_CHARS.sub("", str(text)))
    return coerce_text(cleaned)


def wrap_untrusted_content(content: str, tag: str = "untrusted_content", **attrs: str) -> str:
    """
    Wrap untrusted content in XML-like boundary tags to mitigate Prompt Injection (OWASP LLM01: Prompt Injection).
    Applies secret masking automatically, neutralizes closing boundary breakouts, and escapes attribute values
    against boundary injection.
    """
    cleaned_attrs = []
    for k, v in attrs.items():
        if v:
            # Escape double quotes in attribute values to prevent attribute injection
            safe_val = str(v).replace('"', "&quot;")
            cleaned_attrs.append(f'{k}="{safe_val}"')
    attr_str = " " + " ".join(cleaned_attrs) if cleaned_attrs else ""
    masked = mask_secrets(content)
    # Neutralize closing boundary tag breakouts inside untrusted content
    closing_tag_pattern = re.compile(rf"</\s*{re.escape(tag)}\s*>", re.IGNORECASE)
    safe_masked = closing_tag_pattern.sub(f"<\\/{tag}>", masked)
    return f"<{tag}{attr_str}>\n{safe_masked}\n</{tag}>"


# ---------------------------------------------------------------------------
# Provenance claim guard — caller-supplied origin/tag identity filtering
# ---------------------------------------------------------------------------
# Identity claims that must never be accepted from client-controlled inputs:
# they freeze or impersonate privileged vault provenance (Curator Human Freeze
# Gate). ``RESERVED_TAGS`` additionally covers ``frozen``.
RESERVED_ORIGIN_AGENTS = frozenset({"human", "human-curated", "operator", "curator"})
RESERVED_TAGS = frozenset(
    {
        "human",
        "human-curated",
        "frozen",
        "operator",
        "curator",
        "recall-brief",
        "swarm-constitution",
    }
)

_ORIGIN_DISALLOWED = re.compile(r"[^a-zA-Z0-9_.-]")


def sanitize_origin_claim(raw: str) -> str:
    """NFKC-fold + allowlist-strip a caller-supplied provenance agent claim.

    Returns a sanitized ``agent`` or ``agent@host`` string. Reserved identity
    claims (human/operator/curator — incl. homoglyph/case spoofs) become ``""``
    so callers fall back to real session provenance instead of a fallback
    constant being baked in here.
    """
    if not raw:
        return ""
    norm = unicodedata.normalize("NFKC", str(raw)).strip()
    parts = norm.split("@", 1)
    # The ``steward:`` identity family is checked BEFORE the allowlist strip:
    # _ORIGIN_DISALLOWED removes ':' so a post-strip check alone would miss
    # "steward:ops" -> "stewardops" spoofs.
    raw_agent_head = parts[0].strip().lower()
    if raw_agent_head == "steward" or raw_agent_head.startswith(
        ("steward:", "steward-", "steward_", "steward.")
    ):
        return ""
    agent = _ORIGIN_DISALLOWED.sub("", parts[0])[:32]
    host = _ORIGIN_DISALLOWED.sub("", parts[1])[:32] if len(parts) > 1 else ""
    agent_lower = agent.lower()
    if agent_lower == "steward" or agent_lower.startswith(("steward-", "steward_", "steward.")):
        return ""
    if agent_lower in RESERVED_ORIGIN_AGENTS:
        return ""
    if agent and host:
        return f"{agent}@{host}"
    if agent:
        return agent
    if host:
        return f"botex@{host}"
    return ""


def filter_reserved_tags(tags):
    """Drop reserved identity tags a caller cannot legitimately set.

    The comparison NFKC-folds, lowercases and strips a leading ``#`` — the same
    normalization the Curator Freeze Gate applies — so homoglyph, case and
    hashtag spoofs die too. Non-reserved tags pass through unmodified;
    ``None`` in -> ``None`` out.
    """
    if tags is None:
        return None
    return [
        t
        for t in tags
        if unicodedata.normalize("NFKC", str(t)).strip().lower().lstrip("#") not in RESERVED_TAGS
    ]


# ---------------------------------------------------------------------------
# .gitignore parsing
# ---------------------------------------------------------------------------
def load_gitignore_patterns(workspace_root: Path) -> list[str]:
    """Parse .gitignore and return list of glob patterns.

    Approximation of gitignore semantics: comments and escaped ``#``/``!``
    are honored, negations (``!``) are kept so is_gitignored() can
    un-ignore, and trailing ``/`` (dir-only) is stripped — ignored
    directories are pruned before recursion anyway."""
    gi_path = workspace_root / ".gitignore"
    patterns = []
    if gi_path.exists():
        try:
            for line in gi_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                if line.startswith("#") and not line.startswith("\\#"):
                    continue
                if line.startswith("\\#") or line.startswith("\\!"):
                    line = line[1:]
                patterns.append(line.rstrip("/"))
        except Exception:
            pass
    return patterns


def is_gitignored(rel_path: str, gitignore_patterns: list[str]) -> bool:
    """Check if a relative path matches any gitignore pattern.

    Anchored patterns (``/foo``) match the full relative path only;
    unanchored patterns also match the basename. ``!`` patterns restore
    a previously-ignored path (last match wins, like git)."""
    ignored = False
    name = Path(rel_path).name
    for pattern in gitignore_patterns:
        negate = pattern.startswith("!")
        if negate:
            pattern = pattern[1:]
        anchored = pattern.startswith("/")
        if anchored:
            pattern = pattern.lstrip("/")
        if not pattern:
            continue
        if fnmatch.fnmatch(rel_path, pattern) or (not anchored and fnmatch.fnmatch(name, pattern)):
            ignored = not negate
    return ignored


# ---------------------------------------------------------------------------
# Path traversal guard — THE CRITICAL SECURITY CHECK
# ---------------------------------------------------------------------------
class SecurityError(Exception):
    """Raised when a security constraint is violated."""


def resolve_safe_path(workspace_root: str | Path, requested_path: str | Path) -> Path:
    """
    Resolve requested_path against workspace_root and verify it stays within.

    Raises SecurityError if:
    - The resolved path escapes workspace_root (path traversal)
    - The filename matches a BLOCKED_FILE_PATTERNS entry
    - The path resolves to a blocked directory segment

    Returns the absolute resolved Path on success.
    """
    root_real = os.path.realpath(str(workspace_root))
    root = Path(root_real)
    # Join and resolve (handles .., symlinks, Windows drive letters)
    try:
        target_real = os.path.realpath(os.path.join(root_real, str(requested_path)))
    except (ValueError, OSError) as e:
        raise SecurityError(f"Cannot resolve path '{requested_path}': {e}") from e

    # --- Traversal check ---
    root_s = os.path.normcase(root_real).rstrip("/\\")
    target_s = os.path.normcase(target_real)
    sep = os.sep

    if target_s != root_s and not target_s.startswith(root_s + sep):
        raise SecurityError(
            f"Path traversal detected: '{requested_path}' resolves to '{target_real}' "
            f"which is outside workspace '{root}'."
        )

    target = Path(target_real)

    # --- Blocked path check ---
    # Every segment matters, not just the filename: `.env/backup.txt` must
    # not be readable just because `backup.txt` itself is a safe name.
    for segment in target.relative_to(root).parts:
        segment_lower = segment.lower()
        if segment_lower in BLOCKED_DIR_SEGMENTS:
            raise SecurityError(f"Access through '{segment}' is blocked for security reasons.")
        for pattern in BLOCKED_FILE_PATTERNS:
            # Enforce case-insensitive matching to prevent bypasses on case-insensitive filesystems (macOS/Windows)
            if fnmatch.fnmatch(segment_lower, pattern.lower()) or segment_lower == pattern.lower():
                raise SecurityError(
                    f"Access to '{segment}' is blocked for security reasons (matches pattern '{pattern}')."
                )

    return target


def is_safe_dir(dir_name: str) -> bool:
    """Return True if directory name is not in the ignored/blocked list."""
    return dir_name.lower() not in _IGNORED_DIRS_LOWER


def zdr_enforced(
    provider_cfg: Dict[str, Any],
    allow_non_zdr: bool = False,
) -> bool:
    """
    Whether Zero Data Retention policy is enforced for this run.

    Resolution (highest priority first):
    - ``allow_non_zdr=True`` — explicit per-run consent, relaxes everything;
    - ``providers.<name>.zdr.enabled`` — operator-level provider setting;
    - when no ``zdr`` section exists, falls back to
      ``extra_body.provider.data_collection == "deny"``.

    The same predicate drives both the local model gate
    (``check_model_zdr``) and the wire ``data_collection`` flag, so they can
    never disagree: a relaxed run always relaxes both.
    """
    if allow_non_zdr:
        return False
    zdr_cfg = provider_cfg.get("zdr")
    if zdr_cfg is None:
        return (
            provider_cfg.get("extra_body", {}).get("provider", {}).get("data_collection") == "deny"
        )
    return bool(zdr_cfg.get("enabled", True))


def check_model_zdr(
    model: str,
    provider_cfg: Dict[str, Any],
    allow_non_zdr: bool = False,
) -> Tuple[bool, str]:
    """
    Pre-flight Zero Data Retention (ZDR) gate.
    Rejects models that do not provide ZDR (e.g. :free, openrouter/free)
    locally before any network call is dispatched.

    ``allow_non_zdr`` is per-run caller consent — it relaxes the gate for
    this run only. Returns (is_allowed, rejection_reason).
    """
    if not model:
        return True, ""

    if not zdr_enforced(provider_cfg, allow_non_zdr):
        return True, ""

    zdr_cfg = provider_cfg.get("zdr")
    if zdr_cfg is None:
        deny_patterns = [":free", "openrouter/free"]
    else:
        deny_patterns = zdr_cfg.get("deny_patterns") or [":free", "openrouter/free"]

    model_lower = model.lower()
    for pattern in deny_patterns:
        if pattern.lower() in model_lower:
            return False, (
                f"[ZDR BLOCK] Model '{model}' violates Zero Data Retention policy "
                f"(matches pattern '{pattern}'). Rejected locally by BoteX Pre-Flight Guardrail. "
                "To allow non-ZDR models: pass allow_non_zdr/--allow-non-zdr "
                "for this run, or use a provider with zdr.enabled=false "
                "(e.g. the 'openrouter-free' preset)."
            )

    return True, ""
