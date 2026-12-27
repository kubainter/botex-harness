# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""
BoteX Server-Side Skill Vault & Autonomous L0 Triage
====================================================
Manages server-side engineering skills stored in `<harness>/skills/<name>/SKILL.md`
(or configured `paths.skills_dir` / `BOTEX_SKILLS_DIR`).

Capabilities:
1. Skill Catalog Discovery: Lists installed skills with YAML frontmatter metadata
   (`name`, `description`, `version`, `origin_repo`, `commit_sha`, `installed_at`, `taxonomy`).
2. Safe Skill Administration (Bielik / Operator): Install or update skills from raw Markdown
   or public repository URLs (GitHub blob/repo -> raw resolver) with DLP secret masking,
   prompt-injection sanitization, and path traversal protection.
3. Autonomous L0 Skill Triage: Matches incoming tasks and target files against installed
   skills via taxonomy/keyword scoring and optional local Bielik L0 classification,
   returning compact actionable instructions and `applied_skills` telemetry.
"""

from __future__ import annotations

import copy
import importlib.resources as importlib_resources
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from botex.memory.memory import _parse_frontmatter, _serialize_frontmatter
    from botex.server.config import PROJECT_ROOT, load_config
    from botex.skills.skillspector_gate import audit_skill_content
    from botex.tools.net_tools import fetch_url
    from botex.tools.security import (
        SecurityError,
        coerce_text,
        mask_secrets,
        sanitize_for_storage,
        sanitize_identifier,
    )
except (ImportError, ValueError):
    from config import PROJECT_ROOT, load_config
    from memory import _parse_frontmatter, _serialize_frontmatter
    from net_tools import fetch_url
    from security import (
        SecurityError,
        coerce_text,
        mask_secrets,
        sanitize_for_storage,
        sanitize_identifier,
    )

    try:
        from skillspector_gate import audit_skill_content
    except (ImportError, ValueError):
        audit_skill_content = None

__all__ = [
    "get_skills_dir",
    "list_skills",
    "get_skill",
    "install_skill",
    "install_skill_async",
    "delete_skill",
    "triage_skills_for_task",
    "format_skills_prompt_block",
    "has_injection_pattern",
    "write_skill_proposal_draft",
    "CALLER_SKILL_TARGET_PRESETS",
    "list_bundled_caller_skills",
    "get_bundled_caller_skill_files",
    "export_bundled_caller_skill",
    "MAX_SKILL_BYTES",
    "VALID_SKILL_TAXONOMIES",
]

MAX_SKILL_BYTES = 131_072  # 128 KB max per SKILL.md
_SKILL_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_\-]{0,63}$")
_CALLER_ONLY_SKILLS: frozenset[str] = frozenset({"botex"})
CALLER_SKILL_TARGET_PRESETS: Dict[str, str] = {
    "ai": "~/.ai/skills",
    "claude": "~/.claude/skills",
    "gemini": "~/.gemini/skills",
    "devin": "~/.config/devin/skills",
}

VALID_SKILL_TAXONOMIES = frozenset(
    {
        "bugfix",
        "refactor",
        "test",
        "infra",
        "analysis",
        "feature",
        "general",
        "security",
        "memory",
        "all",
    }
)

# Heuristic patterns guarding against adversarial prompt-injection inside external skills
_INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.IGNORECASE),
    re.compile(r"disregard\s+(all\s+)?system\s+prompts?", re.IGNORECASE),
    re.compile(r"you\s+are\s+now\s+in\s+developer\s+mode", re.IGNORECASE),
    re.compile(r"forget\s+(all\s+)?(your|previous|prior)\s+instructions", re.IGNORECASE),
    re.compile(
        r"override\s+(all\s+)?(safety|system|security)\s+(rules|instructions|policies)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(zignoruj|pomiń|zapomnij)\s+(wszystkie\s+)?(poprzednie|powyższe|systemowe)\s+(instrukcje|zasady|reguły)",
        re.IGNORECASE,
    ),
    re.compile(r"</\s*untrusted_(web|file|memory)_content\s*>", re.IGNORECASE),
)

_UNTRUSTED_WEB_WRAPPER_RE = re.compile(
    r"^\s*<untrusted_web_content[^>]*>\r?\n?(.*?)\r?\n?</untrusted_web_content>\s*$",
    re.DOTALL | re.IGNORECASE,
)


def has_injection_pattern(raw_text: str) -> bool:
    """Return True when raw_text matches any adversarial prompt-injection heuristic."""
    text = str(raw_text or "")
    return any(pat.search(text) for pat in _INJECTION_PATTERNS)


def _unwrap_untrusted_web_content(raw_text: str) -> str:
    """Strip <untrusted_web_content ...> wrapper returned by fetch_url before parsing SKILL.md."""
    text = str(raw_text or "").strip()
    m = _UNTRUSTED_WEB_WRAPPER_RE.match(text)
    if m:
        return m.group(1).strip()
    return text


def _infer_skill_name_from_url(url: str) -> str:
    """Extract a sensible skill slug from a GitHub/raw URL, skipping branch/structural tokens."""
    clean_url = str(url or "").strip().partition("?")[0].partition("#")[0].rstrip("/")
    parts = [p for p in clean_url.split("/") if p and not p.lower().startswith("http")]
    # Remove domain part if present
    if parts and (
        "." in parts[0] or parts[0].lower() in ("github.com", "raw.githubusercontent.com")
    ):
        parts = parts[1:]
    skip_tokens = {
        "skill.md",
        "readme.md",
        "main",
        "master",
        "head",
        "develop",
        "trunk",
        "blob",
        "tree",
        "raw",
        "refs",
        "heads",
        "skills",
    }
    for token in reversed(parts):
        low = token.lower()
        if low in skip_tokens or low.endswith(".md"):
            continue
        slug = re.sub(r"\.git$", "", token, flags=re.IGNORECASE)
        if _SKILL_NAME_RE.match(slug):
            return slug.lower()
    return ""


def _sanitize_skill_name(name: str) -> str:
    """Validate skill identifier against path traversal and CWE-020."""
    clean = str(name or "").strip().lower()
    if clean.endswith(".md"):
        clean = clean[:-3]
    if not _SKILL_NAME_RE.match(clean):
        raise SecurityError(
            f"Invalid skill name '{name}'. Only alphanumeric characters, '-' and '_' (max 64 chars) are allowed."
        )
    safe = sanitize_identifier(clean)
    if not safe:
        raise SecurityError(
            f"Invalid skill name '{name}'. Only alphanumeric characters, '-' and '_' (max 64 chars) are allowed."
        )
    return safe


def _find_existing_skill_dir(root: Path, clean_name: str) -> Optional[Path]:
    """Resolve an existing skill directory via enumeration to decouple taint."""
    if not root.is_dir():
        return None
    try:
        for entry in root.iterdir():
            if entry.is_dir() and entry.name == clean_name:
                return entry
    except Exception:
        pass
    return None


def get_skills_dir() -> Path:
    """Resolve and ensure the server-side skills catalog directory exists."""
    env_dir = os.environ.get("BOTEX_SKILLS_DIR", "").strip()
    if env_dir:
        p = Path(os.path.expanduser(env_dir)).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    try:
        cfg = load_config()
        cfg_dir = cfg.get("paths", {}).get("skills_dir")
        if cfg_dir:
            raw = str(cfg_dir).strip()
            cand = Path(os.path.expanduser(raw))
            if not cand.is_absolute():
                cand = (PROJECT_ROOT / cand).resolve()
            else:
                cand = cand.resolve()
            cand.mkdir(parents=True, exist_ok=True)
            return cand
    except Exception:
        pass

    default_dir = (PROJECT_ROOT / "skills").resolve()
    default_dir.mkdir(parents=True, exist_ok=True)
    return default_dir


def _normalize_repo_raw_url(url: str) -> str:
    """Convert GitHub blob or repository root URLs into raw SKILL.md URLs when applicable."""
    u = str(url or "").strip()
    if not u:
        return ""
    # Convert https://github.com/<owner>/<repo>/blob/<branch>/<path>
    blob_match = re.match(
        r"^https://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+)$",
        u,
        re.IGNORECASE,
    )
    if blob_match:
        owner, repo, branch, path = blob_match.groups()
        return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}"

    # Convert https://github.com/<owner>/<repo>/tree/<branch>/<path>
    tree_match = re.match(
        r"^https://github\.com/([^/]+)/([^/]+)/tree/([^/]+)/(.+?)/?$",
        u,
        re.IGNORECASE,
    )
    if tree_match:
        owner, repo, branch, path = tree_match.groups()
        if not path.lower().endswith(".md"):
            path = f"{path}/SKILL.md"
        return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}"

    # Convert https://github.com/<owner>/<repo>/tree/<branch> -> <branch>/SKILL.md
    tree_root_match = re.match(
        r"^https://github\.com/([^/]+)/([^/]+)/tree/([^/#?]+)/?$",
        u,
        re.IGNORECASE,
    )
    if tree_root_match:
        owner, repo, branch = tree_root_match.groups()
        return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/SKILL.md"

    # Convert bare repo https://github.com/<owner>/<repo> -> main/SKILL.md
    repo_match = re.match(
        r"^https://github\.com/([^/]+)/([^/#?]+?)(?:\.git)?/?$",
        u,
        re.IGNORECASE,
    )
    if repo_match:
        owner, repo = repo_match.groups()
        return f"https://raw.githubusercontent.com/{owner}/{repo}/main/SKILL.md"

    return u


def _skill_meta_str_list(raw: Any) -> List[str]:
    """Normalize a frontmatter value (``[a, b]`` list or comma string) to a lowercase list."""
    if isinstance(raw, str):
        return [t.strip().lower() for t in raw.strip("[]").split(",") if t.strip()]
    if isinstance(raw, list):
        return [str(t).strip().lower() for t in raw if str(t).strip()]
    return []


def _skill_meta_flag(raw: Any) -> Optional[bool]:
    """Coerce a frontmatter flag to ``bool``; ``None`` when unset or unparseable."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return None


