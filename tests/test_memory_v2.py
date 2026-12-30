# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Unit tests for ecc.memory.v2, wikilinks, FTS5 index and RRF fusion."""

from pathlib import Path
from unittest.mock import patch
import pytest

from botex import memory
from botex.ops.curator.tag_taxonomy import _parse_expires_ts
from botex.ops.migrate_projects import SENTINEL_FILENAME, main, migrate_memory_dir


@pytest.fixture(autouse=True)
def cleanup_memory_cache():
    """Reset memory index cache after each test to prevent SQLite file locks."""
    yield
    memory.reset_memory_index_cache()


@pytest.fixture
def memory_dirs(tmp_path: Path):
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    global_dir = tmp_path / "global_memory"
    global_dir.mkdir()

    with (
        patch("botex.memory.get_global_memory_dir", return_value=global_dir),
        patch("botex.memory.get_swarm_memory_dir", return_value=None),
    ):
        yield ws_dir, global_dir


def test_wikilinks_extraction():
    """Verify regex extraction of Obsidian-style wikilinks."""
    text = "Check [[auth/jwt]] and [[ref_doc|Custom Title]] and repeated [[auth/jwt]]."
    links = memory.extract_wikilinks(text)
    assert links == ["auth/jwt", "ref_doc"]


def test_save_memory_v2_with_wikilinks_and_status(memory_dirs):
    """Verify ecc.memory.v2 saving auto-extracts links and supports status."""
    ws_dir, _ = memory_dirs
    res = memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Architecture Decision: Modular Vault",
        content="This links to [[mem_arch_01]] and [[mem_arch_02]].",
        kind="decision",
        tags=["vault", "v2"],
        status="active",
        compiled_truth=True,
    )
    assert res["ok"] is True
    assert res["links"] == ["mem_arch_01", "mem_arch_02"]
    assert res["status"] == "active"
    assert res["compiled_truth"] is True

    # Read back
    read_res = memory.read_memory(workspace_dir=str(ws_dir), memory_id=res["id"])
    assert read_res["ok"] is True
    meta = read_res["metadata"]
    assert meta["schema"] == "ecc.memory.v2"
    assert meta["links"] == ["mem_arch_01", "mem_arch_02"]
    assert meta["status"] == "active"
    assert meta["compiled_truth"] is True


def test_fts5_indexing_and_search(memory_dirs):
    """Verify SQLite WAL FTS5 full-text indexing and fast search."""
    ws_dir, _ = memory_dirs
    m1 = memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Database Optimization",
        content="PostgreSQL connection pooling configuration with PgBouncer.",
        kind="context",
        tags=["db", "postgres"],
    )
    m2 = memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Frontend Styling",
        content="Tailwind CSS design tokens and responsive flexbox layouts.",
        kind="context",
        tags=["frontend", "css"],
    )

    # Search with keyword matching PostgreSQL
    res_db = memory.search_memory(workspace_dir=str(ws_dir), query="PostgreSQL")
    assert res_db["ok"] is True
    assert res_db["count"] >= 1
    ids = [m["id"] for m in res_db["memories"]]
    assert m1["id"] in ids
    assert m2["id"] not in ids

    # Search with keyword matching flexbox
    res_fe = memory.search_memory(workspace_dir=str(ws_dir), query="flexbox")
    assert res_fe["ok"] is True
    assert res_fe["count"] >= 1
    ids_fe = [m["id"] for m in res_fe["memories"]]
    assert m2["id"] in ids_fe
    assert m1["id"] not in ids_fe


def test_search_memory_match_centered_preview(memory_dirs):
    """Match-centered preview: keyword deep in body anchors the window."""
    ws_dir, _ = memory_dirs
    deep = "boilerplate template header block. " * 15
    body = deep + "PostgreSQL vacuum tuning notes here." + " trailing filler." * 10
    m = memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Vacuum Notes",
        content=body,
        kind="context",
        tags=["db"],
    )
    res = memory.search_memory(workspace_dir=str(ws_dir), query="vacuum")
    assert res["ok"] is True
    hit = next(x for x in res["memories"] if x["id"] == m["id"])
    assert "vacuum" in hit["preview"]
    assert hit["preview"].startswith("…")
    assert not hit["preview"].startswith("boilerplate template")


def test_search_memory_preview_fallback_no_body_match(memory_dirs):
    """No token match in body -> byte-identical legacy head window."""
    ws_dir, _ = memory_dirs
    body = "alpha body text without the title token. " * 12
    m = memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Unicornrunbook",
        content=body,
        kind="context",
        tags=[],
    )
    res = memory.search_memory(workspace_dir=str(ws_dir), query="Unicornrunbook")
    assert res["ok"] is True
    hit = next(x for x in res["memories"] if x["id"] == m["id"])
    assert hit["preview"] == body[:240] + ("…" if len(body) > 240 else "")

    res_empty = memory.search_memory(workspace_dir=str(ws_dir), query="")
    assert res_empty["ok"] is True
    hit_empty = next(x for x in res_empty["memories"] if x["id"] == m["id"])
    assert hit_empty["preview"] == body[:240] + ("…" if len(body) > 240 else "")


