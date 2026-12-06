"""Process-wide handle to the active index, set by the server lifespan or the
local MCP, so agent tools (``ambient.tools.index_tools``) can reach it."""
from __future__ import annotations

from typing import Any, Optional

_STATE: dict[str, Any] = {"index": None, "search": None, "files": None}


def set_runtime(index, search, files=None) -> None:
    _STATE.update(index=index, search=search, files=files)


def get_index():
    if _STATE["index"] is None:
        raise RuntimeError("the video index is not available in this process")
    return _STATE["index"]


def get_search():
    if _STATE["search"] is None:
        raise RuntimeError("the video index is not available in this process")
    return _STATE["search"]


def get_files() -> Optional[Any]:
    """Optional async callable(collection_id) -> list of file records (server mode)."""
    return _STATE["files"]
