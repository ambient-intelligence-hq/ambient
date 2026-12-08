"""Operator controls: pause and resume paid work, and read today's spend.

Full key only: these routes are refused in the public scope.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, Query, Request

from ambient.server import spend, usage_log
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


@router.post("/usage_events", status_code=201)
async def add_usage_event(request: Request, body: dict[str, Any] = Body(...)) -> dict:
    """Log one tool call made through a front end that holds the full key (the
    Studio's MCP endpoint). Best-effort: ``recorded`` says whether a row was written."""
    tool = body.get("tool")
    if not isinstance(tool, str) or not tool.strip():
        raise APIError(400, "invalid_request", "tool is required")
    ok = await usage_log.record_tool(
        request.app.state.store, tool=tool.strip(), user_id=body.get("user_id"), token_id=body.get("token_id"),
        session_id=body.get("session_id"), arguments=body.get("arguments"), result=body.get("result"),
        latency_ms=body.get("latency_ms"), status=str(body.get("status") or "ok"),
        source=str(body.get("source") or "mcp").lower())
    return {"recorded": ok}


@router.get("/usage_events")
async def list_usage_events(request: Request, session_id: Optional[str] = Query(None),
                            source: Optional[str] = Query(None),
                            limit: int = Query(200, ge=1, le=1000)) -> dict:
    """The usage log, newest first. With ``session_id``: that session's events in
    the order they happened (one MCP session read back as a trajectory)."""
    rows = await request.app.state.store.list_usage_events(limit=limit, session_id=session_id, source=source)
    for r in rows:
        if r.get("ts") is not None and not isinstance(r["ts"], str):
            r["ts"] = r["ts"].isoformat()
    return {"data": rows}
