"""Tests for the compiled-truth human-in-the-loop review pipeline."""

import re
from pathlib import Path

from botex import memory as mem
from botex.memory import truth_proposals as tp


def _write_note(vault: Path, note_id: str, body: str, extra_fm: str = "") -> Path:
    vault.mkdir(parents=True, exist_ok=True)
    text = (
        f"---\ntitle: {note_id}\nkind: decision\ntags: []\nstatus: active\n"
        f"confidence: 1.0\n{extra_fm}---\n\n{body}\n"
    )
    path = vault / f"{note_id}.md"
    path.write_text(text, encoding="utf-8")
    return path


def _local_vault(ws: Path) -> Path:
    return ws / ".botex" / "memory"


def test_create_and_dedupe(tmp_path):
    ws = str(tmp_path)
    _write_note(_local_vault(tmp_path), "mem_t1", "Body text.")

    res = tp.create_proposal(
        workspace_dir=ws,
        target_id="mem_t1",
        truth_text="Synteza jeden",
        sources=["mem_a"],
        cluster_hash="abcd1234",
        prompt_version="ct-v1",
    )
    assert res["ok"] is True
    assert res["deduped"] is False

    dup = tp.create_proposal(
        workspace_dir=ws,
        target_id="mem_t1",
        truth_text="Synteza dwa",
        sources=["mem_a"],
        cluster_hash="abcd1234",
        prompt_version="ct-v1",
    )
    assert dup["ok"] is True
    assert dup["deduped"] is True
    assert dup["id"] == res["id"]

    other = tp.create_proposal(
        workspace_dir=ws,
        target_id="mem_t1",
        truth_text="Synteza trzy",
        sources=["mem_a"],
        cluster_hash="ffff9999",
        prompt_version="ct-v1",
    )
    assert other["ok"] is True
    assert other["deduped"] is False
    assert other["id"] != res["id"]

    listing = tp.list_proposals(workspace_dir=ws, status="pending")
    assert listing["count"] == 2


def test_create_missing_target_fails(tmp_path):
    res = tp.create_proposal(
        workspace_dir=str(tmp_path),
        target_id="mem_nonexistent",
        truth_text="x",
        cluster_hash="h",
    )
    assert res["ok"] is False
    assert "not found" in res["error"]


def test_decide_accept_applies_section(tmp_path):
    ws = str(tmp_path)
    note = _write_note(_local_vault(tmp_path), "mem_t2", "Original body.")
    res = tp.create_proposal(
        workspace_dir=ws,
        target_id="mem_t2",
        truth_text="Skompilowana prawda o decyzji.",
        cluster_hash="hash0001",
        prompt_version="ct-v1",
    )
    prop_id = res["id"]

    out = tp.decide_proposal(workspace_dir=ws, proposal_id=prop_id, decision="accept")
    assert out["ok"] is True
    assert out["status"] == "accepted"
    assert out["applied"] is True

    raw = note.read_text(encoding="utf-8")
    assert "## Compiled Truth" in raw
    assert "Skompilowana prawda o decyzji." in raw
    assert "<!-- curator:ct hash0001 -->" in raw
    assert "Original body." in raw
    assert re.search(r"compiled_truth:\s*true", raw)


def test_decide_reject_pending_leaves_note_untouched(tmp_path):
    ws = str(tmp_path)
    note = _write_note(_local_vault(tmp_path), "mem_t3", "Original body.")
    before = note.read_text(encoding="utf-8")
    res = tp.create_proposal(
        workspace_dir=ws,
        target_id="mem_t3",
        truth_text="Propozycja do odrzucenia.",
        cluster_hash="hash0002",
    )
    out = tp.decide_proposal(workspace_dir=ws, proposal_id=res["id"], decision="reject")
    assert out["ok"] is True
    assert out["status"] == "rejected"
    assert out["applied"] is False
    assert note.read_text(encoding="utf-8") == before


