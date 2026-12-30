# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Plan 176 Step 3: dry-run-first spring clean of legacy engine-noise lessons.

Zero-destruction policy: this script NEVER deletes ``.md`` files. ``--apply``
only soft-deprecates notes bucketed as ``legacy_engine_noise`` via
``memory.set_memory_status(..., status="deprecated")`` and requires an explicit
``--confirm-soft-deprecate`` flag; without it the CLI exits with code 2 and
modifies nothing.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any, Dict, List, Optional

from botex.core.meta_harness import is_infra_failure, is_low_value_lesson_note
from botex.memory import memory
from botex.ops.curator.tag_taxonomy import _STALENESS_PROTECTED
from botex.tools.security import sanitize_for_storage

BUCKET_ORDER = (
    "protected",
    "legacy_engine_noise",
    "stranded_global_candidate",
    "local_candidate",
    "healthy",
)

_SPRING_CLEAN_REASON = "spring_clean_legacy_engine_noise"


def _empty_buckets() -> Dict[str, List[Dict[str, Any]]]:
    return {bucket: [] for bucket in BUCKET_ORDER}


def classify_lessons(workspace_dir: str = ".", scope: str = "all") -> Dict[str, Any]:
    """Classify active/candidate ``kind == "lesson"`` notes into deterministic buckets.

    Protection rules are evaluated FIRST so protected, compiled-truth, and
    ``envfact`` notes can never be bucketed as ``legacy_engine_noise``.
    """
    search = memory.search_memory(
        workspace_dir=workspace_dir,
        query="",
        kind="lesson",
        status="all",
        scope=scope,
    )
    if not search.get("ok"):
        return {"ok": False, "error": str(search.get("error") or "search failed")}

    buckets = _empty_buckets()
    for entry in search.get("memories") or []:
        if str(entry.get("kind") or "").strip().lower() != "lesson":
            continue
        status = str(entry.get("status") or "").strip().lower()
        if status not in ("active", "candidate"):
            continue
        entry_scope = str(entry.get("scope") or "local").strip().lower()
        mid = str(entry.get("id") or "")
        title = str(entry.get("title") or "")
        content = str(entry.get("content") or "")

        # Read the full note for origin/tags/compiled_truth metadata.
        # Fail-closed: if full note metadata cannot be read, treat as protected
        # rather than risking false deprecation on incomplete search metadata.
        meta: Dict[str, Any] = {}
        read = memory.read_memory(
            workspace_dir=workspace_dir,
            memory_id=mid,
            scope=entry_scope,
        )
        read_ok = bool(read.get("ok"))
        if read_ok:
            meta = read.get("metadata") or {}

        origin = str(meta.get("origin") or meta.get("source") or "").strip().lower()
        raw_tags = meta.get("tags")
        if raw_tags is None:
            raw_tags = entry.get("tags") or []
        lower_tags = {str(t).strip().lower().lstrip("#") for t in raw_tags if str(t).strip()}
        compiled_truth = bool(meta.get("compiled_truth")) or bool(entry.get("compiled_truth"))
        protected_tags = set(_STALENESS_PROTECTED) | {
            "swarm-constitution",
            "compiled-truth",
            "compiled_truth",
            "envfact",
        }

        if (
            not read_ok
            or compiled_truth
            or origin in _STALENESS_PROTECTED
            or bool(lower_tags & protected_tags)
        ):
            bucket = "protected"
        elif is_low_value_lesson_note(
            title, content, extra_tags=list(lower_tags)
        ) or is_infra_failure(None, title):
            bucket = "legacy_engine_noise"
        elif status == "candidate" and entry_scope == "global":
            bucket = "stranded_global_candidate"
        elif status == "candidate":
            bucket = "local_candidate"
        else:
            bucket = "healthy"

        buckets[bucket].append(
            {
                "id": mid,
                "title": title,
                "scope": entry_scope,
                "status": status,
                "tags": sorted(lower_tags),
                "bucket": bucket,
            }
        )

    for bucket in buckets.values():
        bucket.sort(key=lambda item: (str(item.get("scope") or ""), str(item.get("id") or "")))

    counts = {bucket: len(items) for bucket, items in buckets.items()}
    return {
        "ok": True,
        "workspace_dir": str(workspace_dir),
        "scope": scope,
        "buckets": buckets,
        "counts": counts,
    }