def test_match_centered_preview_word_boundary():
    """'rate' must not anchor inside 'generate' (council amendment 1)."""
    body = (
        "generate generals generation " * 5
        + "padding filler text " * 30
        + "the rate limit hit hard"
    )
    prev = memory._match_centered_preview(body, "rate")
    assert "rate limit" in prev
    assert "generate" not in prev
    assert prev.startswith("…")


def test_match_centered_preview_unicode_multitoken():
    """Unicode tokens match case-insensitively; earliest body position wins."""
    body = "nagłówek szablonu notatki " * 20 + "łączenie sieciowe działa poprawnie"
    prev = memory._match_centered_preview(body, "łączenie")
    assert "łączenie" in prev
    assert prev.startswith("…")

    body2 = "zebra start. " + "middle filler " * 30 + "alpha end."
    prev2 = memory._match_centered_preview(body2, "alpha zebra")
    assert "zebra" in prev2
    assert not prev2.startswith("…")


def test_match_centered_preview_fallbacks():
    body = "short body text"
    assert memory._match_centered_preview(body, "") == body
    assert memory._match_centered_preview(body, "the") == body  # stop-token only
    assert memory._match_centered_preview(body, "ab") == body  # too short
    assert memory._match_centered_preview(body, "missing") == body


def test_reciprocal_rank_fusion():
    """Verify RRF rank aggregation logic."""
    fts_ranks = {"docA": 0, "docB": 1, "docC": 2}
    vec_ranks = {"docB": 0, "docD": 1, "docA": 2}

    merged = memory.reciprocal_rank_fusion(fts_ranks, vec_ranks, k=60)
    # docB is rank 1 in FTS and rank 0 in Vec -> 1/61 + 1/60 = 0.01639 + 0.01667 = 0.03306 (highest)
    assert merged[0][0] == "docB"
    ids = [item[0] for item in merged]
    assert set(ids) == {"docA", "docB", "docC", "docD"}


def test_implicit_linker_and_multi_token_search(memory_dirs):
    """Verify bare/backticked IDs auto-link to existing notes and multi-token search works."""
    ws_dir, _ = memory_dirs

    target = memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_base_arch01",
        title="Base Architecture Spec",
        content="Core specification for token validation and retry backoff.",
        kind="decision",
    )
    assert target["ok"] is True

    # Save a second note mentioning `mem_base_arch01` in inline code without [[wikilinks]]
    child = memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Followup Implementation",
        content="Implemented changes according to `mem_base_arch01` specification.",
        kind="handoff",
    )
    assert child["ok"] is True
    assert "mem_base_arch01" in child["links"]

    # Backlinks should immediately report child -> mem_base_arch01
    bl = memory.get_backlinks(workspace_dir=str(ws_dir), memory_id="mem_base_arch01")
    assert bl["ok"] is True
    assert any(b["id"] == child["id"] for b in bl["backlinks"])

    # Multi-token out-of-order search fallback
    s_res = memory.search_memory(workspace_dir=str(ws_dir), query="backoff specification")
    assert s_res["ok"] is True
    assert s_res["count"] >= 1
    assert any(m["id"] == "mem_base_arch01" for m in s_res["memories"])


def test_spreading_activation_scopes_edges_in_sql(memory_dirs):
    """Activation queries carry a WHERE filter; edges disjoint from FTS hits
    never reach Python and their nodes are never activated."""
    ws_dir, _ = memory_dirs
    token = "zephyrtoken42"

    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_act_a",
        title="Alpha",
        content=f"{token} spec. See [[mem_act_b]] and [[mem_act_c]].",
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_act_b",
        title="Beta",
        content=f"{token} addendum.",
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_act_c",
        title="Gamma",
        content="Neutral body without the query token.",
    )
    # Disconnected component: its edges must not even be SELECTed.
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_iso_d",
        title="Delta",
        content="Noise note linking [[mem_iso_e]] only.",
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_iso_e",
        title="Epsilon",
        content="Noise note linking back to [[mem_iso_d]].",
    )

    edge_selects: list[str] = []
    real_execute = memory._PooledConnection.execute

    def _spy(self, sql, parameters=(), /):
        text = str(sql)
        if "FROM memories_edges" in text and text.lstrip().upper().startswith("SELECT"):
            edge_selects.append(text)
        return real_execute(self, sql, parameters)

    with patch.object(memory._PooledConnection, "execute", _spy):
        res = memory.search_memory(workspace_dir=str(ws_dir), query=token)

    assert res["ok"] is True
    by_id = {m["id"]: m for m in res["memories"]}
    assert edge_selects, "expected at least one edge lookup query"
    for sql in edge_selects:
        assert "FROM memories_edges;" not in sql
        assert "WHERE source_id IN" in sql

    assert by_id["mem_act_a"]["activated"] is True
    assert by_id["mem_act_b"]["activated"] is True
    # 1-hop neighbour of an FTS hit: activated despite no token match.
    assert by_id["mem_act_c"]["activated"] is True
    # Disjoint component nodes never activated nor returned.
    assert "mem_iso_d" not in by_id
    assert "mem_iso_e" not in by_id


