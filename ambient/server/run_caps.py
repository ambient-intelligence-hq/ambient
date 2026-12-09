"""Per-run caps: how much one user message may spend before the agent has to answer.

A session stores the caps its creator asked for. A run started by a public-scope
caller (ambient/server/scope.py) is also held to the public ceiling below, so
such a caller can lower a cap but can't raise or remove one. Full-key callers
keep whatever the session asks for. 0 means "no cap" everywhere.
"""
from __future__ import annotations

from typing import Optional

from ambient.config import settings

KEYS = ("max_turns_per_run", "max_tool_calls_per_run", "max_input_tokens_per_run",
        "max_seconds_per_run")


def public_ceiling() -> dict[str, int]:
    return {
        "max_turns_per_run": settings.public_max_turns_per_run,
        "max_tool_calls_per_run": settings.public_max_tool_calls_per_run,
        "max_input_tokens_per_run": settings.public_max_input_tokens_per_run,
        "max_seconds_per_run": settings.public_max_seconds_per_run,
    }


def clamp(requested: dict[str, int], ceiling: Optional[dict[str, int]]) -> dict[str, int]:
    """The caps a run uses: each requested cap, held to the ceiling when there is one."""
    out = {}
    for key in KEYS:
        want = max(0, int(requested.get(key) or 0))
        top = max(0, int((ceiling or {}).get(key) or 0))
        out[key] = top if top and (not want or want > top) else want
    return out
