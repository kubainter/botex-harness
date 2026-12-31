# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""PWA gate routes."""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse

from botex.server import server_cloud as sc
from botex.server.pwa_gate import (
    GATE_COOKIE,
    GATE_PAGE_HTML,
    GATE_PATH,
    GATE_TTL_SECONDS,
    issue_gate_cookie,
)

router = APIRouter()


@router.get(GATE_PATH, response_class=HTMLResponse)
def pwa_gate_page() -> HTMLResponse:
    return HTMLResponse(
        GATE_PAGE_HTML,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
        },
    )


@router.post("/api/auth/gate")
def pwa_gate_issue(request: Request, response: Response) -> Dict[str, Any]:
    if request.scope.get("botex_principal") == "agent":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: agent credentials cannot mint operator browser sessions",
        )
    if sc._is_auth_configured():
        origin = request.headers.get("origin", "")
        host = request.headers.get("host", "")
        if (
            not origin
            or not sc._is_allowed_origin(origin, host)
            or request.headers.get("x-agent-id")
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: operator gate requires an allowlisted browser origin",
            )
    proto = (
        (request.headers.get("x-forwarded-proto") or request.url.scheme or "")
        .split(",")[0]
        .strip()
        .lower()
    )
    response.set_cookie(
        GATE_COOKIE,
        issue_gate_cookie(),
        max_age=GATE_TTL_SECONDS,
        httponly=True,
        secure=(proto == "https"),
        samesite="strict",
        path="/",
    )
    return {"ok": True}
