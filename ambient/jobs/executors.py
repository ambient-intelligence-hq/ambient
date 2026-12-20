"""What runs one item of a job.

An executor takes a recipe's spec and one item id and returns an output and
what it cost. It raises ``ItemError`` with a kind so the worker knows whether
to try again. ``FakeExecutor`` makes no model call: it is for testing the queue.
"""
from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from typing import Any, Protocol

# Kinds worth another attempt; anything else fails the item at once.
RETRYABLE = {"rate_limit", "timeout", "server", "error", "rows_failed"}
# The engine is refusing every run (daily spend cap, or an admin paused it), or
# the run's relay is not connected: the item goes back untouched and the whole
# run pauses with this as its reason. It resumes by itself when that clears.
HOLD = {"spend_cap", "engine_paused", "needs_relay"}
# The run's relay refused a call (its spend cap, a model it does not allow, a key
# the provider refused): every other call would be refused too. The run pauses
# like a hold, but stays paused until a person fixes that and resumes it.
PAUSE = {"relay_refused"}


class ItemError(Exception):
    def __init__(self, kind: str, message: str = "", cost_usd: float = 0.0) -> None:
        super().__init__(message or kind)
        self.kind = kind
        self.cost_usd = cost_usd

    @property
    def retryable(self) -> bool:
        return self.kind in RETRYABLE


@dataclass
class ItemResult:
    output: Any
    cost_usd: float = 0.0


class Executor(Protocol):
    async def run(self, spec: dict[str, Any], item_id: str, attempt: int) -> ItemResult: ...


def check_output(output: Any, schema: dict[str, Any] | None) -> None:
    """A light check against the recipe's output schema: an object with its required keys."""
    if not schema:
        return
    if schema.get("type") == "object" and not isinstance(output, dict):
        raise ItemError("schema", "the output is not an object")
    missing = [k for k in schema.get("required") or [] if not isinstance(output, dict) or k not in output]
    if missing:
        raise ItemError("schema", f"the output is missing: {', '.join(missing)}")


def _roll(*parts: Any) -> float:
    """A repeatable number in [0, 1) for these parts."""
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


class FakeExecutor:
    """Settings, under ``spec["fake"]``:

      seconds        how long an item takes (default 0.05)
      cost_usd       cost of one attempt (default 0.001)
      rate_limit     share of attempts that hit a rate limit
      server_error   share of attempts that fail with a server error
      missing        share of items whose video is missing (fails every time)
      bad_output     share of items whose output never matches the schema
      label          copied into the output, so two recipe versions differ

    The same item and attempt always behave the same way.
    """

    async def run(self, spec: dict[str, Any], item_id: str, attempt: int) -> ItemResult:
        cfg = spec.get("fake") or {}
        cost = float(cfg.get("cost_usd", 0.001))
        await asyncio.sleep(float(cfg.get("seconds", 0.05)))
        if _roll("missing", item_id) < float(cfg.get("missing", 0)):
            raise ItemError("missing", f"no video for {item_id}")
        if _roll("rate", item_id, attempt) < float(cfg.get("rate_limit", 0)):
            raise ItemError("rate_limit", "429 from the provider")
        if _roll("server", item_id, attempt) < float(cfg.get("server_error", 0)):
            raise ItemError("server", "502 from the provider", cost_usd=cost)
        output: dict[str, Any] = {"item": item_id, "label": cfg.get("label", "a"),
                                  "answer": "yes" if _roll("answer", item_id, cfg.get("label", "a")) < 0.5 else "no"}
        if _roll("bad", item_id) < float(cfg.get("bad_output", 0)):
            output.pop("answer")
        try:
            check_output(output, spec.get("output_schema"))
        except ItemError as exc:
            exc.cost_usd = cost
            raise
        return ItemResult(output=output, cost_usd=cost)


EXECUTORS: dict[str, type] = {"fake": FakeExecutor}


def build_executor(spec: dict[str, Any]) -> Executor:
    name = spec.get("executor") or "fake"
    if name == "engine":
        from ambient.jobs.engine import EngineExecutor
        return EngineExecutor()
    if name == "manifest":
        raise ValueError("manifest runs need the engine's video index and model access: start the run, "
                         "and a running engine works on it")
    if name not in EXECUTORS:
        raise ValueError(f"unknown executor {name!r}; known: engine, {', '.join(sorted(EXECUTORS))}")
    return EXECUTORS[name]()