def test_spreading_activation_dedupes_edges_across_chunks(memory_dirs, monkeypatch):
    """An edge between two FTS hits is returned once per endpoint chunk; the
    (source_id, target_id) dedup keeps activation counts exact."""
    ws_dir, _ = memory_dirs
    token = "zephyrtoken43"

    monkeypatch.setattr(memory, "_SPREAD_EDGE_CHUNK_SIZE", 1)
    monkeypatch.setattr(memory, "MAX_SPREAD_ACTIVATION", 2)

    neighbour_links = " ".join(f"[[mem_act_n{i}]]" for i in range(4))
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_act_a",
        title="Alpha",
        content=f"{token} spec. Links [[mem_act_b]] {neighbour_links}.",
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_act_b",
        title="Beta",
        content=f"{token} addendum. Links {neighbour_links}.",
    )
    for i in range(4):
        memory.save_memory(
            workspace_dir=str(ws_dir),
            memory_id=f"mem_act_n{i}",
            title=f"Neighbour {i}",
            content="Neutral neighbour body.",
        )

    res = memory.search_memory(workspace_dir=str(ws_dir), query=token)
    assert res["ok"] is True
    by_id = {m["id"]: m for m in res["memories"]}

    # Exact dedup accounting: every neighbour gains +2 strength (one edge per
    # hit), while a/b gain only +1 from their shared edge — with
    # MAX_SPREAD_ACTIVATION=2 the neighbours take both slots. Had the (a, b)
    # edge counted twice, a/b would tie at 2 and stay activated.
    assert "mem_act_a" in by_id
    assert "mem_act_b" in by_id
    assert by_id["mem_act_a"]["activated"] is False
    assert by_id["mem_act_b"]["activated"] is False
    assert by_id["mem_act_n0"]["activated"] is True
    assert by_id["mem_act_n1"]["activated"] is True
    # n2/n3 fall outside the activation cap and match no token -> excluded.
    assert "mem_act_n2" not in by_id
    assert "mem_act_n3" not in by_id


# ---------------------------------------------------------------------------
# Project Partitioning (Memory Vault v2)
# ---------------------------------------------------------------------------


def test_save_and_read_project_metadata(memory_dirs):
    """save_memory(project=...) normalizes to a slug and round-trips via read_memory."""
    ws_dir, _ = memory_dirs
    res = memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Recall Pipeline Decision",
        content="Tiered recall synthesis for the harness.",
        kind="decision",
        project="Botex Harness",
    )
    assert res["ok"] is True
    assert res["project"] == "botex-harness"

    read_res = memory.read_memory(workspace_dir=str(ws_dir), memory_id=res["id"])
    assert read_res["ok"] is True
    assert read_res["metadata"]["project"] == "botex-harness"


def test_resave_without_project_preserves_frontmatter(memory_dirs):
    """Resaving a note without project= must preserve the stored project slug."""
    ws_dir, _ = memory_dirs
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_proj_keep",
        title="Partitioned Note",
        content="Initial body.",
        project="Botex Harness",
    )

    res = memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_proj_keep",
        title="Partitioned Note v2",
        content="Updated body.",
    )
    assert res["ok"] is True
    assert res["project"] == "botex-harness"

    meta = memory.read_memory(workspace_dir=str(ws_dir), memory_id="mem_proj_keep")["metadata"]
    assert meta["project"] == "botex-harness"

    # An explicit project override still wins on resave.
    res2 = memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_proj_keep",
        title="Partitioned Note v3",
        content="Reassigned body.",
        project="media-gen",
    )
    assert res2["project"] == "media-gen"


def test_save_memory_expires_valid_and_invalid(memory_dirs):
    """save_memory validates first-class expires, preserves it on resave, and clears it explicitly."""
    ws_dir, _ = memory_dirs
    res = memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_expiry_date",
        title="Temporary handoff",
        content="Short-lived migration context.",
        expires="2099-01-15",
    )
    assert res["ok"] is True
    assert res["expires"] == "2099-01-15"
    meta = memory.read_memory(workspace_dir=str(ws_dir), memory_id="mem_expiry_date")["metadata"]
    assert meta["expires"] == "2099-01-15"
    assert _parse_expires_ts(meta["expires"]) is not None

    iso_res = memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_expiry_iso",
        title="Temporary timestamped handoff",
        content="Short-lived timestamped context.",
        expires="2099-01-15T12:30:00+02:00",
    )
    assert iso_res["ok"] is True
    assert iso_res["expires"] == "2099-01-15T10:30:00+00:00"
    iso_meta = memory.read_memory(workspace_dir=str(ws_dir), memory_id="mem_expiry_iso")["metadata"]
    assert iso_meta["expires"] == "2099-01-15T10:30:00+00:00"
    assert _parse_expires_ts(iso_meta["expires"]) is not None

    preserved = memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_expiry_date",
        title="Temporary handoff v2",
        content="Updated body.",
    )
    assert preserved["ok"] is True
    assert preserved["expires"] == "2099-01-15"
    preserved_meta = memory.read_memory(workspace_dir=str(ws_dir), memory_id="mem_expiry_date")[
        "metadata"
    ]
    assert preserved_meta["expires"] == "2099-01-15"

    cleared = memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_expiry_date",
        title="Temporary handoff v3",
        content="Cleared expiry body.",
        expires="",
    )
    assert cleared["ok"] is True
    assert "expires" not in cleared
    cleared_meta = memory.read_memory(workspace_dir=str(ws_dir), memory_id="mem_expiry_date")[
        "metadata"
    ]
    assert "expires" not in cleared_meta

    bad = memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_expiry_bad",
        title="Malformed expiry",
        content="Must not be written.",
        expires="2099/01/15",
    )
    assert bad["ok"] is False
    assert bad["error"] == "Invalid expires format; expected YYYY-MM-DD or ISO-8601 timestamp."
    assert "2099/01/15" not in bad["error"]
    assert not (ws_dir / ".botex" / "memory" / "mem_expiry_bad.md").exists()