def test_decide_reject_on_applied_removes_section(tmp_path):
    ws = str(tmp_path)
    note = _write_note(
        _local_vault(tmp_path),
        "mem_t4",
        "Body.\n\n## Compiled Truth\n\nStara synteza.\n\n<!-- curator:ct hash0003 -->\n\n## Timeline\n\n- log\n",
    )
    res = tp.create_proposal(
        workspace_dir=ws,
        target_id="mem_t4",
        truth_text="Stara synteza.",
        cluster_hash="hash0003",
        status="auto",
        applied=True,
    )
    out = tp.decide_proposal(workspace_dir=ws, proposal_id=res["id"], decision="reject")
    assert out["ok"] is True
    assert out["applied"] is False

    raw = note.read_text(encoding="utf-8")
    assert "Compiled Truth" not in raw
    assert "Stara synteza." not in raw
    assert "curator:ct" not in raw
    assert "## Timeline" in raw
    assert "Body." in raw
    assert re.search(r"compiled_truth:\s*false", raw) or "compiled_truth" not in raw


def test_decide_accept_on_already_applied_is_mutation_noop(tmp_path):
    ws = str(tmp_path)
    note = _write_note(
        _local_vault(tmp_path),
        "mem_t5",
        "Body.\n\n## Compiled Truth\n\nJuz zaaplikowane.\n\n<!-- curator:ct hash0004 -->\n",
    )
    before = note.read_text(encoding="utf-8")
    res = tp.create_proposal(
        workspace_dir=ws,
        target_id="mem_t5",
        truth_text="Juz zaaplikowane.",
        cluster_hash="hash0004",
        status="auto",
        applied=True,
    )
    out = tp.decide_proposal(workspace_dir=ws, proposal_id=res["id"], decision="accept")
    assert out["ok"] is True
    assert out["status"] == "accepted"
    assert note.read_text(encoding="utf-8") == before


def test_already_decided_is_rejected(tmp_path):
    ws = str(tmp_path)
    _write_note(_local_vault(tmp_path), "mem_t6", "Body.")
    res = tp.create_proposal(
        workspace_dir=ws,
        target_id="mem_t6",
        truth_text="x",
        cluster_hash="hash0005",
    )
    first = tp.decide_proposal(workspace_dir=ws, proposal_id=res["id"], decision="accept")
    assert first["ok"] is True
    second = tp.decide_proposal(workspace_dir=ws, proposal_id=res["id"], decision="reject")
    assert second["ok"] is False
    assert "already decided" in second["error"]


def test_version_stats_and_gate(tmp_path):
    ws = str(tmp_path)
    _write_note(_local_vault(tmp_path), "mem_t7", "Body.")
    # 8 accepted, 2 rejected for ct-v1 -> rate 0.8
    for i in range(10):
        res = tp.create_proposal(
            workspace_dir=ws,
            target_id="mem_t7",
            truth_text=f"v1 prop {i}",
            cluster_hash=f"h1_{i}",
            prompt_version="ct-v1",
        )
        verdict = "accept" if i < 8 else "reject"
        tp.decide_proposal(workspace_dir=ws, proposal_id=res["id"], decision=verdict)
    # legacy rows must not enter the evidence base
    tp.create_proposal(
        workspace_dir=ws,
        target_id="mem_t7",
        truth_text="legacy",
        cluster_hash="legacy_h",
        legacy=True,
        status="auto",
        applied=True,
    )

    stats = tp.version_stats(workspace_dir=ws)
    row = next(v for v in stats["versions"] if v["prompt_version"] == "ct-v1")
    assert row["accepted"] == 8
    assert row["rejected"] == 2
    assert row["decided"] == 10
    assert abs(row["accept_rate"] - 0.8) < 1e-6

    gate = tp.evaluate_auto_gate(
        workspace_dir=ws, prompt_version="ct-v1", min_reviews=10, accept_rate=0.8
    )
    assert gate["mode"] == "auto"
    assert gate["reason"] == "earned_autonomy"

    # unknown version has no evidence -> manual review
    gate_new = tp.evaluate_auto_gate(workspace_dir=ws, prompt_version="ct-v2")
    assert gate_new["mode"] == "review"
    assert gate_new["reason"] == "insufficient_reviews"


