from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from botex.ops import memory_reconciliation as mr


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    return repo


def _commit_files(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _write_memory(
    ws: Path,
    memory_id: str,
    *,
    title: str,
    body: str,
    kind: str = "lesson",
    status: str = "active",
    tags: list[str] | None = None,
    origin: str = "",
    project: str = "",
    mtime: float | None = None,
) -> Path:
    mem_dir = ws / ".botex" / "memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    tag_line = "[" + ", ".join(tags or []) + "]"
    lines = [
        "---",
        f"id: {memory_id}",
        f"title: {title}",
        f"kind: {kind}",
        f"status: {status}",
        f"tags: {tag_line}",
    ]
    if origin:
        lines.append(f"origin: {origin}")
    if project:
        lines.append(f"project: {project}")
    lines.extend(["---", "", body, ""])
    p = mem_dir / f"{memory_id}.md"
    p.write_text("\n".join(lines), encoding="utf-8")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def _isolate_local_only(monkeypatch: pytest.MonkeyPatch, ws: Path) -> None:
    def _fake_resolve(workspace_dir: str = ".", scope: str = "local"):
        return [(Path(workspace_dir) / ".botex" / "memory", "local")]

    monkeypatch.setattr(mr._memory, "_resolve_scope_dirs", _fake_resolve)


def test_whitespace_only_markdown_produces_zero_entries(tmp_path: Path, monkeypatch) -> None:
    repo = _init_git_repo(tmp_path)
    _isolate_local_only(monkeypatch, repo)
    base = _commit_files(repo, {"README.md": "hello world\n"}, "base")
    head = _commit_files(repo, {"README.md": "hello   world\n"}, "ws")
    _write_memory(repo, "mem_readme", title="README note", body="Check README.md formatting.")

    assert mr.collect_semantic_changed_files(str(repo), base, head) == []
    res = mr.reconcile_deploy_memory(str(repo), base, head)
    assert res["ok"] is True
    assert res["entries_added"] == 0
    assert res["pending_count"] == 0


def test_whitespace_python_ast_equal_vs_string_literal_and_parse_error(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    base = _commit_files(
        repo,
        {
            "ast_same.py": "def f(x):\n    return x+1\n",
            "str_diff.py": 'MSG = "a b"\n',
            "bad_py.py": "def broken(:\n    pass\n",
        },
        "base",
    )
    head = _commit_files(
        repo,
        {
            "ast_same.py": "def f(x):\n    return x + 1\n",
            "str_diff.py": 'MSG = "a  b"\n',
            "bad_py.py": "def broken(:\n      pass\n",
        },
        "head",
    )

    changed = mr.collect_semantic_changed_files(str(repo), base, head)
    assert "ast_same.py" not in changed
    assert "str_diff.py" in changed
    assert "bad_py.py" in changed


def test_whitespace_yaml_kept_conservatively(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    base = _commit_files(repo, {"config.yaml": "a: 1\n"}, "base")
    head = _commit_files(repo, {"config.yaml": "a:  1\n"}, "head")

    changed = mr.collect_semantic_changed_files(str(repo), base, head)
    assert changed == ["config.yaml"]


def test_invalid_git_ref_raises_runtime_error(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    with pytest.raises(RuntimeError):
        mr.collect_semantic_changed_files(str(repo), "--bad-flag", "HEAD")


def test_noise_paths_excluded_even_when_semantic(tmp_path: Path, monkeypatch) -> None:
    repo = _init_git_repo(tmp_path)
    _isolate_local_only(monkeypatch, repo)
    noise_files = [
        ".agent_analytics.jsonl",
        ".botex/state.json",
        "docs/REPO_MAP.md",
        "plans/118-test.md",
    ]
    _write_memory(
        repo,
        "mem_noise",
        title="Noise refs",
        body=" ".join(noise_files),
    )
    entries = mr.scan_memory_implications(str(repo), noise_files)
    assert entries == []


def test_matching_path_basename_and_tag_prefix_plus_scope_bindings(
    tmp_path: Path, monkeypatch
) -> None:
    _isolate_local_only(monkeypatch, tmp_path)
    _write_memory(
        tmp_path,
        "mem_exact",
        title="Chat bug",
        body="Failure in botex/server/chat.py when streaming.",
        tags=["edge:win11", "ws:harness"],
    )
    _write_memory(
        tmp_path,
        "mem_base",
        title="Basename note",
        body="Check chat.py error path.",
    )
    _write_memory(
        tmp_path,
        "mem_tag",
        title="Tag prefix note",
        body="Server subsystem quirk.",
        tags=["path:botex/server"],
    )
    _write_memory(
        tmp_path,
        "mem_protected",
        title="Protected",
        body="Failure in botex/server/chat.py",
        tags=["human-curated"],
    )
    _write_memory(
        tmp_path,
        "mem_receipt",
        title="Receipt",
        body="Failure in botex/server/chat.py",
        kind="receipt",
    )
    _write_memory(
        tmp_path,
        "mem_deprecated",
        title="Deprecated",
        body="Failure in botex/server/chat.py",
        status="deprecated",
    )

    entries = mr.scan_memory_implications(str(tmp_path), ["botex/server/chat.py"])
    by_id = {e["memory_id"]: e for e in entries}
    assert set(by_id) == {"mem_exact", "mem_base", "mem_tag"}
    assert "path_match" in by_id["mem_exact"]["reason_codes"]
    assert by_id["mem_exact"]["scope_bindings"] == {"edge": "win11", "workspace": "harness"}
    assert "basename_match" in by_id["mem_base"]["reason_codes"]
    assert "tag_path_match" in by_id["mem_tag"]["reason_codes"]


def test_classification_rules(tmp_path: Path, monkeypatch) -> None:
    _isolate_local_only(monkeypatch, tmp_path)
    _write_memory(
        tmp_path,
        "mem_broad",
        title="Global guard missing",
        body="botex/server/chat.py always fails with no guard.",
    )
    _write_memory(
        tmp_path,
        "mem_plain",
        title="Specific quirk",
        body="botex/server/chat.py returned 413 once.",
    )

    # Without test evidence: broad -> needs_scope_narrowing, plain -> needs_review
    no_test = mr.scan_memory_implications(str(tmp_path), ["botex/server/chat.py"])
    by_id_no_test = {e["memory_id"]: e for e in no_test}
    assert by_id_no_test["mem_broad"]["classification"] == "needs_scope_narrowing"
    assert by_id_no_test["mem_plain"]["classification"] == "needs_review"

    # With impl + regression test evidence: probably_stale
    with_test = mr.scan_memory_implications(
        str(tmp_path),
        ["botex/server/chat.py", "tests/test_chat_error_observability.py"],
    )
    assert all(e["classification"] == "probably_stale" for e in with_test)
    assert all("test_evidence" in e["reason_codes"] for e in with_test)


def test_reconcile_idempotent_and_no_llm_call(tmp_path: Path, monkeypatch) -> None:
    _isolate_local_only(monkeypatch, tmp_path)
    from botex.providers import providers as prov_mod

    def _boom(*args, **kwargs):
        raise AssertionError("LLM client must never be constructed")

    monkeypatch.setattr(prov_mod, "build_async_client", _boom)
    monkeypatch.setattr(
        mr,
        "collect_semantic_changed_files",
        lambda ws, b, h: ["botex/server/chat.py", "tests/test_chat_error_observability.py"],
    )
    target = _write_memory(
        tmp_path,
        "mem_chat_fix",
        title="Chat error observability missing",
        body="botex/server/chat.py had no structured error log.",
    )
    before_text = target.read_text(encoding="utf-8")

    # Queue note itself must never be scanned.
    _write_memory(
        tmp_path,
        mr.QUEUE_VAULT_MEMORY_ID,
        title=mr.QUEUE_VAULT_TITLE,
        body="botex/server/chat.py",
    )

    now = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)
    r1 = mr.reconcile_deploy_memory(str(tmp_path), "aaa1111", "bbb2222", now=now)
    r2 = mr.reconcile_deploy_memory(str(tmp_path), "aaa1111", "bbb2222", now=now)
    assert r1["ok"] is True and r1["entries_added"] == 1 and r1["entries_updated"] == 0
    assert r2["ok"] is True and r2["entries_added"] == 0 and r2["entries_updated"] == 1

    q = mr.load_queue(str(tmp_path))
    assert len(q["entries"]) == 1
    entry = q["entries"][0]
    assert entry["memory_id"] == "mem_chat_fix"
    assert entry["classification"] == "probably_stale"
    assert entry["owner"] == "nightly-curator"
    assert entry["due_at"] == (now + timedelta(hours=72)).isoformat()
    # Target memory note must remain untouched.
    assert target.read_text(encoding="utf-8") == before_text


def test_cap_100_enforced_and_dropped_count_increments(tmp_path: Path, monkeypatch) -> None:
    _isolate_local_only(monkeypatch, tmp_path)
    monkeypatch.setattr(
        mr,
        "collect_semantic_changed_files",
        lambda ws, b, h: ["botex/server/chat.py", "tests/test_chat.py"],
    )
    for i in range(105):
        _write_memory(
            tmp_path,
            f"mem_{i:03d}",
            title=f"Lesson {i}",
            body="Issue in botex/server/chat.py",
        )

    res = mr.reconcile_deploy_memory(str(tmp_path), "aaa1111", "bbb2222")
    assert res["ok"] is True
    assert res["pending_count"] == 100
    assert res["dropped_count"] == 5

    q = mr.load_queue(str(tmp_path))
    assert q["metrics"]["pending_count"] == 100
    assert q["metrics"]["dropped_count"] == 5
    assert q["metrics"]["cap"] == 100


def test_refresh_queue_progress_tracks_status_change_and_edit_once(
    tmp_path: Path, monkeypatch
) -> None:
    _isolate_local_only(monkeypatch, tmp_path)
    monkeypatch.setattr(
        mr,
        "collect_semantic_changed_files",
        lambda ws, b, h: ["botex/server/chat.py"],
    )
    t0 = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)
    p_dep = _write_memory(
        tmp_path,
        "mem_dep",
        title="To deprecate",
        body="See botex/server/chat.py",
        mtime=t0.timestamp() - 10,
    )
    p_edit = _write_memory(
        tmp_path,
        "mem_edit",
        title="To edit",
        body="See botex/server/chat.py",
        mtime=t0.timestamp() - 10,
    )
    mr.reconcile_deploy_memory(str(tmp_path), "aaa1111", "bbb2222", now=t0)

    # Deprecate first target memory; touch second with strictly newer mtime.
    _write_memory(
        tmp_path,
        "mem_dep",
        title="To deprecate",
        body="See botex/server/chat.py",
        status="deprecated",
        mtime=t0.timestamp() + 30,
    )
    orig_edit_text = p_edit.read_text(encoding="utf-8")
    os.utime(p_edit, (t0.timestamp() + 60, t0.timestamp() + 60))

    t1 = t0 + timedelta(hours=1)
    r1 = mr.refresh_queue_progress(str(tmp_path), now=t1)
    assert r1["processed_now"] == 2
    assert r1["queue_processed_today"] == 2
    assert r1["pending_count"] == 0
    assert p_edit.read_text(encoding="utf-8") == orig_edit_text
    assert p_dep.exists()

    # Running again must not double-count.
    r2 = mr.refresh_queue_progress(str(tmp_path), now=t1 + timedelta(minutes=5))
    assert r2["processed_now"] == 0
    assert r2["queue_processed_today"] == 2

    q = mr.load_queue(str(tmp_path))
    reasons = {e["memory_id"]: e["processed_reason"] for e in q["entries"]}
    assert reasons == {"mem_dep": "status_changed", "mem_edit": "memory_edited"}
    assert (
        json.loads(
            (tmp_path / ".botex" / "curator" / "memory_reconciliation_queue.json").read_text(
                encoding="utf-8"
            )
        )["metrics"]["queue_processed_per_day"][t1.date().isoformat()]
        == 2
    )


def test_project_isolation_and_empty_project_requires_tag_path(tmp_path: Path, monkeypatch) -> None:
    _isolate_local_only(monkeypatch, tmp_path)
    _write_memory(
        tmp_path,
        "mem_other_proj",
        title="Other project note",
        body="Mentions botex/server/chat.py explicitly.",
        project="witcher3",
    )
    _write_memory(
        tmp_path,
        "mem_botex_proj",
        title="Botex note",
        body="Mentions botex/server/chat.py explicitly.",
        project="botex",
    )
    _write_memory(
        tmp_path,
        "mem_empty_no_tag",
        title="Unassigned no tag",
        body="Mentions botex/server/chat.py without path tag.",
    )
    _write_memory(
        tmp_path,
        "mem_empty_tagged",
        title="Unassigned tagged",
        body="General server quirk.",
        tags=["path:botex/server"],
    )

    entries = mr.scan_memory_implications(str(tmp_path), ["botex/server/chat.py"], project="botex")
    assert {e["memory_id"] for e in entries} == {"mem_botex_proj", "mem_empty_tagged"}


def test_decision_and_context_require_explicit_tag_path(tmp_path: Path, monkeypatch) -> None:
    _isolate_local_only(monkeypatch, tmp_path)
    _write_memory(
        tmp_path,
        "mem_dec_tagged",
        title="Decision with path tag",
        body="Keep strict check.",
        kind="decision",
        tags=["path:botex/server/chat.py"],
    )
    _write_memory(
        tmp_path,
        "mem_dec_untagged",
        title="Decision without path tag",
        body="Mentions botex/server/chat.py in prose only.",
        kind="decision",
    )
    _write_memory(
        tmp_path,
        "mem_ctx_tagged",
        title="Context with path tag",
        body="Context note.",
        kind="context",
        tags=["path:botex/server"],
    )
    _write_memory(
        tmp_path,
        "mem_ctx_untagged",
        title="Context without path tag",
        body="Mentions botex/server/chat.py in prose only.",
        kind="context",
    )

    entries = mr.scan_memory_implications(str(tmp_path), ["botex/server/chat.py"])
    assert {e["memory_id"] for e in entries} == {"mem_dec_tagged", "mem_ctx_tagged"}


def test_generic_basename_suppressed_and_unrelated_test_does_not_escalate(
    tmp_path: Path, monkeypatch
) -> None:
    _isolate_local_only(monkeypatch, tmp_path)
    _write_memory(
        tmp_path,
        "mem_generic",
        title="Config quirk",
        body="Check config.py defaults.",
    )
    _write_memory(
        tmp_path,
        "mem_specific",
        title="Specific chat quirk",
        body="botex/server/chat.py returned 413 once.",
    )

    entries = mr.scan_memory_implications(
        str(tmp_path),
        ["botex/server/config.py", "botex/server/chat.py", "tests/test_unrelated_module.py"],
    )
    by_id = {e["memory_id"]: e for e in entries}
    assert "mem_generic" not in by_id
    assert by_id["mem_specific"]["classification"] == "needs_review"


def test_dedup_pending_across_deploy_windows_preserves_due_at(tmp_path: Path, monkeypatch) -> None:
    _isolate_local_only(monkeypatch, tmp_path)
    _write_memory(
        tmp_path,
        "mem_repeat",
        title="Repeated hit",
        body="Issue in botex/server/chat.py and botex/server/ws.py",
    )

    t0 = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=24)

    monkeypatch.setattr(
        mr, "collect_semantic_changed_files", lambda ws, b, h: ["botex/server/chat.py"]
    )
    r1 = mr.reconcile_deploy_memory(str(tmp_path), "aaa1111", "bbb2222", now=t0)
    assert r1["entries_added"] == 1

    monkeypatch.setattr(
        mr,
        "collect_semantic_changed_files",
        lambda ws, b, h: ["botex/server/ws.py", "tests/test_ws.py"],
    )
    r2 = mr.reconcile_deploy_memory(str(tmp_path), "bbb2222", "ccc3333", now=t1)
    assert r2["entries_added"] == 0
    assert r2["entries_updated"] == 1
    assert r2["pending_count"] == 1

    q = mr.load_queue(str(tmp_path))
    assert len(q["entries"]) == 1
    entry = q["entries"][0]
    assert entry["created_at"] == t0.isoformat()
    assert entry["due_at"] == (t0 + timedelta(hours=72)).isoformat()
    assert entry["last_seen_at"] == t1.isoformat()
    assert entry["classification"] == "probably_stale"
    assert "test_evidence" in entry["reason_codes"]
    assert set(entry["evidence_files"]) == {
        "botex/server/chat.py",
        "botex/server/ws.py",
    }


def test_claim_pending_entries_orders_by_priority_then_oldest_due_and_limits(tmp_path):
    t0 = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
    q = mr._empty_queue(str(tmp_path), now=t0)
    q["entries"] = [
        {
            "queue_id": "q_rev_old",
            "memory_id": "m_rev",
            "classification": "needs_review",
            "status": "pending",
            "created_at": t0.isoformat(),
            "due_at": (t0 + timedelta(hours=1)).isoformat(),
        },
        {
            "queue_id": "q_stale_new",
            "memory_id": "m_stale_new",
            "classification": "probably_stale",
            "status": "pending",
            "created_at": t0.isoformat(),
            "due_at": (t0 + timedelta(hours=48)).isoformat(),
        },
        {
            "queue_id": "q_stale_old",
            "memory_id": "m_stale_old",
            "classification": "probably_stale",
            "status": "pending",
            "created_at": t0.isoformat(),
            "due_at": (t0 + timedelta(hours=12)).isoformat(),
        },
        {
            "queue_id": "q_scope",
            "memory_id": "m_scope",
            "classification": "needs_scope_narrowing",
            "status": "pending",
            "created_at": t0.isoformat(),
            "due_at": (t0 + timedelta(hours=6)).isoformat(),
        },
        {
            "queue_id": "q_done",
            "memory_id": "m_done",
            "classification": "probably_stale",
            "status": "processed",
            "created_at": t0.isoformat(),
            "due_at": t0.isoformat(),
        },
    ]
    mr._recompute_counts(q, now=t0)
    mr._save_queue_atomic(str(tmp_path), q)

    claimed = mr.claim_pending_entries(str(tmp_path), limit=3, now=t0)
    assert [e["queue_id"] for e in claimed] == ["q_stale_old", "q_stale_new", "q_scope"]
    assert mr.claim_pending_entries(str(tmp_path), limit=0, now=t0) == []


def test_resolve_queue_entry_validates_masks_and_renders_recently_resolved(tmp_path):
    t0 = datetime(2026, 12, 29, 1, 0, tzinfo=timezone.utc)
    q = mr._empty_queue(str(tmp_path), now=t0)
    q["entries"] = [
        {
            "queue_id": "q_1",
            "memory_id": "m_1",
            "classification": "probably_stale",
            "status": "pending",
            "created_at": t0.isoformat(),
            "due_at": (t0 + timedelta(hours=72)).isoformat(),
        }
    ]
    mr._recompute_counts(q, now=t0)
    mr._save_queue_atomic(str(tmp_path), q)

    with pytest.raises(ValueError):
        mr.resolve_queue_entry(str(tmp_path), "q_1", resolution="bogus_verdict", now=t0)

    res = mr.resolve_queue_entry(
        str(tmp_path),
        "q_1",
        resolution="still_valid",
        reason="verified with key sk-or-v1-1234567890abcdef1234567890abcdef",
        now=t0,
    )
    assert res["ok"] is True
    assert res["resolution"] == "still_valid"
    assert res["pending_count"] == 0
    assert res["queue_processed_today"] == 1

    loaded = mr.load_queue(str(tmp_path))
    entry = loaded["entries"][0]
    assert entry["status"] == "processed"
    assert entry["resolution"] == "still_valid"
    assert "sk-or-v1-" not in entry["resolution_reason"]

    md = mr.render_queue_vault_markdown(loaded)
    assert "Processed today:" in md
    assert "## Recently Resolved" in md
    assert "`m_1` -> `still_valid`" in md


def test_reconcile_project_changes_without_git_and_truncated(tmp_path, monkeypatch):
    def _no_git(*_args, **_kwargs):
        raise AssertionError("reconcile_project_changes must not invoke git")

    monkeypatch.setattr(mr, "_run_git", _no_git)
    monkeypatch.setattr(
        mr,
        "scan_memory_implications",
        lambda _ws, files, project="", now=None: [
            {
                "memory_id": "mem_edge_1",
                "title": f"{project} note",
                "status": "pending",
                "classification": "likely_stale",
                "reason_codes": ["file_match"],
                "evidence_files": list(files),
                "memory_tags": [f"project:{project}"],
                "memory_scope": "global",
                "scope_bindings": {"project": project},
                "created_at": "2026-12-29T10:00:00+00:00",
                "due_at": "2026-12-30T10:00:00+00:00",
            }
        ],
    )

    res = mr.reconcile_project_changes(
        str(tmp_path),
        project="witcher3",
        base_sha="1111111",
        head_sha="2222222",
        changed_files=["scripts/combat.ws", ".git/HEAD", "scripts/combat.ws"],
        truncated=True,
        now=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc),
    )
    assert res["ok"] is True
    assert res["entries_added"] == 1
    assert res["truncated"] is True
    loaded = mr.load_queue(str(tmp_path))
    assert loaded["truncated"] is True
    assert loaded["changed_files"] == ["scripts/combat.ws"]