def test_search_memory_project_filters(memory_dirs):
    """project= filters hits; project='_unassigned' selects notes with no project."""
    ws_dir, _ = memory_dirs
    m1 = memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Alpha Note",
        content="alpha body",
        project="botex-harness",
    )
    m2 = memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Beta Note",
        content="beta body",
        project="media-gen",
    )
    m3 = memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Gamma Note",
        content="gamma body",
    )

    res = memory.search_memory(workspace_dir=str(ws_dir), query="", project="botex-harness")
    assert res["ok"] is True
    ids = {m["id"] for m in res["memories"]}
    assert ids == {m1["id"]}
    assert res["memories"][0]["project"] == "botex-harness"

    res_un = memory.search_memory(workspace_dir=str(ws_dir), query="", project="_unassigned")
    assert res_un["ok"] is True
    ids_un = {m["id"] for m in res_un["memories"]}
    assert ids_un == {m3["id"]}
    assert res_un["memories"][0]["project"] == ""

    # Project filter normalization is case-insensitive slug matching.
    res_norm = memory.search_memory(workspace_dir=str(ws_dir), query="", project="Media-Gen")
    assert {m["id"] for m in res_norm["memories"]} == {m2["id"]}

    # Project filter composes with a keyword query.
    res_q = memory.search_memory(workspace_dir=str(ws_dir), query="alpha", project="botex-harness")
    assert {m["id"] for m in res_q["memories"]} == {m1["id"]}


def test_list_memory_projects_aggregation(memory_dirs):
    """Aggregates distinct projects with counts across local+global, deduplicating IDs."""
    ws_dir, _ = memory_dirs
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_a1",
        title="A1",
        content="x",
        project="botex-harness",
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_a2",
        title="A2",
        content="x",
        project="Botex Harness",
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_b1",
        title="B1",
        content="x",
        project="media-gen",
    )
    memory.save_memory(workspace_dir=str(ws_dir), memory_id="mem_u1", title="U1", content="x")
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_g1",
        title="G1",
        content="x",
        project="media-gen",
        scope="global",
    )
    # Same ID in both scopes is counted once (the local copy wins the shadow).
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_dup",
        title="DUP",
        content="x",
        project="botex-harness",
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_dup",
        title="DUP",
        content="x",
        project="swarm-skills",
        scope="global",
    )

    res = memory.list_memory_projects(workspace_dir=str(ws_dir), scope="all")
    assert res["ok"] is True
    counts = {p["project"]: p["count"] for p in res["projects"]}
    assert counts["botex-harness"] == 3
    assert counts["media-gen"] == 2
    assert counts[""] == 1
    assert "swarm-skills" not in counts
    assert res["total"] == 6
    # The unassigned bucket sorts last.
    assert res["projects"][-1]["project"] == ""

    res_local = memory.list_memory_projects(workspace_dir=str(ws_dir), scope="local")
    counts_local = {p["project"]: p["count"] for p in res_local["projects"]}
    assert counts_local == {"botex-harness": 3, "media-gen": 1, "": 1}


# ---------------------------------------------------------------------------
# ops/migrate_projects.py — vault backfill migration
# ---------------------------------------------------------------------------


def _write_legacy_note(
    mem_dir: Path, stem: str, frontmatter: str, body: str = "Body text."
) -> Path:
    note = mem_dir / f"{stem}.md"
    note.write_text(f"---\n{frontmatter}\n---\n\n{body}\n", encoding="utf-8")
    return note


def _note_project(note: Path) -> str:
    meta, _ = memory._parse_frontmatter(note.read_text(encoding="utf-8"))
    return str(meta.get("project") or "")


def test_migrate_memory_dir_backfill_and_sentinel(tmp_path):
    """Backfills project frontmatter, writes sentinel, and short-circuits on rerun."""
    mem_dir = tmp_path / "vault"
    mem_dir.mkdir()
    _write_legacy_note(
        mem_dir,
        "mem_legacy",
        "id: mem_legacy\ntitle: BoteX Curator Status\nkind: context\ntags:\n  - botex\n  - curator",
        "Curator health telemetry for the harness.",
    )
    _write_legacy_note(
        mem_dir,
        "mem_tagged",
        "id: mem_tagged\ntitle: Custom App Note\ntags: [project:custom-app]",
    )
    _write_legacy_note(
        mem_dir,
        "mem_set",
        "id: mem_set\ntitle: Media Note\nproject: media-gen",
    )
    plain = mem_dir / "mem_plain.md"
    plain.write_text("No frontmatter at all.\n", encoding="utf-8")

    res = migrate_memory_dir(mem_dir)
    assert res["ok"] is True
    assert res["skipped"] is False
    assert res["updated"] == 2
    assert (mem_dir / SENTINEL_FILENAME).exists()

    assert _note_project(mem_dir / "mem_legacy.md") == "botex"
    assert _note_project(mem_dir / "mem_tagged.md") == "custom-app"
    assert _note_project(mem_dir / "mem_set.md") == "media-gen"
    assert "project:" not in plain.read_text(encoding="utf-8")

    res2 = migrate_memory_dir(mem_dir)
    assert res2["ok"] is True
    assert res2["skipped"] is True
    assert res2["updated"] == 0