def test_gate_revocation_on_low_acceptance(tmp_path):
    ws = str(tmp_path)
    _write_note(_local_vault(tmp_path), "mem_t8", "Body.")
    for i in range(10):
        res = tp.create_proposal(
            workspace_dir=ws,
            target_id="mem_t8",
            truth_text=f"prop {i}",
            cluster_hash=f"h8_{i}",
            prompt_version="ct-v1",
        )
        verdict = "accept" if i < 4 else "reject"
        tp.decide_proposal(workspace_dir=ws, proposal_id=res["id"], decision=verdict)

    gate = tp.evaluate_auto_gate(
        workspace_dir=ws, prompt_version="ct-v1", min_reviews=10, accept_rate=0.8, revoke_rate=0.5
    )
    assert gate["mode"] == "review"
    assert gate["reason"] == "revoked_low_acceptance"


def test_seed_legacy_extracts_existing_sections(tmp_path):
    ws = str(tmp_path)
    _write_note(
        _local_vault(tmp_path),
        "mem_t9",
        "Body.\n\n## Compiled Truth\n\nLegacy synteza z [[mem_src1]] i [[mem_src2]].\n\n"
        "<!-- curator:ct deadbeef -->\n\n## Timeline\n\n- x\n",
    )
    _write_note(_local_vault(tmp_path), "mem_t10", "Czysta notatka bez sekcji.")

    res = tp.seed_legacy(workspace_dir=ws)
    assert res["ok"] is True
    assert res["seeded"] == 1
    assert res["errors"] == 0

    listing = tp.list_proposals(workspace_dir=ws, status="pending")
    assert listing["count"] == 1
    prop = listing["proposals"][0]
    assert prop["legacy"] is True
    assert prop["applied"] is True
    assert prop["target_id"] == "mem_t9"
    assert prop["cluster_hash"] == "deadbeef"
    assert "mem_src1" in prop["sources"]
    assert "mem_src2" in prop["sources"]
    assert "curator:ct" not in prop["truth_text"]

    # re-run is idempotent (dedupe on target+hash)
    again = tp.seed_legacy(workspace_dir=ws)
    assert again["seeded"] == 0

    # rejecting the legacy row un-applies the section
    out = tp.decide_proposal(workspace_dir=ws, proposal_id=prop["id"], decision="reject")
    assert out["ok"] is True
    raw = (_local_vault(tmp_path) / "mem_t9.md").read_text(encoding="utf-8")
    assert "Compiled Truth" not in raw
    assert "## Timeline" in raw


def test_patch_memory_section_remove(tmp_path):
    ws = str(tmp_path)
    _write_note(
        _local_vault(tmp_path),
        "mem_t11",
        "Body.\n\n## Compiled Truth\n\nDo usuniecia.\n\n```\n## naglowek w fence\n```\n\n"
        "koniec fence.\n\n## Timeline\n\n- log\n",
    )
    # removing is fence-aware: the fence interior must not cut the section early
    res = mem.patch_memory_section(
        workspace_dir=ws, memory_id="mem_t11", section="Compiled Truth", scope="all", remove=True
    )
    assert res["ok"] is True
    raw = (_local_vault(tmp_path) / "mem_t11.md").read_text(encoding="utf-8")
    assert "Compiled Truth" not in raw
    assert "Do usuniecia." not in raw
    assert "## naglowek w fence" not in raw
    assert "## Timeline" in raw
    assert "Body." in raw

    # idempotent no-op when the section is already absent
    again = mem.patch_memory_section(
        workspace_dir=ws, memory_id="mem_t11", section="Compiled Truth", scope="all", remove=True
    )
    assert again["ok"] is True
    assert again.get("removed") is False