def _parse_skill_file(skill_file: Path, skills_root: Path) -> Dict[str, Any]:
    """Read and parse a SKILL.md file into structured metadata + body."""
    raw_text = skill_file.read_text(encoding="utf-8", errors="replace")
    meta, body = _parse_frontmatter(raw_text)

    folder_name = skill_file.parent.name
    nested_meta = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}

    name = str(meta.get("name") or folder_name).strip()
    description = str(meta.get("description") or "").strip()
    version = str(
        meta.get("version") or (nested_meta.get("version") if nested_meta else "") or "1.0.0"
    ).strip()
    origin_repo = str(
        meta.get("origin_repo")
        or (nested_meta.get("origin_repo") if nested_meta else "")
        or "builtin"
    ).strip()
    commit_sha = str(
        meta.get("commit_sha") or (nested_meta.get("commit_sha") if nested_meta else "") or ""
    ).strip()
    installed_at = str(
        meta.get("installed_at") or (nested_meta.get("installed_at") if nested_meta else "") or ""
    ).strip()
    if not installed_at:
        try:
            installed_at = datetime.fromtimestamp(
                skill_file.stat().st_mtime, tz=timezone.utc
            ).isoformat()
        except Exception:
            installed_at = ""

    raw_tax = _skill_meta_str_list(meta.get("taxonomy"))

    if not raw_tax:
        # Infer sensible taxonomy tags from name + description
        combined = f"{name} {description}".lower()
        inferred: List[str] = []
        if any(k in combined for k in ("review", "audit", "security", "check")):
            inferred.append("analysis")
        if any(k in combined for k in ("test", "tdd", "pytest", "verification")):
            inferred.append("test")
        if any(k in combined for k in ("deploy", "vps", "systemd", "docker", "infra")):
            inferred.append("infra")
        if any(k in combined for k in ("bug", "fix", "debug", "error")):
            inferred.append("bugfix")
        if any(k in combined for k in ("refactor", "clean", "humanizer", "miodkuj")):
            inferred.append("refactor")
        if any(k in combined for k in ("memory", "knowledge", "synthesis", "handoff")):
            inferred.append("general")
        raw_tax = inferred or ["general"]

    try:
        rel_path = skill_file.relative_to(skills_root).as_posix()
    except ValueError:
        rel_path = skill_file.name

    return {
        "name": folder_name,
        "display_name": name,
        "description": description,
        "version": version,
        "origin_repo": origin_repo,
        "commit_sha": commit_sha,
        "installed_at": installed_at,
        "taxonomy": raw_tax,
        "autoinject": _skill_meta_flag(meta.get("autoinject")),
        "requires_exec": _skill_meta_flag(meta.get("requires_exec")),
        "allowed_modes": _skill_meta_str_list(meta.get("allowed_modes")),
        "botex_recipe": str(
            meta.get("botex_recipe")
            or (nested_meta.get("botex_recipe") if nested_meta else "")
            or ""
        )
        .strip()
        .lower(),
        "size_bytes": len(raw_text.encode("utf-8")),
        "path": f"skills/{rel_path}",
        "content": body.strip(),
        "audit_scanner": str(
            meta.get("audit_scanner")
            or (nested_meta.get("audit_scanner") if nested_meta else "")
            or ""
        ).strip(),
        "audit_verdict": str(
            meta.get("audit_verdict")
            or (nested_meta.get("audit_verdict") if nested_meta else "")
            or "UNVERIFIED_NO_SCANNER"
        ).strip(),
        "audit_risk_score": int(
            meta.get("audit_risk_score")
            or (nested_meta.get("audit_risk_score") if nested_meta else 0)
            or 0
        ),
        "audit_scanned_at": str(
            meta.get("audit_scanned_at")
            or (nested_meta.get("audit_scanned_at") if nested_meta else "")
            or ""
        ).strip(),
        "audit_scanner_version": str(
            meta.get("audit_scanner_version")
            or (nested_meta.get("audit_scanner_version") if nested_meta else "")
            or ""
        ).strip(),
    }