def test_migrate_memory_dir_dry_run(tmp_path, monkeypatch):
    """dry_run classifies notes using config-driven inference rules without writing files."""
    monkeypatch.setattr(
        "botex.config.load_config",
        lambda: {"memory": {"project_inference_rules": {"acme-app": ["acme-sdk"]}}},
    )
    mem_dir = tmp_path / "vault"
    mem_dir.mkdir()
    note = _write_legacy_note(
        mem_dir,
        "mem_dry",
        "id: mem_dry\ntitle: Acme Scene\ntags: [acme-sdk]",
        "acme-sdk composition notes.",
    )
    before = note.read_text(encoding="utf-8")

    res = migrate_memory_dir(mem_dir, dry_run=True)
    assert res["ok"] is True
    assert res["skipped"] is False
    assert res["updated"] == 1
    assert res["projects"].get("acme-app") == 1
    assert note.read_text(encoding="utf-8") == before
    assert not (mem_dir / SENTINEL_FILENAME).exists()


def test_restricted_project_acl_blocks_cross_workspace_reads(memory_dirs, monkeypatch):
    """Notes in memory.restricted_projects stay invisible outside allowed workspaces."""
    ws_dir, _global_dir = memory_dirs
    monkeypatch.setattr(
        "botex.config.load_config",
        lambda: {
            "memory": {
                "restricted_projects": {
                    "private-panel": {
                        "allowed_workspaces": ["private-panel"],
                        "allow_global_recall": False,
                    }
                }
            }
        },
    )

    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_priv_secret",
        title="Private Architecture",
        content="Confidential roadmap linking [[mem_pub_anchor]].",
        kind="context",
        tags=["arch"],
        scope="global",
        project="private-panel",
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_pub_anchor",
        title="Public Anchor",
        content="Public note referencing [[mem_priv_secret]].",
        kind="context",
        tags=["arch"],
        scope="global",
        project="swarm",
    )

    # Unauthorized workspaces (empty, /opt/botex, or another project) are denied fail-closed.
    for bad_ws in ("", "/opt/botex", "C:/Projects/other-repo"):
        s_res = memory.search_memory(
            workspace_dir=str(ws_dir),
            query="Private Architecture",
            scope="global",
            caller_workspace=bad_ws,
        )
        assert s_res["ok"] is True
        assert all(m["id"] != "mem_priv_secret" for m in s_res["memories"])

        r_res = memory.read_memory(
            workspace_dir=str(ws_dir),
            memory_id="mem_priv_secret",
            scope="global",
            caller_workspace=bad_ws,
        )
        assert r_res["ok"] is False

        bl_res = memory.get_backlinks(
            workspace_dir=str(ws_dir),
            memory_id="mem_pub_anchor",
            scope="global",
            caller_workspace=bad_ws,
        )
        assert bl_res["ok"] is True
        assert all(b["id"] != "mem_priv_secret" for b in bl_res["backlinks"])

        rc_res = memory.gather_recall_context(
            workspace_dir=str(ws_dir),
            query="Public Anchor",
            scope="global",
            caller_workspace=bad_ws,
        )
        assert rc_res["ok"] is True
        assert all(n["id"] != "mem_priv_secret" for n in rc_res["nodes"])

    # Authorized workspace (path basename or edge:// suffix) and operator override succeed.
    for good_ws in ("C:/Projects/private-panel", "edge://dev1/private-panel", "private-panel"):
        s_ok = memory.search_memory(
            workspace_dir=str(ws_dir),
            query="Private Architecture",
            scope="global",
            caller_workspace=good_ws,
        )
        assert any(m["id"] == "mem_priv_secret" for m in s_ok["memories"])

        r_ok = memory.read_memory(
            workspace_dir=str(ws_dir),
            memory_id="mem_priv_secret",
            scope="global",
            caller_workspace=good_ws,
        )
        assert r_ok["ok"] is True

        bl_ok = memory.get_backlinks(
            workspace_dir=str(ws_dir),
            memory_id="mem_pub_anchor",
            scope="global",
            caller_workspace=good_ws,
        )
        assert any(b["id"] == "mem_priv_secret" for b in bl_ok["backlinks"])

    r_op = memory.read_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_priv_secret",
        scope="global",
        caller_workspace="/opt/botex",
        allow_restricted=True,
    )
    assert r_op["ok"] is True


def test_migrate_projects_cli_dry_run(tmp_path, capsys):
    """CLI entry point resolves workspace scope dirs and honours --dry-run."""
    ws = tmp_path / "ws"
    mem_dir = ws / ".botex" / "memory"
    mem_dir.mkdir(parents=True)
    _write_legacy_note(
        mem_dir,
        "mem_cli",
        "id: mem_cli\ntitle: Prompt Improver Pipeline",
        "prompt-improver rollout.",
    )

    rc = main(["--workspace", str(ws), "--dry-run"])
    assert rc == 0
    assert not (mem_dir / SENTINEL_FILENAME).exists()
    assert _note_project(mem_dir / "mem_cli.md") == ""
    out = capsys.readouterr().out
    assert "[local]" in out
    assert "updated=1" in out