def test_unique_index_blocks_duplicate_pair(tmp_path):
    ws = str(tmp_path)
    _write_note(_local_vault(tmp_path), "mem_dup", "Body.")
    tp.create_proposal(workspace_dir=ws, target_id="mem_dup", truth_text="A", cluster_hash="h1")
    conn = mem._get_index_db(_local_vault(tmp_path))
    try:
        tp._ensure_truth_table(conn)
        try:
            conn.execute(
                "INSERT INTO truth_proposals (id, target_id, truth_text, cluster_hash)"
                " VALUES ('prop_x','mem_dup','t','h1')"
            )
            conn.commit()
            raise AssertionError("UNIQUE constraint did not fire")
        except Exception as exc:
            assert "UNIQUE" in str(exc)
    finally:
        conn.close()


def test_seed_legacy_and_augment_mask_secrets(tmp_path):
    ws = str(tmp_path)
    body = (
        "## Compiled Truth\n<!-- curator:ct abcd1234 -->\n"
        "config AKIAIOSFODNN7EXAMPLE ends here\n\n## Other\nrest\n"
    )
    _write_note(_local_vault(tmp_path), "mem_sec", body)
    res = tp.seed_legacy(workspace_dir=ws)
    assert res["seeded"] == 1
    listing = tp.list_proposals(workspace_dir=ws, status="pending")
    prop = listing["proposals"][0]
    assert "AKIAIOSFODNN7EXAMPLE" not in prop["truth_text"]
    assert "AKIAIOSFODNN7EXAMPLE" not in prop.get("current_section_text", "")


def _decided(ws, target, n_accepts, n_rejects, seed):
    for i in range(n_accepts + n_rejects):
        r = tp.create_proposal(
            workspace_dir=ws,
            target_id=target,
            truth_text=f"t{i}",
            cluster_hash=f"{seed}{i:03d}",
            prompt_version="ct-v1",
        )
        assert r["ok"] is True
        tp.decide_proposal(
            workspace_dir=ws,
            proposal_id=r["id"],
            decision="accept" if i < n_accepts else "reject",
            origin="t",
        )


def test_gate_threshold_boundaries(tmp_path):
    ws = str(tmp_path)
    _write_note(_local_vault(tmp_path), "mem_g", "Body.")
    _decided(ws, "mem_g", 8, 2, "a")
    gate = tp.evaluate_auto_gate(
        workspace_dir=ws,
        prompt_version="ct-v1",
        min_reviews=10,
        accept_rate=0.8,
        revoke_rate=0.5,
    )
    assert gate["mode"] == "auto"
    _decided(ws, "mem_g", 0, 7, "b")
    gate = tp.evaluate_auto_gate(
        workspace_dir=ws,
        prompt_version="ct-v1",
        min_reviews=10,
        accept_rate=0.8,
        revoke_rate=0.5,
    )
    assert gate["mode"] == "review"
    assert gate["reason"] == "revoked_low_acceptance"


def test_remove_section_unclosed_fence_and_crlf(tmp_path):
    ws = str(tmp_path)
    vault = _local_vault(tmp_path)
    body = (
        "## Compiled Truth\r\n<!-- curator:ct abcd1234 -->\r\n"
        "```python\r\nunclosed fence keeps going\r\n"
        "## Fake Heading Inside Fence\r\n"
    )
    path = _write_note(vault, "mem_f", body)
    res = mem.patch_memory_section(
        workspace_dir=ws,
        memory_id="mem_f",
        section="Compiled Truth",
        scope="all",
        remove=True,
    )
    assert res.get("ok") is True
    text = path.read_text(encoding="utf-8")
    assert "Compiled Truth" not in text


def test_gate_boundary_rate_equals_revoke(tmp_path):
    ws = str(tmp_path)
    _write_note(_local_vault(tmp_path), "mem_gb", "Body.")
    _decided(ws, "mem_gb", 5, 5, "eq")
    gate = tp.evaluate_auto_gate(
        workspace_dir=ws,
        prompt_version="ct-v1",
        min_reviews=10,
        accept_rate=0.8,
        revoke_rate=0.5,
    )
    assert gate["mode"] == "review"
    assert gate["reason"] == "revoked_low_acceptance"


