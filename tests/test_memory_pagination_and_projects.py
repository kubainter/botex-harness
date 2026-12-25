import pytest
from fastapi.testclient import TestClient

from botex.memory.memory import (
    search_memory,
    save_memory,
    list_memory_projects,
    merge_memory_project,
)
from botex.ops.curator.tag_taxonomy import canonicalize_tags
from botex.server.server_cloud import app


def test_search_memory_pagination_and_include_content(tmp_path):
    # Save 5 active notes in tmp_path (scope="local")
    for i in range(5):
        save_memory(
            content=f"Content for note {i}",
            title=f"Note {i}",
            scope="local",
            workspace_dir=str(tmp_path),
            project="default",
        )

    # Call search_memory with limit=2, offset=0, include_content=False
    res_page1 = search_memory(
        workspace_dir=str(tmp_path),
        scope="local",
        limit=2,
        offset=0,
        include_content=False,
    )
    assert res_page1.get("ok") is True
    assert res_page1.get("count") == 2
    assert res_page1.get("total") == 5
    assert res_page1.get("has_more") is True
    assert res_page1.get("offset") == 0
    assert res_page1.get("limit") == 2

    for item in res_page1.get("memories", []):
        assert "content" not in item
        assert "preview" in item

    # Call with limit=2, offset=4, include_content=True
    res_page3 = search_memory(
        workspace_dir=str(tmp_path),
        scope="local",
        limit=2,
        offset=4,
        include_content=True,
    )
    assert res_page3.get("ok") is True
    assert res_page3.get("count") == 1
    assert res_page3.get("total") == 5
    assert res_page3.get("has_more") is False

    for item in res_page3.get("memories", []):
        assert "content" in item


def test_search_memory_exclude_receipts(tmp_path):
    # Save 2 normal notes + 1 note tagged ["task-receipt"]
    save_memory(
        content="Normal note 1",
        title="Normal 1",
        scope="local",
        workspace_dir=str(tmp_path),
    )
    save_memory(
        content="Normal note 2",
        title="Normal 2",
        scope="local",
        workspace_dir=str(tmp_path),
    )
    save_memory(
        content="Task receipt note",
        title="Receipt",
        tags=["task-receipt"],
        scope="local",
        workspace_dir=str(tmp_path),
    )

    # exclude_receipts=True excludes receipt before pagination (total=2)
    res_excluded = search_memory(
        workspace_dir=str(tmp_path),
        scope="local",
        exclude_receipts=True,
    )
    assert res_excluded.get("total") == 2

    # exclude_receipts=False includes it (total=3)
    res_included = search_memory(
        workspace_dir=str(tmp_path),
        scope="local",
        exclude_receipts=False,
    )
    assert res_included.get("total") == 3


def test_list_memory_projects_status_parity(tmp_path):
    # Save 2 active notes in project "alpha"
    save_memory(
        content="Alpha note 1",
        title="Alpha 1",
        project="alpha",
        scope="local",
        workspace_dir=str(tmp_path),
    )
    save_memory(
        content="Alpha note 2",
        title="Alpha 2",
        project="alpha",
        scope="local",
        workspace_dir=str(tmp_path),
    )

    # Save 2 candidate notes in project "beta"
    beta_id1 = save_memory(
        content="Beta note 1",
        title="Beta 1",
        project="beta",
        scope="local",
        workspace_dir=str(tmp_path),
    )
    beta_id2 = save_memory(
        content="Beta note 2",
        title="Beta 2",
        project="beta",
        scope="local",
        workspace_dir=str(tmp_path),
    )

    # Update beta notes status to candidate in memory file or db if needed
    # Let's check how status is updated or saved. We can use set_memory_status or save_memory/edit.
    from botex.memory.memory import set_memory_status

    set_memory_status(
        memory_id=beta_id1.get("id"), status="candidate", scope="local", workspace_dir=str(tmp_path)
    )
    set_memory_status(
        memory_id=beta_id2.get("id"), status="candidate", scope="local", workspace_dir=str(tmp_path)
    )

    # Default status="active" returns ONLY "alpha" (count=2), not "beta"
    projects_active = list_memory_projects(
        workspace_dir=str(tmp_path), scope="local", status="active"
    )
    proj_names = [p.get("project") for p in projects_active.get("projects", [])]
    assert "alpha" in proj_names
    assert "beta" not in proj_names

    # Matching search_memory(..., project="beta", status="active") returning 0 count
    search_beta = search_memory(
        workspace_dir=str(tmp_path), scope="local", project="beta", status="active"
    )
    assert search_beta.get("total") == 0

    # status="all" returns both "alpha" and "beta"
    projects_all = list_memory_projects(workspace_dir=str(tmp_path), scope="local", status="all")
    all_names = [p.get("project") for p in projects_all.get("projects", [])]
    assert "alpha" in all_names
    assert "beta" in all_names