def test_search_memory_status_quarantine_and_opt_out(memory_dirs):
    """search_memory defaults to status='active', blocking candidate/deprecated/superseded."""
    ws_dir, _ = memory_dirs
    assert "candidate" in memory.VALID_STATUSES
    assert memory._VALID_STATUSES_MAP["candidate"] == "candidate"

    memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Active Anchor",
        content="Routing bugfix guide linking [[mem_cand]] and [[mem_dep]].",
        kind="context",
        memory_id="mem_anchor",
        status="active",
        links=["mem_cand", "mem_dep"],
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Candidate Note",
        content="Unvetted candidate lesson about routing bugfix.",
        kind="lesson",
        memory_id="mem_cand",
        status="candidate",
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Deprecated Note",
        content="Old deprecated routing bugfix note.",
        kind="lesson",
        memory_id="mem_dep",
        status="deprecated",
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Superseded Note",
        content="Superseded routing bugfix note.",
        kind="lesson",
        memory_id="mem_sup",
        status="superseded",
    )

    # Default search hides candidate, deprecated, and superseded — even across RRF neighbors.
    res_active = memory.search_memory(workspace_dir=str(ws_dir), query="routing bugfix")
    assert res_active["ok"] is True
    active_ids = {m["id"] for m in res_active["memories"]}
    assert active_ids == {"mem_anchor"}

    # Explicit candidate filter and list_memories forwarding work.
    res_cand = memory.search_memory(workspace_dir=str(ws_dir), query="", status="candidate")
    assert {m["id"] for m in res_cand["memories"]} == {"mem_cand"}
    listed_cand = memory.list_memories(workspace_dir=str(ws_dir), status="candidate")
    assert {m["id"] for m in listed_cand["memories"]} == {"mem_cand"}

    # Opt-outs ('all', '', None) return every lifecycle state.
    for opt_out in ("all", "", None):
        res_all = memory.search_memory(workspace_dir=str(ws_dir), query="", status=opt_out)
        assert res_all["ok"] is True
        assert {m["id"] for m in res_all["memories"]} == {
            "mem_anchor",
            "mem_cand",
            "mem_dep",
            "mem_sup",
        }


def test_search_memory_rejects_invalid_and_bool_status(memory_dirs):
    """Invalid status strings and bool status values must fail cleanly rather than disabling filter."""
    ws_dir, _ = memory_dirs
    for bad in ("bogus", False, True):
        res = memory.search_memory(workspace_dir=str(ws_dir), query="", status=bad)
        assert res["ok"] is False
        assert "status" in res["error"].lower()


def test_update_lesson_confidence_rewards_and_deprecates(memory_dirs):
    """Confidence nudges update candidate confidence without promoting, and auto-deprecate < 0.2."""
    ws_dir, _ = memory_dirs

    memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Candidate Lesson",
        content="Avoid unclosed brackets in foo.py.",
        kind="lesson",
        memory_id="mem_cand_conf",
        scope="local",
        status="candidate",
        confidence=0.4,
    )
    up = memory.update_lesson_confidence(str(ws_dir), "mem_cand_conf", 0.1)
    assert up == {
        "ok": True,
        "id": "mem_cand_conf",
        "old_confidence": 0.4,
        "new_confidence": 0.5,
        "status": "candidate",
    }
    # Clamp at 1.0 cleanly and never promote candidate -> active.
    clamped = memory.update_lesson_confidence(str(ws_dir), "mem_cand_conf", 0.9)
    assert clamped["ok"] is True
    assert clamped["new_confidence"] == 1.0
    assert clamped["status"] == "candidate"

    # Active lesson crossing below 0.2 transitions to deprecated + writes Timeline audit + re-indexes.
    memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Active Lesson To Deprecate",
        content="Legacy workaround for retry timeouts.",
        kind="lesson",
        memory_id="mem_dep_conf",
        scope="local",
        status="active",
        confidence=0.3,
    )
    down = memory.update_lesson_confidence(str(ws_dir), "mem_dep_conf", -0.15)
    assert down["ok"] is True
    assert down["old_confidence"] == 0.3
    assert down["new_confidence"] == 0.15
    assert down["status"] == "deprecated"

    read_back = memory.read_memory(
        workspace_dir=str(ws_dir), memory_id="mem_dep_conf", scope="local"
    )
    assert read_back["ok"] is True
    assert "fell below 0.2000; status updated to 'deprecated'" in read_back["content"]

    active_hits = memory.search_memory(
        workspace_dir=str(ws_dir), query="retry timeouts", status="active"
    )
    assert "mem_dep_conf" not in {m["id"] for m in active_hits["memories"]}
    dep_hits = memory.search_memory(
        workspace_dir=str(ws_dir), query="retry timeouts", status="deprecated"
    )
    assert "mem_dep_conf" in {m["id"] for m in dep_hits["memories"]}


