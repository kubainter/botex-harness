"""Tests for deterministic Compiled Truth hygiene (curator step 6g)."""

from pathlib import Path

from botex import memory as mem
from botex.memory import truth_proposals as tp
from botex.ops.curator import ct_hygiene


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


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_classify_ct_patterns():
    assert ct_hygiene._classify_ct("") == "empty"
    assert ct_hygiene._classify_ct("   \n\n[[only-links]]") == "empty"
    assert ct_hygiene._classify_ct("### Original Prompt\n\nDo the thing.") == "prompt_artifact"
    assert ct_hygiene._classify_ct("## Review checklist\n\n1. CORRECTNESS") == "prompt_artifact"
    assert ct_hygiene._classify_ct("code ``` fence leaked") == "prompt_artifact"
    assert ct_hygiene._classify_ct("Branch ready. Do not push or PR yet.") == "ephemeral_status"
    assert ct_hygiene._classify_ct("Final local gate 2026-12-05 green.") == ("ephemeral_status")
    good = (
        "The decision records that Caddy terminates TLS on the VPS and the "
        "backend listens on 127.0.0.1:8000 behind it [[mem_a]]."
    )
    assert ct_hygiene._classify_ct(good) is None


def test_removes_empty_ct_and_clears_flag(tmp_path):
    ws = str(tmp_path)
    note = _write_note(
        _local_vault(tmp_path),
        "mem_empty",
        "## Body\n\nReal content.\n\n## Compiled Truth\n\n## Related\n\n- [[x]]\n",
        extra_fm="compiled_truth: true\n",
    )
    stats = ct_hygiene.run_ct_hygiene(workspace_dir=ws, scope="local")
    assert stats["ok"] is True
    assert [r["id"] for r in stats["removed_garbage"]] == ["mem_empty"]
    raw = _read(note)
    assert "## Compiled Truth" not in raw
    assert "## Related" in raw
    assert "compiled_truth: false" in raw or "compiled_truth:" not in raw


def test_removes_prompt_artifact_ct(tmp_path):
    ws = str(tmp_path)
    note = _write_note(
        _local_vault(tmp_path),
        "mem_receipt",
        "## Task Receipt: abc\n\nbody\n\n## Compiled Truth\n\n### Original Prompt\n\n"
        "Review this PR.\n```\n## Review checklist\n```\n",
    )
    stats = ct_hygiene.run_ct_hygiene(workspace_dir=ws, scope="local")
    assert [r["id"] for r in stats["removed_garbage"]] == ["mem_receipt"]
    assert "Original Prompt" not in _read(note)


def test_frozen_and_deprecated_notes_are_protected(tmp_path):
    ws = str(tmp_path)
    vault = _local_vault(tmp_path)
    human = _write_note(
        vault,
        "mem_human",
        "body\n\n## Compiled Truth\n\n### GOAL leaked prompt\n",
        extra_fm="source: human\ncompiled_truth: true\n",
    )
    frozen = _write_note(
        vault,
        "mem_frozen",
        "body\n\n## Compiled Truth\n\nempty-ish\n",
        extra_fm="tags: [frozen]\ncompiled_truth: true\n",
    )
    dep = _write_note(
        vault,
        "mem_dep",
        "body\n\n## Compiled Truth\n\n### ROLE leaked\n",
        extra_fm="status: deprecated\n",
    )
    stats = ct_hygiene.run_ct_hygiene(workspace_dir=ws, scope="local")
    assert stats["protected"] == 3
    assert stats["removed_garbage"] == []
    for p in (human, frozen, dep):
        assert "## Compiled Truth" in _read(p)


