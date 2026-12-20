"""The worker loop: claim an item, run it, record what happened, repeat.

Any number of these may run against one run, in one process or many. The
concurrency limit and the budget are enforced by ``JobStore.claim``, not here,
so starting more workers than the limit only means some of them wait.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import Awaitable, Callable, Optional

from ambient.jobs.executors import HOLD, PAUSE, Executor, ItemError, build_executor
from ambient.jobs.store import JobStore

log = logging.getLogger(__name__)


def new_worker_id() -> str:
    return f"w{os.getpid()}-{uuid.uuid4().hex[:6]}"


async def _keep_lease(store: JobStore, run_id: str, item_id: str, worker: str, every: float) -> None:
    while True:
        await asyncio.sleep(every)
        try:
            if not await store.heartbeat(run_id, item_id, worker):
                return
        except Exception:
            log.exception("lease renewal failed for %s/%s", run_id, item_id)


async def _run_one(store: JobStore, executor: Executor, spec: dict, item: dict, worker: str,
                   lease_seconds: float) -> None:
    run_id, item_id = item["run_id"], item["item_id"]
    beat = asyncio.create_task(_keep_lease(store, run_id, item_id, worker, max(0.05, lease_seconds / 3)))
    try:
        try:
            result = await executor.run(spec, item_id, item["attempts"])
        except ItemError as exc:
            if exc.kind in HOLD or exc.kind in PAUSE:
                await store.release(run_id, item_id, worker, cost_usd=exc.cost_usd)
                await store.set_status(run_id, "paused", exc.kind)
                return
            await store.fail(run_id, item_id, worker, exc.kind, str(exc), retryable=exc.retryable,
                             cost_usd=exc.cost_usd)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # an unexpected failure gets another attempt, up to the cap
            log.exception("item %s/%s failed", run_id, item_id)
            await store.fail(run_id, item_id, worker, "error", f"{type(exc).__name__}: {exc}", retryable=True)
        else:
            await store.complete(run_id, item_id, worker, result.output, result.cost_usd)
    finally:
        beat.cancel()


async def work(store: JobStore, run_id: str, *, executor: Optional[Executor] = None, tasks: Optional[int] = None,
               poll_seconds: float = 0.5, stay_when_paused: bool = False,
               gate: Optional[Callable[[], Awaitable[bool]]] = None) -> str:
    """Work on a run until it is done or paused. Returns "done" or "paused".

    `gate`, when given, is asked before each claim; False means "not now" (the
    engine uses it to leave run slots free for people).
    """
    run = await store.get_run(run_id)
    if run is None:
        raise KeyError(run_id)
    recipe = await store.get_recipe(run["recipe_name"], run["recipe_version"], owner=run.get("owner") or "")
    if recipe is None:
        raise KeyError(f"{run['recipe_name']}@{run['recipe_version']}")
    # The executor learns the run's kind (a trial does not publish its results).
    spec = {**recipe["spec"], "_run_kind": run.get("kind") or "trial", "_run_id": run_id}
    if run.get("relay_id"):
        # Its model calls go through that user's relay, on their key.
        spec["_relay_id"] = run["relay_id"]
    if run.get("owner"):
        # A user's run: its rows and calls are theirs, and it publishes nothing.
        spec["_owner"] = run["owner"]
    executor = executor or build_executor(spec)
    outcome = {"state": "done"}

    async def loop() -> None:
        worker = new_worker_id()
        while True:
            if gate is not None and not await gate():
                await asyncio.sleep(poll_seconds)
                continue
            state, item = await store.claim(run_id, worker)
            if state == "item":
                await _run_one(store, executor, spec, item, worker, run["lease_seconds"])
            elif state == "done":
                return
            elif state == "paused" and not stay_when_paused:
                outcome["state"] = "paused"
                return
            else:
                await asyncio.sleep(poll_seconds)

    await asyncio.gather(*(loop() for _ in range(tasks or run["concurrency"])))
    return outcome["state"]