def test_update_lesson_confidence_validates_inputs_and_masks_errors(memory_dirs, monkeypatch):
    """Boolean/non-finite floats, invalid IDs, and runtime write errors are rejected/masked safely."""
    ws_dir, _ = memory_dirs

    for bad_delta in (True, False, float("nan"), float("inf"), "not-a-float"):
        res = memory.update_lesson_confidence(str(ws_dir), "mem_any", bad_delta)
        assert res["ok"] is False

    for bad_thresh in (True, -0.1, 1.5, float("nan")):
        res = memory.update_lesson_confidence(
            str(ws_dir), "mem_any", 0.1, deprecate_below=bad_thresh
        )
        assert res["ok"] is False

    bad_id = memory.update_lesson_confidence(str(ws_dir), "../escape", 0.1)
    assert bad_id["ok"] is False

    missing = memory.update_lesson_confidence(str(ws_dir), "mem_does_not_exist", 0.1)
    assert missing["ok"] is False

    memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Mask Err Test",
        content="Some note.",
        kind="lesson",
        memory_id="mem_err_mask",
        scope="local",
        status="candidate",
        confidence=0.4,
    )
    monkeypatch.setattr(
        memory,
        "_serialize_frontmatter",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            RuntimeError("boom sk-1234567890abcdef1234567890")
        ),
    )
    err_res = memory.update_lesson_confidence(str(ws_dir), "mem_err_mask", 0.1)
    assert err_res["ok"] is False
    assert "sk-1234567890" not in err_res["error"]


def test_status_and_confidence_single_pass_write_and_index(memory_dirs, monkeypatch):
    """Plan 021: set_memory_status and update_lesson_confidence each perform one
    atomic write and one _index_memory_file call (with preloaded_text), while
    preserving existing Timeline entries."""
    ws_dir, _ = memory_dirs
    for mid, status, conf in (
        ("mem_sp_status", "active", 0.9),
        ("mem_sp_conf", "active", 0.3),
    ):
        memory.save_memory(
            workspace_dir=str(ws_dir),
            title=mid,
            content="Body line.\n\n## Timeline\n\n- 2026-01-01: Created.",
            kind="lesson",
            memory_id=mid,
            scope="local",
            status=status,
            confidence=conf,
        )

    index_calls: list[tuple[str, bool]] = []
    real_index = memory._index_memory_file

    def _index_spy(mem_dir, conn, file_p, known_ids=None, preloaded_text=None):
        index_calls.append((file_p.stem, preloaded_text is not None))
        return real_index(mem_dir, conn, file_p, known_ids, preloaded_text)

    write_calls: list[str] = []
    real_write = memory._atomic_write_text

    def _write_spy(path, text):
        write_calls.append(Path(path).name)
        return real_write(path, text)

    monkeypatch.setattr(memory, "_index_memory_file", _index_spy)
    monkeypatch.setattr(memory, "_atomic_write_text", _write_spy)

    assert memory.set_memory_status(str(ws_dir), "mem_sp_status", "superseded") is True
    assert index_calls == [("mem_sp_status", True)]
    assert write_calls == ["mem_sp_status.md"]

    status_raw = (ws_dir / ".botex" / "memory" / "mem_sp_status.md").read_text(encoding="utf-8")
    assert "- 2026-01-01: Created." in status_raw
    assert "Status updated to 'superseded'" in status_raw
    assert "status: superseded" in status_raw

    index_calls.clear()
    write_calls.clear()
    down = memory.update_lesson_confidence(str(ws_dir), "mem_sp_conf", -0.15)
    assert down["ok"] is True and down["status"] == "deprecated"
    assert index_calls == [("mem_sp_conf", True)]
    assert write_calls == ["mem_sp_conf.md"]

    conf_raw = (ws_dir / ".botex" / "memory" / "mem_sp_conf.md").read_text(encoding="utf-8")
    assert "- 2026-01-01: Created." in conf_raw
    assert "fell below 0.2000; status updated to 'deprecated'" in conf_raw
    assert "confidence: 0.15" in conf_raw


def test_search_memory_syncs_each_dir_once(memory_dirs, monkeypatch):
    """sync_memory_index runs at most once per scope dir per search call —
    the filter pre-pass, FTS pass, and result scan share one sync."""
    ws_dir, _ = memory_dirs
    m = memory.save_memory(
        workspace_dir=str(ws_dir),
        title="Sync Count Note",
        content="synccounttoken payload for the sync counter.",
        kind="context",
    )
    assert m["ok"] is True

    sync_calls: list[str] = []
    real_sync = memory.sync_memory_index

    def _spy(mem_dir):
        sync_calls.append(str(mem_dir))
        return real_sync(mem_dir)

    monkeypatch.setattr(memory, "sync_memory_index", _spy)

    # status='active' default activates the filter pre-pass; the query adds
    # the FTS pass — both must reuse the single per-dir sync.
    res = memory.search_memory(workspace_dir=str(ws_dir), query="synccounttoken", scope="all")
    assert res["ok"] is True
    assert m["id"] in {x["id"] for x in res["memories"]}
    assert sync_calls, "expected the index sync to run at all"
    assert len(sync_calls) == len(set(sync_calls)), sync_calls


