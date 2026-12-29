"""FastAPI dependencies."""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, HTTPException, Request

if TYPE_CHECKING:
    from dicorina.config import DicorinaConfig
    from dicorina.http_face.service import ProxyService


# These run on every DICOMweb request and never block, so they are `async def`:
# a sync `def` dependency costs a worker-thread hop (a full event-loop round trip)
# each — on the QIDO fast path two hops were ~70% of the framework time.
async def get_config(request: Request) -> DicorinaConfig:
    return request.app.state.config


async def get_service(request: Request) -> ProxyService:
    return request.app.state.service


async def verify_token(request: Request) -> None:
    """No-op when http.auth_token is empty (MVP); else require a matching bearer/header."""
    token = request.app.state.config.http.auth_token
    if not token:
        return
    auth = request.headers.get("Authorization", "")
    provided = auth[len("Bearer ") :].strip() if auth.startswith("Bearer ") else ""
    if not provided:
        provided = request.headers.get("X-Internal-Token", "")
    if not (provided and hmac.compare_digest(provided, token)):
        raise HTTPException(status_code=401, detail="Invalid or missing token")


async def reject_head(request: Request) -> None:
    """Keep HEAD off the DICOMweb routes: 405 before the endpoint runs.

    FastAPI answers HEAD on a GET route by running the handler and dropping the
    body. On the streaming routes that starts a C-FIND/C-MOVE and abandons the
    stream after its first chunk; an aborted C-MOVE then keeps its pool slot
    until the driver thread exits (the DIMSE timeout), so a single 100 ms HEAD
    would 503 every other WADO and C-MOVE caller for ~30s. Before FastAPI 0.170
    HEAD was a plain 405 — this keeps it one.
    """
    if request.method == "HEAD":
        raise HTTPException(status_code=405, headers={"Allow": "GET"})


ConfigDep = Annotated["DicorinaConfig", Depends(get_config)]
ServiceDep = Annotated["ProxyService", Depends(get_service)]