def test_reconcile_project_changes_persists_commit_subjects_and_attempt_count(
    tmp_path, monkeypatch
):
    """Plan 175 Step 3: sanitized subjects persist/merge, attempts increment, map reads open items."""
    monkeypatch.setattr(
        mr,
        "scan_memory_implications",
        lambda _ws, files, project="", now=None: [
            {
                "memory_id": "mem_subj",
                "title": "Subject note",
                "status": "pending",
                "classification": "needs_review",
                "reason_codes": ["file_match"],
                "evidence_files": list(files),
                "memory_tags": [],
                "memory_scope": "local",
                "scope_bindings": {},
                "created_at": "2026-12-29T10:00:00+00:00",
                "due_at": "2026-12-30T10:00:00+00:00",
            }
        ],
    )
    t0 = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)
    subjects = ["bad\x01subject", ""] + [f"feat: change {i}" for i in range(25)]
    res = mr.reconcile_project_changes(
        str(tmp_path),
        project="botex",
        base_sha="aaa1111",
        head_sha="bbb2222",
        changed_files=[
            "botex/server/chat.py",
            "botex/server/ws.py",
            "botex/ops/curator.py",
            "botex/memory/memory.py",
            "botex/tools/security.py",
            "botex/server/api.py",
        ],
        commit_subjects=subjects,
        now=t0,
    )
    assert res["ok"] is True
    entry = mr.load_queue(str(tmp_path))["entries"][0]
    assert entry["commit_subjects"][0] == "badsubject"
    assert len(entry["commit_subjects"]) == 20
    assert all(len(s) <= 120 for s in entry["commit_subjects"])

    # Merge into the existing pending entry unions subjects, keeping newer ones first, capped at 20.
    res2 = mr.reconcile_project_changes(
        str(tmp_path),
        project="botex",
        base_sha="bbb2222",
        head_sha="ccc3333",
        changed_files=["botex/server/chat.py"],
        commit_subjects=["feat: change 19", "fix: fresh subject"],
        now=t0 + timedelta(hours=1),
    )
    assert res2["entries_updated"] == 1
    merged = mr.load_queue(str(tmp_path))["entries"][0]["commit_subjects"]
    assert len(merged) == 20
    assert merged[:2] == ["feat: change 19", "fix: fresh subject"]
    assert "badsubject" in merged

    # record_queue_attempt bumps attempt_count and returns the new int count.
    qid = entry["queue_id"]
    assert mr.record_queue_attempt(str(tmp_path), qid) == 1
    assert mr.record_queue_attempt(str(tmp_path), qid) == 2
    assert mr.record_queue_attempt(str(tmp_path), "missing_qid") == 0
    assert mr.load_queue(str(tmp_path))["entries"][0]["attempt_count"] == 2

    # Map covers pending entries with evidence capped at 5 ...
    merged_entry = mr.load_queue(str(tmp_path))["entries"][0]
    pmap = mr.get_pending_reconciliation_map(str(tmp_path))
    assert pmap == {"mem_subj": merged_entry["evidence_files"][:5]}

    # ... and flagged_review resolutions.
    mr.resolve_queue_entry(str(tmp_path), qid, resolution="flagged_review", reason="hitl_required")
    assert mr.get_pending_reconciliation_map(str(tmp_path)) == {
        "mem_subj": merged_entry["evidence_files"][:5]
    }

    # Corrupt queue degrades to an empty map.
    queue_path = tmp_path / ".botex" / "curator" / "memory_reconciliation_queue.json"
    queue_path.write_text("{not-json", encoding="utf-8")
    assert mr.get_pending_reconciliation_map(str(tmp_path)) == {}
