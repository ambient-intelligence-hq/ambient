"""Runs jobs inside the engine.

Every engine process keeps one task per active run. The limits live in the job
tables (ambient/jobs/store.py), so several processes working the same run still
hold its concurrency and budget.

An item is run by calling this engine's own /v1 session routes in process (no
network), so a job goes through the same checks as any caller: run slots, the
per-run caps, the daily spend cap and the pause switch.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Optional

import httpx

from ambient.config import settings
from ambient.jobs.engine import EngineExecutor
from ambient.jobs.executors import HOLD, build_executor
from ambient.jobs.store import JobStore
from ambient.jobs.worker import work
from ambient.server import concurrency, spend

log = logging.getLogger(__name__)


class _NotInProcess(logging.Filter):
    """Drops httpx's INFO line for the engine's requests to itself (agent steps
    following their sessions several times a second). Requests to anything
    else, and every warning or error, are still logged."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno > logging.INFO or "http://engine/" not in record.getMessage()


def _quiet_inprocess_requests() -> None:
    log = logging.getLogger("httpx")
    if not any(isinstance(f, _NotInProcess) for f in log.filters):
        log.addFilter(_NotInProcess())


class JobService:
    def __init__(self, app: Any, broker: Any, store: Optional[JobStore] = None) -> None:
        self.app = app
        self.broker = broker
        self.store = store or JobStore(schema=os.environ.get("AMBIENT_JOBS_SCHEMA") or None)
        self._client: Optional[httpx.AsyncClient] = None
        self._loop_task: Optional[asyncio.Task] = None
        self._runs: dict[str, asyncio.Task] = {}
        self._manifests: Any = None     # one ManifestExecutor per process, made on first use

    async def start(self) -> None:
        await self.store.connect()
        if settings.jobs_worker:
            self._loop_task = asyncio.create_task(self._loop(), name="jobs")

    async def stop(self) -> None:
        tasks = [t for t in [self._loop_task, *self._runs.values()] if t is not None and not t.done()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # Items that were in flight keep their lease and are taken again when it runs out.
        if self._client is not None:
            await self._client.aclose()
        await self.store.close()

    def _engine(self) -> httpx.AsyncClient:
        if self._client is None:
            _quiet_inprocess_requests()
            self._client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False),
                base_url="http://engine/v1", timeout=60.0, headers={"x-api-key": settings.api_key})
        return self._client

    def _manifest_executor(self) -> Any:
        """Model steps call models directly (not through sessions), so they
        take no run slot; the daily spend cap and the pause switch still apply
        to every call. Agent steps open sessions on this engine, like any caller."""
        if self._manifests is None:
            from ambient.jobs.manifest_run import ManifestExecutor
            from ambient.jobs.manifest_services import build_services
            state = self.app.state
            self._manifests = ManifestExecutor(build_services(
                getattr(state, "store", None), getattr(state, "index", None), self.broker, self.store,
                engine=self._engine))
        return self._manifests

    async def may_claim(self) -> bool:
        """False while taking another run slot would leave too few for people."""
        cap = int(settings.max_concurrent_runs or 0)
        if cap <= 0:
            return True
        room = max(1, cap - max(0, int(settings.jobs_reserved_run_slots)))
        return await concurrency.running(self.broker) < room

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("jobs: check failed")
            await asyncio.sleep(max(0.2, settings.jobs_poll_seconds))

    async def tick(self) -> None:
        # A run the engine put on hold starts again once the engine allows runs;
        # one waiting for its relay, once that relay is connected (and the
        # engine is not paused: the daily cap does not apply to relayed runs).
        held = [r for r in await self.store.list_runs("paused", 200) if r.get("pause_reason") in HOLD]
        if held:
            st = await spend.status(self.broker)
            for run in held:
                if run["pause_reason"] == "needs_relay":
                    ready = not st["paused"] and await self._relay_connected(run.get("relay_id"))
                else:
                    ready = st["runs_allowed"]
                if ready:
                    await self.store.set_status(run["id"], "running")
        for run in await self.store.list_runs("running", 200):
            task = self._runs.get(run["id"])
            if task is None or task.done():
                self._runs[run["id"]] = asyncio.create_task(self._work(run), name=f"job-{run['id']}")
        for run_id in [k for k, t in self._runs.items() if t.done()]:
            self._runs.pop(run_id, None)

    async def _relay_connected(self, relay_id: Optional[str]) -> bool:
        if not relay_id or getattr(self.broker, "redis", None) is None:
            return False
        from ambient.server import relay
        try:
            return await relay.connected(self.broker, relay_id)
        except Exception:  # noqa: BLE001 - try again on the next check
            log.exception("jobs: could not check relay %s", relay_id)
            return False

    async def _work(self, run: dict) -> None:
        try:
            recipe = await self.store.get_recipe(run["recipe_name"], run["recipe_version"], owner=run.get("owner") or "")
            spec = (recipe or {}).get("spec") or {}
            on_engine = spec.get("executor") == "engine"
            if spec.get("executor") == "manifest":
                # Agent steps take run slots: leave room for people, as engine recipes do.
                on_engine = any(st.get("uses") == "agent" for st in spec.get("steps") or [])
                executor = self._manifest_executor()
            else:
                executor = EngineExecutor(self._engine()) if on_engine else build_executor(spec)
            await work(self.store, run["id"], executor=executor, gate=self.may_claim if on_engine else None)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("jobs: run %s stopped", run["id"])
