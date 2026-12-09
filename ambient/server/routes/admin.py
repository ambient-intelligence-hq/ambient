"""Operator controls: pause and resume paid work, and read today's spend.

Full key only: these routes are refused in the public scope.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, Request

from ambient.server import spend
from ambient.server.auth import require_api_key
from ambient.server.errors import APIError
from ambient.server.scope import public_only


async def _full_key_only(request: Request) -> None:
    if public_only(request):
        raise APIError(403, "forbidden", "this route is not available in the public scope")


router = APIRouter(prefix="/v1/admin", dependencies=[Depends(require_api_key), Depends(_full_key_only)])


@router.get("/status")
async def get_status(request: Request) -> dict:
    return await spend.status(request.app.state.broker)


@router.post("/pause")
async def pause(request: Request, body: Optional[dict[str, Any]] = Body(None)) -> dict:
    """Refuse new agent runs and imports until /resume. Runs in flight finish."""
    reason = (body or {}).get("reason")
    await spend.pause(request.app.state.broker, reason if isinstance(reason, str) else None)
    return await spend.status(request.app.state.broker)


@router.post("/resume")
async def resume(request: Request) -> dict:
    await spend.resume(request.app.state.broker)
    return await spend.status(request.app.state.broker)