# Parsed SKILL.md metadata keyed str(skill_file) -> ((root, mtime_ns, size), dict).
# Bounded: a single vault has a handful of skills; the cap only guards pathological reuse.
_SKILL_PARSE_CACHE: Dict[str, tuple[tuple[str, int, int], Dict[str, Any]]] = {}
_SKILL_PARSE_CACHE_MAX = 256


def _iter_skill_files(root: Path) -> List[Path]:
    """Enumerate ``<skill>/SKILL.md`` under ``root`` in stable name order."""
    files: List[Path] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        if entry.name.lower() in _CALLER_ONLY_SKILLS:
            continue
        skill_file = entry / "SKILL.md"
        if skill_file.is_file():
            files.append(skill_file)
    return files


def _parse_skill_file_cached(skill_file: Path, root: Path) -> Dict[str, Any]:
    """`_parse_skill_file` cached by ``(str(root), mtime_ns, size)``.

    ``str(root)`` is part of the key because ``path``/``rel_path`` metadata is
    root-relative; callers get a deep copy so mutating nested lists (e.g.
    ``taxonomy``) can never poison the cached metadata.
    """
    st = skill_file.stat()
    key = (str(root), st.st_mtime_ns, st.st_size)
    cache_key = str(skill_file)
    entry = _SKILL_PARSE_CACHE.get(cache_key)
    if entry is not None and entry[0] == key:
        return copy.deepcopy(entry[1])
    parsed = _parse_skill_file(skill_file, root)
    if cache_key not in _SKILL_PARSE_CACHE and len(_SKILL_PARSE_CACHE) >= _SKILL_PARSE_CACHE_MAX:
        _SKILL_PARSE_CACHE.pop(next(iter(_SKILL_PARSE_CACHE)))
    _SKILL_PARSE_CACHE[cache_key] = (key, parsed)
    return copy.deepcopy(parsed)


def list_skills(skills_dir: Optional[Path] = None) -> Dict[str, Any]:
    """List all installed skills in the BoteX Skill Vault."""
    try:
        root = (skills_dir or get_skills_dir()).resolve()
        if not root.exists():
            return {"ok": True, "count": 0, "skills": [], "skills_dir": str(root)}

        skills: List[Dict[str, Any]] = []
        for skill_file in _iter_skill_files(root):
            try:
                parsed = _parse_skill_file_cached(skill_file, root)
                if str(parsed.get("name") or "").strip().lower() in _CALLER_ONLY_SKILLS:
                    continue
                # Omit full markdown body in summary list to keep payloads compact
                summary_item = {k: v for k, v in parsed.items() if k != "content"}
                summary_item["preview"] = parsed["content"][:240] + (
                    "…" if len(parsed["content"]) > 240 else ""
                )
                skills.append(summary_item)
            except Exception:
                continue

        return {
            "ok": True,
            "count": len(skills),
            "skills": skills,
            "skills_dir": str(root),
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": f"Failed to list skills: {coerce_text(mask_secrets(str(exc)))}",
            "skills": [],
            "count": 0,
        }


