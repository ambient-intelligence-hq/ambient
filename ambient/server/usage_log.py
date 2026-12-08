"""One row per search and per question, in the ``usage_events`` table.

Who asked comes from the caller: the ``X-Ambient-User`` / ``X-Ambient-Source``
headers, or a session's ``metadata.actor_id`` (else ``user_id``) and
``metadata.source``. Writing a row never fails the request it describes.
"""
from __future__ import annotations

import logging
import time
import uuid
from typing import Any, Optional

from ambient.config import settings

log = logging.getLogger(__name__)

SOURCES = ("studio", "mcp", "api")
MODES = ("search", "ask_video", "ask_collection", "deep", "tool")
_MAX_DETAIL = 8000
_MAX_QUERY = 4000
_MAX_IDS = 100


def _clean(value: Any, limit: int = 200) -> Optional[str]:
    return str(value)[:limit] if value not in (None, "") else None


def caller(request: Any = None, record: Optional[dict] = None) -> tuple[Optional[str], str]:
    """(user id, source) for a request, falling back to the session it is about."""
    headers = getattr(request, "headers", None) or {}
    meta = (record or {}).get("metadata") or {}
    user = _clean(headers.get("x-ambient-user")) or _clean(meta.get("actor_id")) or _clean(meta.get("user_id"))
    source = str(headers.get("x-ambient-source") or meta.get("source") or "api").lower()
    return user, source if source in SOURCES else "api"


def run_mode(mode: Optional[str], multi: bool) -> str:
    """The logged mode of a question: agent runs are ``deep``, fast ones by scope."""
    if mode != "fast":
        return "deep"
    return "ask_collection" if multi else "ask_video"


async def record(store: Any, *, mode: str, query: Optional[str], caller: tuple[Optional[str], str] = (None, "api"),
                 collection_id: Optional[str] = None, session_id: Optional[str] = None,
                 result_ids: Optional[list] = None, result_count: Optional[int] = None,
                 latency_ms: Optional[float] = None, input_tokens: int = 0, output_tokens: int = 0,
                 cost_usd: float = 0.0, cache_hit: Optional[bool] = None, status: str = "ok") -> None:
    add = getattr(store, "add_usage_event", None)
    if add is None or not settings.usage_log:
        return
    try:
        ids = [str(i) for i in (result_ids or [])][:_MAX_IDS] if result_ids is not None else None
        await add({
            "id": f"use_{uuid.uuid4().hex[:16]}",
            "user_id": caller[0], "source": caller[1],
            "collection_id": collection_id, "session_id": session_id,
            "mode": mode,
            "query": (query or "")[:_MAX_QUERY] if settings.usage_log_queries else None,
            "result_count": result_count if result_count is not None else (len(result_ids) if result_ids is not None else None),
            "result_ids": ids,
            "latency_ms": int(latency_ms) if latency_ms is not None else None,
            "input_tokens": int(input_tokens or 0), "output_tokens": int(output_tokens or 0),
            "cost_usd": float(cost_usd or 0.0),
            "cache_hit": cache_hit, "status": str(status)[:40],
        })
    except Exception:  # noqa: BLE001 - a lost log row must not fail a search or a run
        log.exception("could not record a usage event")


def _bounded(value: Any) -> Any:
    """`value` if it is JSON of a sane size, else a note saying it was dropped."""
    import json
    try:
        size = len(json.dumps(value))
    except (TypeError, ValueError):
        return {"dropped": "not JSON"}
    return value if size <= _MAX_DETAIL else {"dropped": f"{size} bytes"}


async def record_tool(store: Any, *, tool: str, user_id: Optional[str] = None, token_id: Optional[str] = None,
                      session_id: Optional[str] = None, arguments: Any = None, result: Any = None,
                      latency_ms: Optional[float] = None, status: str = "ok", source: str = "mcp") -> bool:
    """One tool call an agent made. ``result`` is a summary (ids and counts), never media."""
    add = getattr(store, "add_usage_event", None)
    if add is None or not settings.usage_log:
        return False
    try:
        detail = {}
        if settings.usage_log_queries and arguments is not None:
            detail["arguments"] = _bounded(arguments)
        if result is not None:
            detail["result"] = _bounded(result)
        await add({
            "id": f"use_{uuid.uuid4().hex[:16]}",
            "user_id": _clean(user_id), "source": source if source in SOURCES else "api",
            "session_id": _clean(session_id), "mode": "tool",
            "tool": _clean(tool, 80), "token_id": _clean(token_id), "detail": detail or None,
            "latency_ms": int(latency_ms) if isinstance(latency_ms, (int, float)) else None,
            "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
            "status": str(status)[:40],
        })
        return True
    except Exception:  # noqa: BLE001 - a lost log row must not fail the call it describes
        log.exception("could not record a tool call")
        return False


class RunMark:
    """What a session's totals were when a run started, so its own share can be logged."""

    def __init__(self, usage: dict, question: Optional[str]) -> None:
        self.started = time.monotonic()
        self.question = question
        self.base = {k: usage.get(k) or 0 for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cost")}

    def delta(self, usage: dict) -> dict:
        d = {k: (usage.get(k) or 0) - v for k, v in self.base.items()}
        return {"input_tokens": d["input_tokens"], "output_tokens": d["output_tokens"], "cost_usd": d["cost"],
                "cache_hit": d["cache_read_input_tokens"] > 0,
                "latency_ms": (time.monotonic() - self.started) * 1000}
