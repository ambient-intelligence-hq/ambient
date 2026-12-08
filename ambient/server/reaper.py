"""Stops what idle sessions leave running.

Two jobs, both on a timer in every worker:

- **Sandboxes** (one worker at a time, by a Redis lock). A session on the e2b
  backend keeps a sandbox alive in the cloud. Once the session has been idle
  for ``SESSION_IDLE_TTL_SECONDS``, or is older than ``SESSION_HARD_TTL_SECONDS``,
  its sandbox is killed and the session record says ``sandbox.status = "stopped"``.
  The session itself is kept: its next message boots a fresh sandbox
  (``SessionRunner.attach_sandbox``). Sessions with a run in flight are skipped.
- **Runners** (each worker, its own cache). ``app.state.runners`` holds a whole
  conversation per session in memory. Runners idle past the same TTL are dropped;
  the conversation is in Postgres and is loaded again on the next message.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ambient.config import settings

log = logging.getLogger(__name__)

_LOCK = "sessions:reaper:lock"


def _cutoff(seconds: int) -> str:
    return ((datetime.now(timezone.utc) - timedelta(seconds=seconds))
            .isoformat(timespec="milliseconds").replace("+00:00", "Z"))


def _kill_sandbox(sandbox_id: str) -> None:
    from e2b import Sandbox
    Sandbox.kill(sandbox_id)   # False when it is already gone; that's fine


class SessionReaper:
    def __init__(self, *, store: Any, broker: Any, runners: dict, kill=_kill_sandbox) -> None:
        self.store, self.broker, self.runners = store, broker, runners
        self._kill = kill
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        if settings.session_reap_seconds > 0:
            self._task = asyncio.create_task(self._loop(), name="session-reaper")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=settings.session_reap_seconds)
                return
            except asyncio.TimeoutError:
                pass
            try:
                await self.evict_idle_runners()
                await self.reap_sandboxes()
            except Exception:  # noqa: BLE001
                log.exception("session reaper error")

    # --- this worker's runner cache ---------------------------------------

    async def evict_idle_runners(self) -> int:
        idle = settings.session_idle_ttl_seconds
        if idle <= 0:
            return 0
        now, dropped = time.monotonic(), 0
        for session_id, runner in list(self.runners.items()):
            if runner.is_running() or now - getattr(runner, "last_active", now) < idle:
                continue
            self.runners.pop(session_id, None)
            try:
                await runner.release_local()
            except Exception:  # noqa: BLE001
                log.exception("could not release runner %s", session_id)
            dropped += 1
        if dropped:
            log.info("session reaper: dropped %d idle runner(s) from memory", dropped)
        return dropped

    # --- sandboxes, across the whole deployment ---------------------------

    async def _leader(self) -> bool:
        r = getattr(self.broker, "redis", None)
        if r is None:
            return True     # no Redis (tests, single process): just do it
        return bool(await r.set(_LOCK, "1", nx=True, px=int(settings.session_reap_seconds * 1000 * 0.9)))

    async def reap_sandboxes(self) -> int:
        idle, hard = settings.session_idle_ttl_seconds, settings.session_hard_ttl_seconds
        if (idle <= 0 and hard <= 0) or not await self._leader():
            return 0
        rows = await self.store.list_sessions_with_idle_sandbox(
            _cutoff(idle) if idle > 0 else None, _cutoff(hard) if hard > 0 else None)
        reaped = 0
        for rec in rows:
            session_id = rec["session_id"]
            sandbox_id = (rec.get("sandbox") or {}).get("id")
            if not sandbox_id or await self.broker.owner(session_id):
                continue        # a run holds the lease: leave it alone
            try:
                await asyncio.to_thread(self._kill, sandbox_id)
            except Exception as exc:  # noqa: BLE001
                # Usually already gone (e2b's own idle timeout). Record it as stopped either way.
                log.warning("session reaper: kill %s failed: %s", sandbox_id, exc)
            try:
                await self.store.update_session(session_id, lambda r: {
                    **r, "sandbox": {**(r.get("sandbox") or {}), "id": None, "status": "stopped"}}, touch=False)
            except KeyError:
                continue
            runner = self.runners.pop(session_id, None)
            if runner is not None:
                await runner.release_local()
            reaped += 1
        if reaped:
            log.info("session reaper: stopped %d idle sandbox(es)", reaped)
        return reaped