def test_gather_recall_context_batches_backlinks_without_resync_loop(memory_dirs, monkeypatch):
    """gather_recall_context batches all candidate backlinks into one edge
    query per dir and never resyncs scope dirs per match."""
    ws_dir, _ = memory_dirs
    token = "batchrecalltok"
    # Only mem_rc_a carries the query token, so with top_k=1 it is the sole
    # match candidate; b/c must surface via the link/backlink expansion.
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_rc_a",
        title="Anchor",
        content=f"{token} anchor body linking [[mem_rc_b]].",
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_rc_b",
        title="Linked",
        content="Plain linked addendum.",
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_rc_c",
        title="Referrer",
        content="Refers to [[mem_rc_a]] and [[mem_rc_b]].",
    )
    memory.save_memory(
        workspace_dir=str(ws_dir),
        memory_id="mem_rc_d",
        title="Isolated",
        content="Unrelated filler note.",
    )

    sync_calls: list[str] = []
    bl_calls: list[str] = []
    real_sync = memory.sync_memory_index

    def _sync_spy(mem_dir):
        sync_calls.append(str(mem_dir))
        return real_sync(mem_dir)

    def _bl_spy(**kwargs):
        bl_calls.append(str(kwargs.get("memory_id") or ""))
        return {"ok": True, "backlinks": []}

    monkeypatch.setattr(memory, "sync_memory_index", _sync_spy)
    monkeypatch.setattr(memory, "get_backlinks", _bl_spy)

    res = memory.gather_recall_context(workspace_dir=str(ws_dir), query=token, scope="all", top_k=1)
    assert res["ok"] is True
    by_id = {n["id"]: n for n in res["nodes"]}
    # top_k=1 keeps a single match; the rest of the component arrives via
    # link/backlink expansion (mem_rc_c is a pure backlink: no query token).
    assert set(by_id) == {"mem_rc_a", "mem_rc_b", "mem_rc_c"}
    assert "mem_rc_d" not in by_id
    assert sum(1 for n in res["nodes"] if n["relation"] == "match") == 1
    assert "backlink" in {n["relation"] for n in res["nodes"]}

    # Backlinks came from the batched edge query, not per-match get_backlinks.
    assert not bl_calls
    # Each scope dir was synced exactly once (search_memory's shared sync).
    assert sync_calls, "expected the index sync to run at all"
    assert len(sync_calls) == len(set(sync_calls)), sync_calls


def test_unified_code_fence_helpers_and_call_sites():
    """Shared fence parser handles ~~~, 4-backtick outer fences, and unclosed fences."""
    from botex.memory import truth_proposals
    from botex.ops import maintenance

    corpus = (
        "before [[live_a]]\n"
        "````markdown\n"
        "## inner heading inside 4-backtick\n"
        "```\n"
        "[[nested_dead]]\n"
        "```\n"
        "````\n"
        "middle [[live_b]]\n"
        "~~~\n"
        "## inner heading inside tilde\n"
        "[[tilde_dead]]\n"
        "~~~\n"
        "after\n"
    )
    regions = memory.iter_fenced_regions(corpus)
    assert "".join(corpus[s:e] for s, e, _ in regions) == corpus

    # _strip_code_spans drops both 4-backtick nested block and tilde block.
    stripped = memory._strip_code_spans(corpus)
    assert "[[live_a]]" in stripped and "[[live_b]]" in stripped
    assert "[[nested_dead]]" not in stripped and "[[tilde_dead]]" not in stripped

    # _demote_compiled_truth_headings keeps fenced headings untouched, demotes real ones.
    ct_body = "## Real Heading\n" + corpus
    demoted = memory._demote_compiled_truth_headings(ct_body)
    assert demoted.startswith("### Real Heading\n")
    assert "## inner heading inside 4-backtick" in demoted
    assert "## inner heading inside tilde" in demoted

    # _next_section_boundary and _extract_ct_section ignore inner fenced headings.
    note = "## Compiled Truth\n" + corpus + "## Next Section\ntail\n"
    rel_end = memory._next_section_boundary(note, note.index("\n") + 1, 2)
    assert note[note.index("\n") + 1 + rel_end :].startswith("## Next Section")
    ct_text, _ = truth_proposals._extract_ct_section(note)
    assert ct_text is not None and "middle [[live_b]]" in ct_text
    assert "## Next Section" not in ct_text

    # maintenance helpers respect 4-backtick, ~~~, and unclosed fences.
    assert maintenance._contains_outside_fences(corpus, "[[live_a]]") is True
    assert maintenance._contains_outside_fences(corpus, "[[nested_dead]]") is False
    assert maintenance._contains_outside_fences(corpus, "[[tilde_dead]]") is False
    replaced = maintenance._replace_outside_fences(corpus, "[[tilde_dead]]", "[[fixed]]")
    assert replaced == corpus
    replaced_live = maintenance._replace_outside_fences(corpus, "[[live_b]]", "[[live_c]]")
    assert "[[live_c]]" in replaced_live and "[[nested_dead]]" in replaced_live

    unclosed = "ok [[a]]\n```\n[[unclosed_inside]]\n## still fenced\n"
    assert maintenance._contains_outside_fences(unclosed, "[[unclosed_inside]]") is False
    assert memory._next_section_boundary(unclosed, 0, 2) == len(unclosed)
    assert "[[unclosed_inside]]" not in memory._strip_code_spans(unclosed)