def render_report(
    result: Dict[str, Any],
    *,
    apply: bool = False,
    deprecated_ids: Optional[List[str]] = None,
) -> str:
    """Render a deterministic Markdown report (no volatile timestamps)."""
    lines: List[str] = ["# Spring Clean Lessons Report", ""]
    lines.append(f"- Mode: {'APPLY' if apply else 'DRY RUN'}")
    lines.append(f"- Scope: {result.get('scope', 'all')}")
    lines.append("")

    buckets = result.get("buckets") or {}
    lines.append("## Summary")
    lines.append("")
    lines.append("| bucket | count |")
    lines.append("| --- | --- |")
    for bucket in BUCKET_ORDER:
        lines.append(f"| {bucket} | {len(buckets.get(bucket) or [])} |")
    lines.append("")

    for bucket in BUCKET_ORDER:
        items = sorted(
            buckets.get(bucket) or [],
            key=lambda item: (str(item.get("scope") or ""), str(item.get("id") or "")),
        )
        if not items:
            continue
        lines.append(f"## {bucket}")
        lines.append("")
        lines.append("| scope | id | status | title |")
        lines.append("| --- | --- | --- | --- |")
        for item in items:
            title = sanitize_for_storage(str(item.get("title") or ""))[:100]
            lines.append(
                f"| {item.get('scope', '')} | {item.get('id', '')} "
                f"| {item.get('status', '')} | {title} |"
            )
        lines.append("")

    if apply:
        lines.append("## Soft-deprecated")
        lines.append("")
        deprecated = sorted({str(mid) for mid in (deprecated_ids or []) if str(mid)})
        if deprecated:
            for mid in deprecated:
                lines.append(f"- {mid}")
        else:
            lines.append("- (none)")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def run_spring_clean(
    workspace_dir: str = ".",
    *,
    scope: str = "all",
    apply: bool = False,
    confirm_soft_deprecate: bool = False,
) -> Dict[str, Any]:
    """Classify lessons and, when ``apply`` is confirmed, soft-deprecate legacy noise.

    NEVER deletes files. ``apply`` without ``confirm_soft_deprecate`` returns an
    error result and modifies nothing.
    """
    result = classify_lessons(workspace_dir=workspace_dir, scope=scope)
    if not result.get("ok"):
        return result

    if apply and not confirm_soft_deprecate:
        return {
            "ok": False,
            "error": "--apply requires --confirm-soft-deprecate; nothing was modified.",
        }

    deprecated_ids: List[str] = []
    if apply:
        for item in result.get("buckets", {}).get("legacy_engine_noise", []):
            entry_scope = str(item.get("scope") or "local")
            ok = memory.set_memory_status(
                workspace_dir,
                str(item.get("id") or ""),
                status="deprecated",
                reason=_SPRING_CLEAN_REASON,
                scope=entry_scope,
            )
            if ok:
                deprecated_ids.append(str(item.get("id") or ""))

    return {
        "ok": True,
        "apply": bool(apply),
        "result": result,
        "deprecated_ids": deprecated_ids,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="spring_clean_lessons",
        description="Dry-run-first spring clean of legacy engine-noise lesson notes.",
    )
    parser.add_argument("--workspace-dir", default=".")
    parser.add_argument("--scope", choices=("local", "global", "all"), default="all")
    parser.add_argument("--dry-run", action="store_true", default=True)
    parser.add_argument("--apply", action="store_true", default=False)
    parser.add_argument("--confirm-soft-deprecate", action="store_true", default=False)
    args = parser.parse_args(argv)

    if args.apply and not args.confirm_soft_deprecate:
        print(
            "error: --apply requires --confirm-soft-deprecate; nothing was modified.",
            file=sys.stderr,
        )
        return 2

    outcome = run_spring_clean(
        args.workspace_dir,
        scope=args.scope,
        apply=bool(args.apply),
        confirm_soft_deprecate=bool(args.confirm_soft_deprecate),
    )
    if not outcome.get("ok"):
        err_text = sanitize_for_storage(str(outcome.get("error") or ""))
        print(f"error: {err_text}", file=sys.stderr)
        return 1

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    report = sanitize_for_storage(
        render_report(
            outcome["result"],
            apply=bool(outcome.get("apply")),
            deprecated_ids=outcome.get("deprecated_ids"),
        )
    )
    print(report, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
