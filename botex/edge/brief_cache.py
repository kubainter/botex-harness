# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Local bot-brief + swarm-brief fast cache: atomic ``*.md``/``*.json`` IO.

Extracted from ``botex/edge/runner.py`` (Plan 142). Calls to
``get_local_bot_briefs_dir`` are late-bound through ``_runner`` so the
``botex.edge.runner`` monkeypatch surface stays authoritative.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from botex.edge import runner as _runner
from botex.tools.security import coerce_text, mask_secrets, sanitize_identifier


def get_local_bot_briefs_dir(briefs_dir: Optional[Path] = None) -> Path:
    """Resolve the local fast-cache dir for tethered-bot briefs.

    Precedence: explicit ``briefs_dir`` > ``BOTEX_SWARM_BRIEFS_DIR`` env >
    ``~/.ai/.swarm/bot_briefs``. Local filesystem only — never network.
    """
    if briefs_dir is not None:
        return Path(briefs_dir)
    env_dir = os.environ.get("BOTEX_SWARM_BRIEFS_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home().resolve() / ".ai" / ".swarm" / "bot_briefs"


def _brief_meta_field(value: Any) -> str:
    """Single-line, secret-masked scalar safe for the brief frontmatter."""
    flat = " ".join(coerce_text(value).split())
    return coerce_text(mask_secrets(flat))


def write_local_bot_brief(
    slug: str,
    *,
    namespace: str = "",
    role_desc: str = "",
    etag: str = "",
    fencing_epoch: int = 0,
    content: str = "",
    updated_at: str = "",
    briefs_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Atomically persist one bot brief as ``<slug>.md`` in the fast-cache.

    ``slug`` must survive ``sanitize_identifier`` unchanged — empty or
    traversal-bearing slugs (``..``, ``/``, ``\\``) return ``None`` without
    touching the filesystem. Stale writes (lower ``fencing_epoch`` than disk)
    and identical-ETag no-ops are skipped before touching disk.
    """
    cleaned = str(slug or "").strip()
    safe_slug = sanitize_identifier(cleaned)
    if not safe_slug or safe_slug != cleaned:
        return None
    try:
        epoch = int(fencing_epoch)
    except (TypeError, ValueError):
        epoch = 0
    clean_ns = _brief_meta_field(namespace)
    clean_role = _brief_meta_field(role_desc)[:500]
    clean_etag = _brief_meta_field(etag)
    clean_updated = _brief_meta_field(updated_at)
    target_dir = _runner.get_local_bot_briefs_dir(briefs_dir)
    target_path = target_dir / f"{safe_slug}.md"
    if target_path.is_file():
        try:
            existing = _parse_local_bot_brief(
                target_path.read_text(encoding="utf-8", errors="replace")
            )
        except OSError:
            existing = None
        if existing is not None:
            existing_epoch = int(existing.get("fencing_epoch") or 0)
            if existing_epoch > epoch:
                return target_path
            if (
                clean_etag
                and existing.get("etag") == clean_etag
                and existing_epoch >= epoch
                and existing.get("role_desc", "") == clean_role
            ):
                return target_path
    document = (
        "---\n"
        f"slug: {safe_slug}\n"
        f"namespace: {clean_ns}\n"
        f"role_desc: {clean_role}\n"
        f"etag: {clean_etag}\n"
        f"fencing_epoch: {epoch}\n"
        f"updated_at: {clean_updated}\n"
        "---\n\n"
        f"{coerce_text(mask_secrets(coerce_text(content)))}"
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    fd_handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        dir=target_dir,
        prefix=f".{safe_slug}.",
        suffix=".tmp",
        delete=False,
    )
    tmp_path = Path(fd_handle.name)
    try:
        with fd_handle:
            fd_handle.write(document)
            fd_handle.flush()
        os.replace(tmp_path, target_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target_path


def get_local_swarm_cache_dir(briefs_dir: Optional[Path] = None) -> Path:
    """Resolve ``~/.ai/.swarm`` (or the parent of ``BOTEX_SWARM_BRIEFS_DIR`` in tests)."""
    return _runner.get_local_bot_briefs_dir(briefs_dir).parent


def _atomic_write_swarm_cache_file(target_path: Path, text: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd_handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        dir=target_path.parent,
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        delete=False,
    )
    tmp_path = Path(fd_handle.name)
    try:
        with fd_handle:
            fd_handle.write(text)
            fd_handle.flush()
        os.replace(tmp_path, target_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _render_local_swarm_brief_md(payload: Dict[str, Any]) -> str:
    swarm = payload.get("swarm") if isinstance(payload.get("swarm"), dict) else {}
    vault_desc = _brief_meta_field(swarm.get("vault") or "scope=global project=swarm (cloud)")
    etag = _brief_meta_field(payload.get("etag") or "n/a")
    lines = [
        "### Rój / Identyfikacja",
        f"- Vault: `{vault_desc}` | etag: `{etag}`",
        "### Zasady Vault (Constitution)",
        "- Recall-first (`recall_memory`), patch-not-duplicate (`patch_memory_section`), "
        "Zero Context Bloat, server-derived `origin` (never claim `human`/`operator`/`curator`).",
    ]
    const = payload.get("constitution") if isinstance(payload.get("constitution"), dict) else {}
    note_id = _brief_meta_field(const.get("note_id") or "")
    digest = _brief_meta_field(const.get("digest") or "")[:320]
    if note_id or digest:
        ref = f" (`{note_id}`)" if note_id else ""
        lines.append(f"- Kodeks roju{ref}: {digest}" if digest else f"- Kodeks roju: `{note_id}`")

    bb = payload.get("blackbox") if isinstance(payload.get("blackbox"), dict) else {}
    win = int(bb.get("window_days") or 30)
    by_code = bb.get("counts_by_code") if isinstance(bb.get("counts_by_code"), dict) else {}
    code_summary = (
        ", ".join(
            f"{code}={int(by_code.get(code, 0))}"
            for code in ("SEC_01", "SKILL_01", "SCOPE_01", "HAL_01", "LOOP_01")
            if int(by_code.get(code, 0)) > 0
        )
        or "0 incydentów"
    )
    bans = bb.get("hard_bans") if isinstance(bb.get("hard_bans"), list) else []
    bans_str = (
        ", ".join(_brief_meta_field(b) for b in bans[:4]) or "ZERO_ENV_ACCESS, BOTEX_OOB_BYPASS"
    )
    lines.extend(
        [
            f"### BlackBox ({win}d)",
            "- Kody (`SEC_01` secret/boundary, `SKILL_01` verify bypass, `SCOPE_01` diff scope, "
            f"`HAL_01` halucynacja, `LOOP_01` spirala): {code_summary}",
            f"- Twarde zakazy (PreToolUse): `{bans_str}`",
        ]
    )

    ch = payload.get("channels") if isinstance(payload.get("channels"), dict) else {}
    lines.extend(
        [
            f"### Kanały (open: {int(ch.get('open') or 0)}/{int(ch.get('total') or 0)})",
            "- Dedup rule: przed utworzeniem pokoju/areny sprawdź `swarm_channel_list(topic=...)` "
            'oraz `recall_memory(query=..., scope="all")` (wnioski z tagiem `channel-conclusion`).',
        ]
    )
    for item in (ch.get("recent") if isinstance(ch.get("recent"), list) else [])[:3]:
        if isinstance(item, dict):
            cid = _brief_meta_field(item.get("channel_id") or item.get("name") or "?")[:40]
            topic = _brief_meta_field(item.get("topic") or item.get("name") or "")[:80]
            st = _brief_meta_field(item.get("status") or "open")[:24]
            lines.append(f"- `{cid}` [{st}]: {topic}")

    guardians = payload.get("guardians") if isinstance(payload.get("guardians"), list) else []
    lines.append("### Strażnicy (Tethered Bots)")
    roster = ", ".join(
        f"`{_brief_meta_field(g.get('slug'))}` ({_brief_meta_field(g.get('namespace') or 'global')})"
        for g in guardians[:6]
        if isinstance(g, dict) and g.get("slug")
    )
    lines.append(
        f"- Aktywni (Bot-First `bot_consult`): {roster}"
        if roster
        else "- Brak aktywnych strażników w cache (sprawdź `swarm_list_bots`)."
    )
    return "\n".join(lines).strip()[:2000] + "\n"


def _swarm_brief_has_state(payload: Dict[str, Any]) -> bool:
    """True when a brief payload carries real swarm state (guardians, channels,
    or a pinned constitution note) — the anti-clobber health signal."""
    if not isinstance(payload, dict):
        return False
    guardians = payload.get("guardians") if isinstance(payload.get("guardians"), list) else []
    channels = payload.get("channels") if isinstance(payload.get("channels"), dict) else {}
    constitution = (
        payload.get("constitution") if isinstance(payload.get("constitution"), dict) else {}
    )
    try:
        total = int(channels.get("total") or 0)
    except (TypeError, ValueError):
        total = 0
    return bool(guardians) or total > 0 or bool(constitution.get("note_id"))


def write_local_swarm_brief(
    payload: Dict[str, Any],
    *,
    briefs_dir: Optional[Path] = None,
    allow_empty: bool = False,
) -> Optional[Path]:
    """Atomically persist a preloaded ``swarm_brief`` envelope into the host fast-cache."""
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None
    clean_etag = _brief_meta_field(payload.get("etag") or "")
    if not clean_etag:
        return None
    swarm_dir = get_local_swarm_cache_dir(briefs_dir)
    brief_json_path = swarm_dir / "swarm_brief.json"
    brief_md_path = swarm_dir / "swarm_brief.md"
    if payload.get("degraded") and not allow_empty:
        return brief_md_path if brief_md_path.is_file() else None
    if brief_json_path.is_file():
        try:
            existing = json.loads(brief_json_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            existing = None
        if (
            brief_md_path.is_file()
            and isinstance(existing, dict)
            and existing.get("etag") == clean_etag
            and not existing.get("stale")
        ):
            return brief_md_path
        # Anti-clobber: a healthy cached brief must never be replaced by an
        # empty payload even if swarm_brief.md is missing, unless the caller
        # explicitly passes ``allow_empty=True``.
        if (
            not allow_empty
            and not _swarm_brief_has_state(payload)
            and isinstance(existing, dict)
            and _swarm_brief_has_state(existing)
        ):
            return brief_md_path if brief_md_path.is_file() else None

    generated_at = _brief_meta_field(payload.get("generated_at") or "")
    clean_payload = json.loads(coerce_text(mask_secrets(json.dumps(payload, ensure_ascii=False))))
    clean_payload["etag"] = clean_etag
    clean_payload["generated_at"] = generated_at
    clean_payload.pop("stale", None)
    clean_payload.pop("stale_reason", None)

    bb_raw = clean_payload.get("blackbox")
    bb_block = dict(bb_raw) if isinstance(bb_raw, dict) else {}
    bb_block.setdefault("generated_at", generated_at)
    bb_block.setdefault("etag", clean_etag)
    ch_raw = clean_payload.get("channels")
    ch_block = dict(ch_raw) if isinstance(ch_raw, dict) else {}
    ch_block.setdefault("generated_at", generated_at)
    ch_block.setdefault("etag", clean_etag)

    # Render markdown before persisting any file so a render error cannot
    # leave new JSON files paired with a stale swarm_brief.md.
    rendered_md = _render_local_swarm_brief_md(clean_payload)

    _atomic_write_swarm_cache_file(
        brief_json_path, json.dumps(clean_payload, ensure_ascii=False, indent=2) + "\n"
    )
    _atomic_write_swarm_cache_file(
        swarm_dir / "blackbox_stats.json", json.dumps(bb_block, ensure_ascii=False, indent=2) + "\n"
    )
    _atomic_write_swarm_cache_file(
        swarm_dir / "channels_summary.json",
        json.dumps(ch_block, ensure_ascii=False, indent=2) + "\n",
    )
    _atomic_write_swarm_cache_file(brief_md_path, rendered_md)
    return brief_md_path


def _parse_local_bot_brief(text: str) -> Optional[Dict[str, Any]]:
    """Parse one cached brief document; ``None`` for corrupt/empty files."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    meta: Dict[str, str] = {}
    close_idx = -1
    for idx in range(1, len(lines)):
        line = lines[idx].rstrip("\r").strip()
        if line == "---":
            close_idx = idx
            break
        if ":" in line:
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip()
    if close_idx < 0:
        return None
    slug = meta.get("slug", "").strip()
    if not slug or slug != sanitize_identifier(slug):
        return None
    body_start = close_idx + 1
    if body_start < len(lines) and not lines[body_start].strip():
        body_start += 1
    try:
        epoch = int(str(meta.get("fencing_epoch", "")).strip() or 0)
    except (TypeError, ValueError):
        epoch = 0
    return {
        "slug": slug,
        "namespace": meta.get("namespace", "").strip(),
        "role_desc": meta.get("role_desc", "").strip(),
        "etag": meta.get("etag", "").strip(),
        "fencing_epoch": epoch,
        "updated_at": meta.get("updated_at", "").strip(),
        "content": "\n".join(lines[body_start:]),
    }


def read_local_bot_briefs(
    namespace: str = "", briefs_dir: Optional[Path] = None
) -> List[Dict[str, Any]]:
    """Read every cached brief; local FS only (0 ms, offline-safe).

    Corrupt or empty ``*.md`` files are skipped silently. When ``namespace``
    is non-empty, only entries whose frontmatter namespace matches exactly
    are returned.
    """
    target_dir = _runner.get_local_bot_briefs_dir(briefs_dir)
    want_ns = str(namespace or "")
    entries: List[Dict[str, Any]] = []
    try:
        paths = sorted(target_dir.glob("*.md"))
    except OSError:
        return entries
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        entry = _parse_local_bot_brief(text)
        if entry is None:
            continue
        if want_ns and entry.get("namespace") != want_ns:
            continue
        entries.append(entry)
    return entries