def test_concurrent_create_proposal_dedupes(tmp_path):
    import sqlite3
    import threading

    ws = str(tmp_path)
    _write_note(_local_vault(tmp_path), "mem_cc", "Body.")
    results = []

    def _worker(i):
        results.append(
            tp.create_proposal(
                workspace_dir=ws,
                target_id="mem_cc",
                truth_text=f"concurrent {i}",
                cluster_hash="race_hash",
                prompt_version="ct-v1",
            )
        )

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(results) == 6
    assert all(r["ok"] for r in results), results
    fresh = [r for r in results if not r.get("deduped")]
    assert len(fresh) == 1
    winner_id = fresh[0]["id"]
    assert all(r["id"] == winner_id for r in results)

    conn = sqlite3.connect(str((_local_vault(tmp_path) / "index.db").resolve()), timeout=5.0)
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM truth_proposals WHERE target_id='mem_cc' AND cluster_hash='race_hash';"
        ).fetchone()[0]
    finally:
        conn.close()
    assert n == 1


def test_remove_no_stray_cr_and_spacing(tmp_path):
    ws = str(tmp_path)
    vault = _local_vault(tmp_path)
    body = (
        "## Notes\r\nkeep this section\r\n\r\n"
        "## Compiled Truth\r\nsynthesis text\r\n<!-- curator:ct abcd1234 -->\r\n\r\n"
        "## Timeline\r\n- audit entry\r\n"
    )
    path = _write_note(vault, "mem_sp", body)
    res = mem.patch_memory_section(
        workspace_dir=ws,
        memory_id="mem_sp",
        section="Compiled Truth",
        scope="all",
        remove=True,
    )
    assert res.get("ok") is True
    assert res.get("removed") is True
    text = path.read_text(encoding="utf-8")
    assert "Compiled Truth" not in text
    assert "\r" not in text
    assert "keep this section\n\n## Timeline" in text


def test_list_proposals_masks_truth_text(tmp_path):
    ws = str(tmp_path)
    _write_note(_local_vault(tmp_path), "mem_mk", "Body.")
    res = tp.create_proposal(
        workspace_dir=ws,
        target_id="mem_mk",
        truth_text="token is AKIAIOSFODNN7EXAMPLE here",
        cluster_hash="mk1",
        prompt_version="ct-v1",
    )
    assert res["ok"] is True
    listing = tp.list_proposals(workspace_dir=ws, status="pending")
    prop = next(p for p in listing["proposals"] if p["id"] == res["id"])
    assert "AKIAIOSFODNN7EXAMPLE" not in prop["truth_text"]


def test_list_proposals_scans_vault_dir_once(tmp_path, monkeypatch):
    """Listing N proposals must enumerate each vault dir at most once."""
    ws = str(tmp_path)
    vault = _local_vault(tmp_path)
    _write_note(
        vault,
        "mem_scan",
        "Body.\n\n## Compiled Truth\n\nStara synteza.\n\n<!-- curator:ct sc1 -->\n",
    )
    for i in range(5):
        tp.create_proposal(
            workspace_dir=ws,
            target_id="mem_scan",
            truth_text=f"Nowa synteza {i}",
            cluster_hash=f"scan_{i}",
        )

    real_iterdir = Path.iterdir
    seen = []
    vault_resolved = vault.resolve()

    def _counting_iterdir(self):
        seen.append(self)
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _counting_iterdir)
    listing = tp.list_proposals(workspace_dir=ws, status="pending")
    assert listing["count"] == 5
    vault_calls = [p for p in seen if p.resolve() == vault_resolved]
    assert len(vault_calls) == 1
    # shared target note is read once; every row still gets review context
    assert all(p.get("current_section_text") for p in listing["proposals"])