def test_search_memory_project_alias_sql_parity(tmp_path, monkeypatch):
    # Save a note with raw project: legacy-slug
    save_memory(
        content="Legacy project note",
        title="Legacy Note",
        project="legacy-slug",
        scope="local",
        workspace_dir=str(tmp_path),
    )

    # Monkeypatch _get_project_aliases on the module owning search_memory
    import sys

    mem_mod = sys.modules[search_memory.__module__]
    monkeypatch.setattr(
        mem_mod,
        "_get_project_aliases",
        lambda *args, **kwargs: {"legacy-slug": "canonical-slug"},
    )

    res = search_memory(
        workspace_dir=str(tmp_path),
        scope="local",
        project="canonical-slug",
    )
    assert res.get("total") == 1


def test_merge_memory_project_and_endpoint(tmp_path):
    # Save 2 notes in "old-proj" (one active, one candidate) and 1 in "keep-proj"
    n1 = save_memory(
        content="Old active",
        title="Old 1",
        project="old-proj",
        scope="local",
        workspace_dir=str(tmp_path),
    )
    n2 = save_memory(
        content="Old candidate",
        title="Old 2",
        project="old-proj",
        scope="local",
        workspace_dir=str(tmp_path),
    )
    from botex.memory.memory import set_memory_status

    set_memory_status(
        memory_id=n2.get("id"), status="candidate", scope="local", workspace_dir=str(tmp_path)
    )

    save_memory(
        content="Keep note",
        title="Keep 1",
        project="keep-proj",
        scope="local",
        workspace_dir=str(tmp_path),
    )

    # Call merge_memory_project
    merge_res = merge_memory_project(
        workspace_dir=str(tmp_path),
        source_project="old-proj",
        target_project="keep-proj",
        scope="local",
    )
    assert merge_res.get("ok") is True
    assert merge_res.get("updated_count") == 2

    # Verify notes now have project: keep-proj
    search_keep = search_memory(
        workspace_dir=str(tmp_path), scope="local", project="keep-proj", status="all"
    )
    assert search_keep.get("total") == 3

    # Test merging to target_project="" moves notes to unassigned ("")
    n3 = save_memory(
        content="Another old",
        title="Another",
        project="another-proj",
        scope="local",
        workspace_dir=str(tmp_path),
    )
    merge_empty = merge_memory_project(
        workspace_dir=str(tmp_path),
        source_project="another-proj",
        target_project="",
        scope="local",
    )
    assert merge_empty.get("ok") is True
    assert merge_empty.get("updated_count") == 1

    # Test POST /api/memory/projects/merge via FastAPI TestClient
    client = TestClient(app)

    # When _require_operator_browser_session raises 403 (non-operator)
    import botex.server.server_cloud as srv_cloud

    original_require_op = srv_cloud._require_operator_browser_session

    def mock_require_op_403(*args, **kwargs):
        from fastapi import HTTPException

        raise HTTPException(status_code=403, detail="Operator access required")

    srv_cloud._require_operator_browser_session = mock_require_op_403

    try:
        response = client.post(
            "/api/memory/projects/merge",
            json={"source_project": "keep-proj", "target_project": "merged-proj", "scope": "local"},
        )
        assert response.status_code == 403

        # When operator
        srv_cloud._require_operator_browser_session = lambda *args, **kwargs: True
        # Also monkeypatch workspace resolution or pass tmp_path if supported
        response_ok = client.post(
            "/api/memory/projects/merge",
            json={
                "source_project": "keep-proj",
                "target_project": "merged-proj",
                "scope": "local",
                "workspace_dir": str(tmp_path),
            },
        )
        assert response_ok.status_code == 200
        data = response_ok.json()
        assert data.get("ok") is True
    finally:
        srv_cloud._require_operator_browser_session = original_require_op


def test_canonicalize_tags_ignores_edge_ws_hash():
    _, inferred1 = canonicalize_tags(["ws:ws_0ed3aef2fe7a", "security"])
    assert inferred1 == ""

    _, inferred2 = canonicalize_tags(["project:my-app", "security"])
    assert inferred2 == "my-app"
