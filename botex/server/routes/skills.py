# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Skill, plugin, and vision routes."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel

from botex.plugins import PluginVaultManager
from botex.security import coerce_text, mask_secrets, sanitize_identifier
from botex.server import server_cloud as sc
from botex.server._scrub import mask_secrets_recursive
from botex.skills import delete_skill, get_skill, install_skill_async, list_skills

router = APIRouter()


class SkillInstallRequest(BaseModel):
    name: str = ""
    content: str = ""
    source_url: str = ""
    origin_repo: str = ""
    version: str = ""
    commit_sha: str = ""
    description: str = ""
    taxonomy: Optional[List[str]] = None


class PluginResolveRequest(BaseModel):
    name: str
    action: str
    workspace_dir: str = "."


class VisionInspectRequest(BaseModel):
    image_base64: str
    prompt_hint: str = ""
    reference_hash: Optional[int] = None
    task_id: Optional[str] = None
    workspace_dir: str = "."


# ---------------------------------------------------------------------------
# REST Endpoints: Server-Side Skills Catalog (Skill Vault)
# ---------------------------------------------------------------------------


@router.get("/api/skills")
async def get_skills_catalog() -> Dict[str, Any]:
    """List all installed server-side skills in the BoteX Skill Vault."""
    res = await asyncio.to_thread(list_skills)
    return mask_secrets_recursive(res)


@router.get("/api/skills/{skill_name}")
async def get_skill_detail(skill_name: str) -> Dict[str, Any]:
    """Retrieve full metadata and SKILL.md content for an installed skill."""
    clean_name = sanitize_identifier(skill_name)
    if not clean_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid skill name format.",
        )
    res = await asyncio.to_thread(get_skill, clean_name)
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Skill '{clean_name}' not found.",
        )
    return mask_secrets_recursive(res)


@router.post("/api/skills")
async def post_install_skill(body: SkillInstallRequest) -> Dict[str, Any]:
    """Install or update a server-side skill from raw Markdown or a public URL/repo."""
    res = await install_skill_async(
        name=body.name,
        content=body.content,
        source_url=body.source_url,
        origin_repo=body.origin_repo,
        version=body.version,
        commit_sha=body.commit_sha,
        description=body.description,
        taxonomy=body.taxonomy,
    )
    if not res.get("ok"):
        audit_status = res.get("audit_status")
        if audit_status == "REJECT":
            masked_detail = mask_secrets_recursive(
                {"error": res.get("error"), "audit": res.get("audit")}
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=masked_detail,
            )
        if audit_status == "SCANNER_ERROR":
            masked_detail = mask_secrets_recursive(
                {
                    "error": res.get("error")
                    or "Skill security scanner failed or timed out. Installation aborted."
                }
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=masked_detail,
            )
        err_msg = coerce_text(mask_secrets(str(res.get("error") or "Failed to install skill.")))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=err_msg,
        )
    return mask_secrets_recursive(res)


@router.delete("/api/skills/{skill_name}")
async def delete_skill_endpoint(skill_name: str) -> Dict[str, Any]:
    """Delete an installed skill from the server-side Skill Vault."""
    clean_name = sanitize_identifier(skill_name)
    if not clean_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid skill name format.",
        )
    res = await asyncio.to_thread(delete_skill, clean_name)
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Skill '{clean_name}' not found.",
        )
    return mask_secrets_recursive(res)


# ---------------------------------------------------------------------------
# REST Endpoints: Creator Mode Plugin Vault & Vision Inspection
# ---------------------------------------------------------------------------


@router.get("/api/plugins")
async def list_plugins_endpoint(
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """List Creator Mode plugins across local/global vaults and the staging area."""
    ws = sc.resolve_workspace(workspace_dir)
    vault = PluginVaultManager(Path(ws))
    local_plugins = [p.to_dict() for p in vault.load_vault_plugins(scope="local")]
    global_plugins = [p.to_dict() for p in vault.load_vault_plugins(scope="global")]
    staged_plugins = [p.to_dict() for p in vault.list_staged_plugins()]
    return mask_secrets_recursive(
        {
            "ok": True,
            "plugins": {
                "local": local_plugins,
                "global": global_plugins,
                "staging": staged_plugins,
            },
            "index_markdown": {
                "local": vault.get_index_markdown("local"),
                "global": vault.get_index_markdown("global"),
            },
        }
    )


@router.post("/api/plugins/resolve")
async def resolve_plugin_endpoint(body: PluginResolveRequest) -> Dict[str, Any]:
    """Promote a staged plugin to the local/global vault or discard it."""
    clean_name = sanitize_identifier(body.name)
    if not clean_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid plugin name format.",
        )
    action = (body.action or "").strip().lower()
    if action not in ("local", "global", "discard"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid action — expected 'local', 'global' or 'discard'.",
        )
    ws = sc.resolve_workspace(body.workspace_dir)
    res = PluginVaultManager(Path(ws)).resolve_staged_plugin(clean_name, action)
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=coerce_text(mask_secrets(str(res.get("error") or "Resolve failed."))),
        )
    return mask_secrets_recursive(res)


@router.post("/api/vision/inspect")
async def vision_inspect_endpoint(body: VisionInspectRequest) -> Dict[str, Any]:
    """Triage a visual defect screenshot through the vision pipeline."""
    try:
        from botex.vision import triage_visual_defect
    except ImportError as exc:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="Vision pipeline is not available in this build.",
        ) from exc
    import base64
    import binascii
    import inspect as _inspect

    try:
        image_bytes = base64.b64decode(body.image_base64 or "", validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="image_base64 is not valid base64 data.",
        ) from exc
    if not image_bytes or len(image_bytes) > 20 * 1024 * 1024:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Decoded image payload must be 1 byte to 20 MiB.",
        )
    ws = sc.resolve_workspace(body.workspace_dir)
    res = triage_visual_defect(
        image_bytes=image_bytes,
        prompt_hint=body.prompt_hint,
        reference_hash=body.reference_hash,
        workspace_dir=Path(ws),
    )
    if _inspect.isawaitable(res):
        res = await res
    if isinstance(res, dict):
        clean_tid = sanitize_identifier(body.task_id) if body.task_id else ""
        if clean_tid:
            res.setdefault("task_id", clean_tid)
        return mask_secrets_recursive(res)
    return {"ok": True, "result": coerce_text(mask_secrets(str(res)))}