def test_healthy_ct_untouched(tmp_path):
    ws = str(tmp_path)
    note = _write_note(
        _local_vault(tmp_path),
        "mem_good",
        "body\n\n## Compiled Truth\n\nA solid synthesized summary of the "
        "cluster decision with enough prose to be meaningful [[mem_a]].\n\n"
        "<!-- curator:ct abc123 -->\n\n## Related\n\n- [[mem_a]]\n",
        extra_fm="compiled_truth: true\n",
    )
    before = _read(note)
    stats = ct_hygiene.run_ct_hygiene(workspace_dir=ws, scope="local")
    assert stats["healthy"] == 1
    assert _read(note) == before


def test_residue_rebuilt_from_latest_decided_proposal(tmp_path):
    ws = str(tmp_path)
    vault = _local_vault(tmp_path)
    # Simulate oracle-vps damage: new apply left stray H2 blocks with old markers.
    note = _write_note(
        vault,
        "mem_residue",
        "## Body\n\nreal body\n\n## Compiled Truth\n\n"
        "## Old Synthesis Title (2026-01-01)\n\nnew good text\n\n"
        "<!-- curator:ct a1b2c3d4 -->\n\n"
        "## Old Synthesis Title (2026-01-01)\n\nold residue one\n\n"
        "<!-- curator:ct f00d1111 -->\n\n"
        "## Another Stale Block\n\nstale two\n\n<!-- curator:ct f00d2222 -->\n",
        extra_fm="compiled_truth: true\n",
    )
    tp.create_proposal(
        workspace_dir=ws,
        target_id="mem_residue",
        truth_text="Canonical synthesis prose without headings.",
        cluster_hash="a1b2c3d4",
        status="accepted",
        applied=True,
    )
    stats = ct_hygiene.run_ct_hygiene(workspace_dir=ws, scope="local")
    assert len(stats["repaired"]) == 1
    raw = _read(note)
    assert raw.count("<!-- curator:ct") == 1
    assert "a1b2c3d4" in raw
    assert "Canonical synthesis prose" in raw
    assert "old residue one" not in raw
    assert "stale two" not in raw
    assert "## Old Synthesis Title" not in raw
    assert "## Body" in raw
    assert "compiled_truth: true" in raw


def test_residue_dropped_without_proposal(tmp_path):
    ws = str(tmp_path)
    note = _write_note(
        _local_vault(tmp_path),
        "mem_orphan",
        "## Body\n\nreal\n\n## Compiled Truth\n\n"
        "## Stray Old Block\n\nresidue text\n\n<!-- curator:ct f00d9999 -->\n",
        extra_fm="compiled_truth: true\n",
    )
    stats = ct_hygiene.run_ct_hygiene(workspace_dir=ws, scope="local")
    assert len(stats["dropped_orphans"]) == 1
    raw = _read(note)
    assert "## Compiled Truth" not in raw
    assert "residue text" not in raw
    assert "## Body" in raw
    assert "compiled_truth: false" in raw or "compiled_truth:" not in raw


def test_orphan_marked_sections_without_ct_removed(tmp_path):
    ws = str(tmp_path)
    note = _write_note(
        _local_vault(tmp_path),
        "mem_orphan2",
        "## Body\n\nreal\n\n## Stray Synthesis\n\norphaned\n\n"
        "<!-- curator:ct deadbeef -->\n\n## Related\n\n- [[x]]\n",
    )
    stats = ct_hygiene.run_ct_hygiene(workspace_dir=ws, scope="local")
    assert len(stats["dropped_orphans"]) == 1
    raw = _read(note)
    assert "orphaned" not in raw
    assert "## Related" in raw


def test_patch_memory_section_demotes_inner_headings(tmp_path):
    ws = str(tmp_path)
    note = _write_note(_local_vault(tmp_path), "mem_demote", "Original body.")
    res = mem.patch_memory_section(
        workspace_dir=ws,
        memory_id="mem_demote",
        section="Compiled Truth",
        new_content="Intro line.\n\n## Should Not Break Section\n\nDetails.",
        scope="local",
    )
    assert res["ok"] is True
    raw = _read(note)
    assert "### Should Not Break Section" in raw
    assert "\n## Should Not Break Section" not in raw