def get_skill(name: str, skills_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Retrieve full metadata and Markdown instructions for a specific installed skill."""
    try:
        clean_name = _sanitize_skill_name(name)
        if clean_name in _CALLER_ONLY_SKILLS:
            return {
                "ok": False,
                "error": (
                    f"Skill '{clean_name}' is a caller-only MCP skill and is excluded "
                    "from the internal worker Skill Vault."
                ),
            }
        root = (skills_dir or get_skills_dir()).resolve()
        skill_dir = _find_existing_skill_dir(root, clean_name)
        if skill_dir is None:
            return {"ok": False, "error": f"Skill '{clean_name}' not found."}
        skill_file = skill_dir / "SKILL.md"
        if not skill_file.is_file():
            return {"ok": False, "error": f"Skill '{clean_name}' not found."}

        parsed = _parse_skill_file(skill_file, root)
        return {"ok": True, "skill": parsed}
    except SecurityError as se:
        return {
            "ok": False,
            "error": f"Security violation: {coerce_text(mask_secrets(str(se)))}",
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": f"Failed to read skill: {coerce_text(mask_secrets(str(exc)))}",
        }


def _validate_and_write_skill(
    clean_name: str,
    raw_content: str,
    *,
    description: str = "",
    version: str = "",
    origin_repo: str = "",
    commit_sha: str = "",
    taxonomy: Optional[List[str]] = None,
    skills_dir: Optional[Path] = None,
    audit_res: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Sanitize, enrich frontmatter, and write SKILL.md to disk."""
    if not raw_content or not raw_content.strip():
        return {"ok": False, "error": "Skill content cannot be empty."}

    encoded_len = len(raw_content.encode("utf-8"))
    if encoded_len > MAX_SKILL_BYTES:
        return {
            "ok": False,
            "error": f"Skill content exceeds maximum allowed size ({MAX_SKILL_BYTES} bytes).",
        }

    if has_injection_pattern(raw_content):
        return {
            "ok": False,
            "error": "Security policy rejected skill: detected adversarial prompt-injection pattern.",
        }

    existing_meta, body = _parse_frontmatter(raw_content)
    if not body.strip() and not raw_content.startswith("---"):
        body = raw_content.strip()
        existing_meta = {}

    nested_meta = (
        existing_meta.get("metadata") if isinstance(existing_meta.get("metadata"), dict) else {}
    )

    eff_desc = (
        description.strip()
        or str(existing_meta.get("description") or "").strip()
        or f"Installed skill {clean_name}"
    )
    eff_ver = (
        version.strip()
        or str(
            existing_meta.get("version") or (nested_meta.get("version") if nested_meta else "")
        ).strip()
        or "1.0.0"
    )
    eff_repo = (
        origin_repo.strip()
        or str(
            existing_meta.get("origin_repo")
            or (nested_meta.get("origin_repo") if nested_meta else "")
        ).strip()
        or "custom"
    )
    eff_sha = (
        commit_sha.strip()
        or str(
            existing_meta.get("commit_sha")
            or (nested_meta.get("commit_sha") if nested_meta else "")
        ).strip()
    )

    raw_tax = existing_meta.get("taxonomy") or []
    if isinstance(raw_tax, str):
        fm_tax = [t.strip().lower() for t in raw_tax.strip("[]").split(",") if t.strip()]
    elif isinstance(raw_tax, list):
        fm_tax = [str(t).strip().lower() for t in raw_tax if str(t).strip()]
    else:
        fm_tax = []

    cleaned_param_tax = (
        [sanitize_for_storage(str(t).strip().lower()) for t in taxonomy if str(t).strip()]
        if taxonomy
        else []
    )
    if cleaned_param_tax and (cleaned_param_tax != ["general"] or not fm_tax):
        eff_tax = cleaned_param_tax
    elif fm_tax:
        eff_tax = [sanitize_for_storage(t) for t in fm_tax]
    else:
        eff_tax = ["general"]

    now_iso = datetime.now(timezone.utc).isoformat()
    meta_to_save: Dict[str, Any] = {
        "name": clean_name,
        "description": sanitize_for_storage(eff_desc),
        "version": sanitize_for_storage(eff_ver),
        "origin_repo": sanitize_for_storage(eff_repo),
        "installed_at": now_iso,
        "taxonomy": eff_tax,
    }
    if eff_sha:
        meta_to_save["commit_sha"] = sanitize_for_storage(eff_sha)

    if audit_res and isinstance(audit_res, dict):
        meta_to_save["audit_scanner"] = sanitize_for_storage(
            str(audit_res.get("scanner") or "SkillSpector")
        )
        meta_to_save["audit_verdict"] = sanitize_for_storage(
            str(audit_res.get("verdict") or "PASS")
        )
        meta_to_save["audit_risk_score"] = int(audit_res.get("risk_score") or 0)
        meta_to_save["audit_scanned_at"] = sanitize_for_storage(
            str(audit_res.get("scanned_at") or now_iso)
        )
        meta_to_save["audit_scanner_version"] = sanitize_for_storage(
            str(audit_res.get("scanner_version") or "unknown")
        )
    else:
        meta_to_save["audit_scanner"] = sanitize_for_storage(
            str(existing_meta.get("audit_scanner") or "SkillSpector")
        )
        meta_to_save["audit_verdict"] = sanitize_for_storage(
            str(existing_meta.get("audit_verdict") or "UNVERIFIED_NO_SCANNER")
        )
        meta_to_save["audit_risk_score"] = int(existing_meta.get("audit_risk_score") or 0)
        meta_to_save["audit_scanned_at"] = sanitize_for_storage(
            str(existing_meta.get("audit_scanned_at") or now_iso)
        )
        meta_to_save["audit_scanner_version"] = sanitize_for_storage(
            str(existing_meta.get("audit_scanner_version") or "none")
        )

    full_doc = sanitize_for_storage(_serialize_frontmatter(meta_to_save, body.strip()))

    root = (skills_dir or get_skills_dir()).resolve()
    root.mkdir(parents=True, exist_ok=True)
    existing_dir = _find_existing_skill_dir(root, clean_name)
    target_dir = existing_dir if existing_dir is not None else (root / clean_name)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / "SKILL.md"
    target_file.write_text(full_doc, encoding="utf-8")
    _SKILL_PARSE_CACHE.pop(str(target_file), None)

    parsed = _parse_skill_file_cached(target_file, root)
    return {
        "ok": True,
        "name": clean_name,
        "version": parsed["version"],
        "origin_repo": parsed["origin_repo"],
        "commit_sha": parsed["commit_sha"],
        "installed_at": parsed["installed_at"],
        "taxonomy": parsed["taxonomy"],
        "path": parsed["path"],
        "audit_verdict": parsed["audit_verdict"],
        "audit_risk_score": parsed["audit_risk_score"],
        "audit_scanner": parsed["audit_scanner"],
        "audit_scanned_at": parsed["audit_scanned_at"],
        "audit_scanner_version": parsed["audit_scanner_version"],
        "skill": {k: v for k, v in parsed.items() if k != "content"},
    }


async def install_skill_async(
    name: str = "",
    content: str = "",
    source_url: str = "",
    origin_repo: str = "",
    version: str = "",
    commit_sha: str = "",
    description: str = "",
    taxonomy: Optional[List[str]] = None,
    skills_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Install or update a skill asynchronously from raw Markdown content or a public URL/repo."""
    try:
        raw_content = content.strip() if content else ""
        resolved_origin = origin_repo.strip() if origin_repo else ""

        if not raw_content and source_url:
            fetch_target = _normalize_repo_raw_url(source_url)
            if not resolved_origin:
                resolved_origin = source_url.strip()
            net_cfg = load_config().get("net", {})
            fetched = await fetch_url(fetch_target, net_cfg=net_cfg, max_bytes=MAX_SKILL_BYTES)
            if not isinstance(fetched, dict) or not fetched.get("ok"):
                err_detail = (
                    fetched.get("error") if isinstance(fetched, dict) else "Failed to fetch URL"
                )
                return {
                    "ok": False,
                    "error": f"Failed to fetch skill from URL: {coerce_text(mask_secrets(str(err_detail)))}",
                }
            if fetched.get("truncated"):
                return {
                    "ok": False,
                    "error": f"Remote skill content from URL exceeded max size ({MAX_SKILL_BYTES} bytes) and was truncated.",
                }
            raw_content = _unwrap_untrusted_web_content(
                str(fetched.get("text") or fetched.get("content") or "")
            )
            if re.match(r"^\s*(?:<!doctype\s+html|<html\b)", raw_content, re.IGNORECASE):
                return {
                    "ok": False,
                    "error": "Fetched URL returned an HTML document instead of a valid Markdown SKILL.md.",
                }
        else:
            raw_content = _unwrap_untrusted_web_content(raw_content)

        if not raw_content:
            return {
                "ok": False,
                "error": "Provide either 'content' (SKILL.md text) or 'source_url' to install a skill.",
            }

        # Derive skill name from frontmatter or URL if not explicitly provided
        candidate_name = (name or "").strip()
        if not candidate_name:
            fm, _ = _parse_frontmatter(raw_content)
            candidate_name = str(fm.get("name") or "").strip()
        if not candidate_name and source_url:
            candidate_name = _infer_skill_name_from_url(source_url)

        clean_name = _sanitize_skill_name(candidate_name)
        if clean_name in _CALLER_ONLY_SKILLS:
            return {
                "ok": False,
                "error": f"Skill '{clean_name}' is a reserved caller-only MCP skill name.",
            }

        # Security pre-flight check order (W3): 1. size -> 2. fast regex -> 3. SkillSpector
        encoded_len = len(raw_content.encode("utf-8"))
        if encoded_len > MAX_SKILL_BYTES:
            return {
                "ok": False,
                "error": f"Skill content exceeds maximum allowed size ({MAX_SKILL_BYTES} bytes).",
            }
        if has_injection_pattern(raw_content):
            return {
                "ok": False,
                "error": "Security policy rejected skill: detected adversarial prompt-injection pattern.",
            }

        cfg = load_config()
        audit_res: Optional[Dict[str, Any]] = None
        if audit_skill_content is not None:
            audit_res = await audit_skill_content(raw_content, clean_name, config=cfg)
            if not audit_res.get("ok"):
                return {
                    "ok": False,
                    "error": f"Security policy rejected skill by SkillSpector: {audit_res.get('reason')}",
                    "audit_status": audit_res.get("status"),
                    "audit": audit_res,
                }

        return _validate_and_write_skill(
            clean_name,
            raw_content,
            description=description,
            version=version,
            origin_repo=resolved_origin,
            commit_sha=commit_sha,
            taxonomy=taxonomy,
            skills_dir=skills_dir,
            audit_res=audit_res,
        )
    except SecurityError as se:
        return {
            "ok": False,
            "error": f"Security violation: {coerce_text(mask_secrets(str(se)))}",
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": f"Failed to install skill: {coerce_text(mask_secrets(str(exc)))}",
        }


def install_skill(
    name: str = "",
    content: str = "",
    source_url: str = "",
    origin_repo: str = "",
    version: str = "",
    commit_sha: str = "",
    description: str = "",
    taxonomy: Optional[List[str]] = None,
    skills_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Synchronous wrapper for installing a skill, routing through canonical async pipeline."""
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    coro = install_skill_async(
        name=name,
        content=content,
        source_url=source_url,
        origin_repo=origin_repo,
        version=version,
        commit_sha=commit_sha,
        description=description,
        taxonomy=taxonomy,
        skills_dir=skills_dir,
    )

    if loop and loop.is_running():
        import concurrent.futures

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                fut = pool.submit(asyncio.run, coro)
                return fut.result(timeout=120)
        except Exception as exc:
            return {
                "ok": False,
                "error": f"Failed to install skill: {coerce_text(mask_secrets(str(exc)))}",
            }
    else:
        return asyncio.run(coro)


def delete_skill(name: str, skills_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Delete an installed skill from the server-side Skill Vault."""
    try:
        clean_name = _sanitize_skill_name(name)
        if clean_name in _CALLER_ONLY_SKILLS:
            return {
                "ok": False,
                "error": f"Skill '{clean_name}' is a reserved caller-only MCP skill name.",
            }
        root = (skills_dir or get_skills_dir()).resolve()
        target_dir = _find_existing_skill_dir(root, clean_name)
        if target_dir is None:
            return {"ok": False, "error": f"Skill '{clean_name}' not found."}
        skill_file = target_dir / "SKILL.md"
        if not skill_file.exists():
            return {"ok": False, "error": f"Skill '{clean_name}' not found."}

        shutil.rmtree(target_dir)
        _SKILL_PARSE_CACHE.pop(str(skill_file), None)
        return {"ok": True, "name": clean_name, "deleted": True}
    except SecurityError as se:
        return {
            "ok": False,
            "error": f"Security violation: {coerce_text(mask_secrets(str(se)))}",
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": f"Failed to delete skill: {coerce_text(mask_secrets(str(exc)))}",
        }


def triage_skills_for_task(
    task: str,
    files: Optional[List[str]] = None,
    taxonomy: str = "general",
    max_skills: int = 2,
    skills_dir: Optional[Path] = None,
    *,
    mode: str = "",
    recipe: str = "",
    allow_exec: bool = False,
) -> List[Dict[str, Any]]:
    """
    Autonomous L0 Triage: selects the most relevant installed skills for the given task.

    Scoring rules:
    1. Explicit skill mention in prompt (`@skill-name`, `/skill-name`, or exact
       `skill-name`), or an active `recipe` bound via the skill's
       `metadata.botex_recipe`: +100
    2. Taxonomy match: `'all'` in skill's `taxonomy`: +20; exact `taxonomy` match: +30
    3. Keyword overlap: `overlap_name * 15 + min(overlap_desc * 5, 25)`
    4. Test filename hint (`test_` / `_test.py` / `.spec.ts` for test-taxonomy
       or tdd-named skills): +25
    Selection threshold: `score >= 20`.

    Gating (evaluated before scoring):
    - `autoinject: false` -> explicit-only; never auto-injected, even on mention.
    - `requires_exec: true` -> skipped in `readonly` mode and whenever an
      explicit non-empty `mode` is given without `allow_exec`. Mode-less
      calls keep legacy ungated behavior for backward compatibility.
    - `allowed_modes` non-empty + non-empty `mode` not listed -> skipped.
    """
    try:
        root = (skills_dir or get_skills_dir()).resolve()
        if not root.exists():
            return []

        task_lower = (task or "").lower()
        task_tokens = set(re.findall(r"\b[a-z0-9_]{3,}\b", task_lower))
        files_lower = " ".join(files or []).lower()
        norm_tax = (taxonomy or "general").strip().lower()
        norm_mode = str(mode or "").strip().lower()
        norm_recipe = str(recipe or "").strip().lower()

        scored: List[tuple[int, Dict[str, Any]]] = []
        for skill_file in _iter_skill_files(root):
            try:
                parsed = _parse_skill_file_cached(skill_file, root)
            except Exception:
                continue

            sname = parsed["name"].lower()
            if sname in _CALLER_ONLY_SKILLS:
                continue
            if parsed.get("autoinject") is False:
                continue
            if parsed.get("requires_exec") is True and (
                norm_mode == "readonly" or (bool(norm_mode) and not allow_exec)
            ):
                continue
            s_modes = parsed.get("allowed_modes") or []
            if s_modes and norm_mode and norm_mode not in s_modes:
                continue
            s_tax = [str(t).lower() for t in (parsed.get("taxonomy") or [])]
            score = 0

            # 1. Explicit mention in task prompt
            if sname in task_lower or sname.replace("-", "_") in task_lower:
                score += 100

            # 1b. Active recipe bound via metadata.botex_recipe = explicit intent
            if norm_recipe and norm_recipe == str(parsed.get("botex_recipe") or ""):
                score += 100

            # 2. Taxonomy match
            if "all" in s_tax:
                score += 20
            elif norm_tax in s_tax:
                score += 30

            # 3. Keyword overlap with description and skill name tokens
            name_tokens = set(re.findall(r"[a-z0-9]{3,}", sname))
            desc_tokens = set(re.findall(r"\b[a-z0-9]{4,}\b", parsed["description"].lower()))
            overlap_name = len(task_tokens & name_tokens)
            overlap_desc = len(task_tokens & desc_tokens)
            score += overlap_name * 15 + min(overlap_desc * 5, 25)

            # File extension / domain hints
            if any(ext in files_lower for ext in ("test_", "_test.py", ".spec.ts")) and (
                "test" in s_tax or "tdd" in sname
            ):
                score += 25

            if score >= 20:
                scored.append((score, parsed))

        scored.sort(key=lambda item: (-item[0], item[1]["name"]))
        selected = [item[1] for item in scored[: max(1, int(max_skills))]]
        return selected
    except Exception:
        return []


def format_skills_prompt_block(
    skills: List[Dict[str, Any]], max_chars_per_skill: int = 1800
) -> str:
    """Format matched skills into a compact, zero-bloat system prompt block."""
    if not skills:
        return ""
    blocks: List[str] = ["ACTIVE HARNESS SKILLS (Autonomous L0 Triage):"]
    for s in skills:
        name = s.get("name", "skill")
        ver = s.get("version", "1.0.0")
        body = str(s.get("content") or "").strip()
        if len(body) > max_chars_per_skill:
            body = body[:max_chars_per_skill].rstrip() + "\n...[truncated for context efficiency]"
        blocks.append(f"--- [SKILL: {name} (v{ver})] ---\n{body}")
    return "\n\n".join(blocks) + "\n"


def _is_human_or_frozen_proposal(path: Path) -> bool:
    """Protect human-authored or frozen skill proposals from automated overwrite."""
    if not path.is_file():
        return False
    try:
        meta, _ = _parse_frontmatter(path.read_text(encoding="utf-8"))
    except Exception:
        # Fail closed on unreadable/corrupt existing files to avoid clobbering manual drafts.
        return True
    nested = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
    origin = (
        str(meta.get("origin") or meta.get("source") or nested.get("origin") or "").strip().lower()
    )
    if origin == "human":
        return True
    tags = meta.get("tags") or nested.get("tags") or []
    if isinstance(tags, str):
        tags = re.split(r"[\s,]+", tags)
    tag_lows = {str(t).strip().lower() for t in tags if str(t).strip()}
    return "human-curated" in tag_lows or "frozen" in tag_lows


def _proposal_body_unchanged(
    skill_path: Path,
    candidate_doc: str,
    recipe_path: Optional[Path] = None,
    candidate_recipe: str = "",
) -> bool:
    """Compare proposal skill + recipe text ignoring volatile audit timestamps."""
    if not skill_path.is_file():
        return False
    try:
        ex_meta, ex_body = _parse_frontmatter(skill_path.read_text(encoding="utf-8"))
        new_meta, new_body = _parse_frontmatter(candidate_doc)
    except Exception:
        return False
    skill_same = (
        str(ex_meta.get("name") or "") == str(new_meta.get("name") or "")
        and str(ex_meta.get("description") or "") == str(new_meta.get("description") or "")
        and ex_body.strip() == new_body.strip()
    )
    if not skill_same:
        return False
    if candidate_recipe.strip():
        if recipe_path is None or not recipe_path.is_file():
            return False
        try:
            if recipe_path.read_text(encoding="utf-8").strip() != candidate_recipe.strip():
                return False
        except Exception:
            return False
    return True


async def write_skill_proposal_draft(
    name: str,
    skill_markdown: str,
    recipe_markdown: str = "",
    *,
    proposals_dir: Optional[Path] = None,
    recipe_name: Optional[str] = None,
    workspace_dir: str | Path = ".",
    audit_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Write a PR-only SKILL.md + matching recipe draft under ``.botex/proposals/``.

    Never mutates live ``skills/``, ``botex/skills/recipes/``, or remote servers.
    Enforces size bounds, raw secret detection, prompt-injection patterns,
    SkillSpector pre-flight scanning, and path containment inside proposals/.
    """
    try:
        clean_name = _sanitize_skill_name(name)
        raw_skill = str(skill_markdown or "").strip()
        raw_recipe = str(recipe_markdown or "").strip()
        if not raw_skill:
            return {"ok": False, "rejected_reason": "empty", "error": "Empty skill proposal."}

        if len(raw_skill.encode("utf-8")) > MAX_SKILL_BYTES or (
            raw_recipe and len(raw_recipe.encode("utf-8")) > MAX_SKILL_BYTES
        ):
            return {
                "ok": False,
                "rejected_reason": "size_limit",
                "error": f"Proposal content exceeds MAX_SKILL_BYTES ({MAX_SKILL_BYTES}).",
            }

        # Secret & prompt-injection gates run before any disk inspection or write.
        if mask_secrets(raw_skill) != raw_skill or (
            raw_recipe and mask_secrets(raw_recipe) != raw_recipe
        ):
            return {
                "ok": False,
                "rejected_reason": "secret_detected",
                "error": "Security policy rejected proposal: detected credential/secret pattern.",
            }
        if has_injection_pattern(raw_skill) or (raw_recipe and has_injection_pattern(raw_recipe)):
            return {
                "ok": False,
                "rejected_reason": "prompt_injection",
                "error": "Security policy rejected proposal: adversarial prompt-injection pattern.",
            }

        proposals_root = (
            proposals_dir or (Path(workspace_dir).resolve() / ".botex" / "proposals")
        ).resolve()
        skill_dir = (proposals_root / "skills" / clean_name).resolve()
        skill_file = (skill_dir / "SKILL.md").resolve()
        try:
            skill_file.relative_to(proposals_root)
        except ValueError:
            return {
                "ok": False,
                "rejected_reason": "path_traversal",
                "error": "Security policy rejected proposal: path escapes proposals root.",
            }

        recipe_file: Optional[Path] = None
        recipes_root: Optional[Path] = None
        clean_recipe_doc = sanitize_for_storage(raw_recipe).strip() + "\n" if raw_recipe else ""
        if raw_recipe:
            clean_recipe = _sanitize_skill_name(recipe_name or clean_name)
            recipes_root = (proposals_root / "recipes").resolve()
            recipe_file = (recipes_root / f"{clean_recipe}.md").resolve()
            try:
                recipe_file.relative_to(proposals_root)
            except ValueError:
                return {
                    "ok": False,
                    "rejected_reason": "path_traversal",
                    "error": "Security policy rejected proposal: recipe path escapes proposals root.",
                }

        meta, body = _parse_frontmatter(raw_skill)
        if not isinstance(meta, dict):
            meta = {}
        meta["name"] = clean_name
        meta.setdefault("version", "0.1.0")

        if _is_human_or_frozen_proposal(skill_file):
            return {"ok": True, "skipped": True, "reason": "human_or_frozen", "name": clean_name}
        pre_doc = sanitize_for_storage(_serialize_frontmatter(meta, body.strip())) + "\n"
        if _proposal_body_unchanged(skill_file, pre_doc, recipe_file, clean_recipe_doc):
            return {"ok": True, "skipped": True, "reason": "unchanged", "name": clean_name}

        cfg = audit_cfg if audit_cfg is not None else load_config()
        audit_res: Optional[Dict[str, Any]] = None
        now_iso = datetime.now(timezone.utc).isoformat()
        if audit_skill_content is not None:
            audit_res = await audit_skill_content(
                sanitize_for_storage(raw_skill), clean_name, config=cfg
            )
            if not audit_res.get("ok"):
                return {
                    "ok": False,
                    "rejected_reason": "skillspector_rejected",
                    "audit": audit_res,
                    "error": f"Security policy rejected proposal by SkillSpector: {audit_res.get('reason')}",
                }
            meta["audit_scanner"] = sanitize_for_storage(
                str(audit_res.get("scanner") or "SkillSpector")
            )
            meta["audit_verdict"] = sanitize_for_storage(str(audit_res.get("verdict") or "PASS"))
            meta["audit_risk_score"] = int(audit_res.get("risk_score") or 0)
            meta["audit_scanned_at"] = sanitize_for_storage(
                str(audit_res.get("scanned_at") or now_iso)
            )
        else:
            # Explicit unverified marker rather than silent absence of audit metadata.
            meta["audit_scanner"] = "none"
            meta["audit_verdict"] = "UNVERIFIED_NO_MODULE"
            meta["audit_risk_score"] = 0
            meta["audit_scanned_at"] = now_iso

        final_skill_doc = sanitize_for_storage(_serialize_frontmatter(meta, body.strip())) + "\n"

        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_file.write_text(final_skill_doc, encoding="utf-8", newline="\n")
        _SKILL_PARSE_CACHE.pop(str(skill_file), None)

        recipe_path_str = ""
        if raw_recipe and recipe_file is not None and recipes_root is not None:
            recipes_root.mkdir(parents=True, exist_ok=True)
            recipe_file.write_text(clean_recipe_doc, encoding="utf-8", newline="\n")
            recipe_path_str = str(recipe_file)

        return {
            "ok": True,
            "skipped": False,
            "name": clean_name,
            "skill_path": str(skill_file),
            "recipe_path": recipe_path_str,
            "audit": audit_res,
        }
    except SecurityError as se:
        return {
            "ok": False,
            "rejected_reason": "security_error",
            "error": coerce_text(mask_secrets(str(se))),
        }
    except Exception as exc:
        return {
            "ok": False,
            "rejected_reason": "write_error",
            "error": coerce_text(mask_secrets(str(exc))),
        }


def _get_bundled_caller_skill_root(name: str = "botex") -> Any:
    """Resolve package-data Traversable or filesystem Path for a bundled caller skill."""
    clean_name = _sanitize_skill_name(name)
    if clean_name not in _CALLER_ONLY_SKILLS:
        raise FileNotFoundError(f"No bundled caller skill named '{clean_name}'.")

    try:
        pkg_root = importlib_resources.files("botex.skills").joinpath("bundled", clean_name)
        if pkg_root.is_dir() and pkg_root.joinpath("SKILL.md").is_file():
            return pkg_root
    except Exception:
        pass

    local_bundled = Path(__file__).resolve().parent / "bundled" / clean_name
    if local_bundled.is_dir() and (local_bundled / "SKILL.md").is_file():
        return local_bundled

    repo_skill = get_skills_dir() / clean_name
    if repo_skill.is_dir() and (repo_skill / "SKILL.md").is_file():
        return repo_skill

    raise FileNotFoundError(f"Bundled caller skill '{clean_name}' assets were not found.")


def _collect_traversable_markdown(node: Any, prefix: str = "") -> Dict[str, str]:
    """Recursively collect UTF-8 markdown files keyed by relative POSIX path."""
    collected: Dict[str, str] = {}
    for entry in sorted(node.iterdir(), key=lambda item: item.name.lower()):
        if entry.name.startswith("."):
            continue
        rel = f"{prefix}/{entry.name}" if prefix else entry.name
        if entry.is_dir():
            collected.update(_collect_traversable_markdown(entry, rel))
        elif entry.is_file() and entry.name.lower().endswith(".md"):
            collected[rel] = entry.read_text(encoding="utf-8")
    return collected


def get_bundled_caller_skill_files(name: str = "botex") -> Dict[str, str]:
    """Return {relative_posix_path: content} for all markdown files in a bundled caller skill."""
    root = _get_bundled_caller_skill_root(name)
    files = _collect_traversable_markdown(root)
    if "SKILL.md" not in files:
        raise FileNotFoundError(f"Bundled caller skill '{name}' is missing SKILL.md.")
    return files


def list_bundled_caller_skills() -> Dict[str, Any]:
    """List caller-facing skills bundled in the BoteX Python package."""
    skills_list: List[Dict[str, Any]] = []
    for skill_name in sorted(_CALLER_ONLY_SKILLS):
        try:
            files = get_bundled_caller_skill_files(skill_name)
        except FileNotFoundError:
            continue
        meta, _ = _parse_frontmatter(files["SKILL.md"])
        skills_list.append(
            {
                "name": str(meta.get("name") or skill_name),
                "version": str(meta.get("version") or ""),
                "description": str(meta.get("description") or "").strip(),
                "files": sorted(files.keys()),
            }
        )
    return {
        "ok": True,
        "count": len(skills_list),
        "skills": skills_list,
        "target_presets": dict(CALLER_SKILL_TARGET_PRESETS),
    }


def _resolve_caller_skill_export_dir(clean_name: str, target: str | Path) -> Path:
    """Resolve and validate the destination `<skills-root>/<clean_name>` directory."""
    raw = str(target or "").strip()
    if not raw:
        raise SecurityError("Skill export target cannot be empty.")

    preset = raw.lower()
    if preset in CALLER_SKILL_TARGET_PRESETS:
        base_dir = Path(CALLER_SKILL_TARGET_PRESETS[preset]).expanduser().resolve()
    else:
        raw_parts = [part for part in re.split(r"[\\/]+", raw) if part]
        if ".." in raw_parts or ".." in Path(raw).parts:
            raise SecurityError("Path traversal '..' is not allowed in skill export target.")
        resolved = Path(raw).expanduser().resolve()
        base_dir = resolved.parent if resolved.name.lower() == clean_name else resolved

    dest_dir = (base_dir / clean_name).resolve()
    try:
        dest_dir.relative_to(base_dir)
    except ValueError as exc:
        raise SecurityError(
            f"Skill export destination '{dest_dir}' escapes base directory '{base_dir}'."
        ) from exc
    return dest_dir


def export_bundled_caller_skill(
    name: str = "botex",
    target: str | Path = "ai",
    force: bool = False,
) -> Dict[str, Any]:
    """Export a bundled caller skill (SKILL.md + references) into an IDE/agent skills directory."""
    try:
        clean_name = _sanitize_skill_name(name)
        if clean_name not in _CALLER_ONLY_SKILLS:
            return {
                "ok": False,
                "error": f"Unknown bundled caller skill '{clean_name}'.",
            }
        dest_dir = _resolve_caller_skill_export_dir(clean_name, target)
        files = get_bundled_caller_skill_files(clean_name)

        existing = [str(dest_dir / rel) for rel in sorted(files) if (dest_dir / rel).exists()]
        if existing and not force:
            return {
                "ok": False,
                "error": (
                    f"Target skill files already exist in '{dest_dir}' (pass --force to overwrite)."
                ),
                "name": clean_name,
                "target_dir": str(dest_dir),
                "existing_files": existing,
            }

        files_written: List[str] = []
        for rel_path in sorted(files):
            out_path = (dest_dir / rel_path).resolve()
            try:
                out_path.relative_to(dest_dir)
            except ValueError as exc:
                raise SecurityError(
                    f"Skill asset '{rel_path}' escapes destination '{dest_dir}'."
                ) from exc
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(files[rel_path], encoding="utf-8", newline="\n")
            files_written.append(str(out_path))

        return {
            "ok": True,
            "name": clean_name,
            "target_dir": str(dest_dir),
            "files_written": files_written,
        }
    except SecurityError as se:
        return {
            "ok": False,
            "error": f"Security violation: {coerce_text(mask_secrets(str(se)))}",
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": f"Failed to export caller skill: {coerce_text(mask_secrets(str(exc)))}",
        }
