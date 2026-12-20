"""Probes: one manifest step tried on one video, in the background, with a record.

try_step used to hold one HTTP request open for the whole step, and an agent
step can take many minutes: the caller saw nothing until the end, and when the
request broke it lost everything (how far it got, what it cost, whether the
session was still running). Now a probe is a row in job_probes:

  start()   makes the row and runs the step in a task on this worker
  view()    the row as the caller sees it: status, live progress, the result or
            a failure record (ambient/jobs/failures.py), who pays
  stop()    asks the probe to end; works from any worker

While it runs, the task writes progress (phase, turns, tool calls, spend so far,
the session ids) and a heartbeat every few seconds. A probe whose heartbeat stops
(its worker restarted) is reported as lost. Nothing a probe does is kept as step
rows or call records: a run never reuses it.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Awaitable, Callable, Optional

from ambient.jobs import failures

log = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 3.0
# A running probe whose worker has not written for this long is reported lost.
LOST_AFTER_SECONDS = 60.0
# How long stop() waits for the probe's sessions to end before answering.
STOP_WAIT_SECONDS = 15.0


def new_probe_id() -> str:
    return f"prb_{uuid.uuid4().hex[:16]}"


class Probes:
    """`store` is the JobStore; `stop_session(session_id)` asks an engine session
    to end (ambient.server.runner.request_session_stop); `session_status(id)`
    returns a session's status ("running" while a run is in flight)."""

    def __init__(self, store: Any, stop_session: Callable[[str], Awaitable[Any]],
                 session_status: Callable[[str], Awaitable[Optional[str]]]) -> None:
        self.store = store
        self.stop_session = stop_session
        self.session_status = session_status
        self.tasks: dict[str, asyncio.Task] = {}

    async def start(self, run_probe: Callable[[Callable[[dict[str, Any]], None]], Awaitable[dict[str, Any]]], *,
                    owner: str, manifest: Optional[str], step: str, uses: Optional[str],
                    model: Optional[str], video_id: str, relay_id: Optional[str],
                    provider: Optional[str]) -> str:
        """Start `run_probe(on_progress)` in the background; returns the probe id.
        `run_probe` returns the probe's result, or raises an error with a `kind`."""
        probe_id = new_probe_id()
        await self.store.create_probe(probe_id, owner=owner, manifest=manifest, step=step, uses=uses,
                                      model=model, video_id=video_id, relay_id=relay_id, provider=provider)
        task = asyncio.create_task(self._run(probe_id, run_probe, provider, bool(relay_id)),
                                   name=f"probe-{probe_id}")
        self.tasks[probe_id] = task
        task.add_done_callback(lambda _t: self.tasks.pop(probe_id, None))
        return probe_id

    async def wait(self, probe_id: str, seconds: float) -> None:
        """Wait up to `seconds` for a probe started on this worker to finish."""
        task = self.tasks.get(probe_id)
        if task is None or seconds <= 0:
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), seconds)
        except asyncio.TimeoutError:
            pass
        except Exception:  # noqa: BLE001 - the task records its own failure
            pass

    async def _run(self, probe_id: str, run_probe: Callable[..., Awaitable[dict[str, Any]]],
                   provider: Optional[str], relay: bool) -> None:
        progress: dict[str, Any] = {"phase": "starting", "phase_since": time.time(), "turns": 0,
                                    "tool_calls": 0, "session_ids": [], "cost_usd": 0.0}
        changed = asyncio.Event()

        def on_progress(update: dict[str, Any]) -> None:
            sid = update.get("session_id")
            if sid and sid not in progress["session_ids"]:
                progress["session_ids"].append(sid)
            for key in ("phase", "phase_since", "turns", "tool_calls", "last_tool", "model",
                        "turn_seconds"):
                if key in update:
                    progress[key] = update[key]
            if "cost_usd" in update:
                progress["cost_usd"] = round(float(update["cost_usd"] or 0), 6)
            changed.set()

        async def keep_writing(work: asyncio.Task) -> None:
            while not work.done():
                try:
                    await asyncio.wait_for(changed.wait(), HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    pass
                changed.clear()
                try:
                    if await self.store.probe_progress(probe_id, dict(progress), progress["cost_usd"]):
                        work.cancel()
                        return
                except Exception:  # noqa: BLE001 - the next beat tries again
                    log.debug("probe %s: progress write failed", probe_id, exc_info=True)

        work = asyncio.create_task(run_probe(on_progress))
        writer = asyncio.create_task(keep_writing(work))
        try:
            result = await work
        except asyncio.CancelledError:
            # Stopped (stop() or this worker shutting down): end its sessions too.
            work.cancel()
            for sid in progress["session_ids"]:
                await self._stop_session(sid)
            progress["phase"] = "stopped"
            await self.store.finish_probe(
                probe_id, "stopped", progress=progress, cost_usd=progress["cost_usd"],
                error={**failures.describe("stopped", ""), **self._facts(progress, relay, provider)})
            return
        except Exception as exc:  # noqa: BLE001 - every failure is recorded as such
            # A step that failed or timed out must not leave a session spending.
            for sid in progress["session_ids"]:
                await self._stop_session(sid)
            kind = getattr(exc, "kind", None) or "engine_error"
            cost = float(getattr(exc, "cost_usd", 0) or 0)
            progress["phase"] = "failed"
            record = {**failures.describe(kind, str(exc), provider=provider, relay=relay),
                      **self._facts(progress, relay, provider, max(cost, progress["cost_usd"]))}
            call = getattr(exc, "call", None)
            await self.store.finish_probe(probe_id, "failed", error=record, progress=progress,
                                          cost_usd=max(cost, progress["cost_usd"]),
                                          result={"calls": [call]} if isinstance(call, dict) else None)
            return
        finally:
            writer.cancel()
        cost = float(result.get("cost_usd") or 0)
        rows = result.get("rows") or []
        failed = [r for r in rows if r.get("state") == "failed"]
        progress["phase"] = "failed" if failed else "done"
        if failed:
            first = failed[0]
            record = {**failures.describe(first.get("error_kind") or "error", first.get("error") or "",
                                          provider=provider, relay=relay),
                      **self._facts(progress, relay, provider, max(cost, progress["cost_usd"]))}
            await self.store.finish_probe(probe_id, "failed", result=result, error=record, progress=progress,
                                          cost_usd=max(cost, progress["cost_usd"]))
        else:
            await self.store.finish_probe(probe_id, "done", result=result, progress=progress,
                                          cost_usd=max(cost, progress["cost_usd"]))

    @staticmethod
    def _facts(progress: dict[str, Any], relay: bool, provider: Optional[str],
               cost: Optional[float] = None) -> dict[str, Any]:
        return {"turn": progress.get("turns", 0) + (1 if progress.get("phase") in ("model", "failed") else 0),
                "spent_usd": round(cost if cost is not None else progress.get("cost_usd", 0.0), 6),
                "paid_by": "your relay" if relay else "the server",
                "session_ids": list(progress.get("session_ids") or [])}

    async def _stop_session(self, session_id: str) -> None:
        try:
            await self.stop_session(session_id)
        except Exception:  # noqa: BLE001 - reported by view() as still running
            log.warning("probe: could not ask session %s to stop", session_id, exc_info=True)

    async def stop(self, probe_id: str, owner: Optional[str] = None) -> Optional[dict[str, Any]]:
        """Ask a probe to end, then wait (up to STOP_WAIT_SECONDS) for it and its
        sessions to finish. Works from any worker: the flag is in the database,
        and each session is asked through Redis."""
        rec = await self.store.request_probe_stop(probe_id, owner)
        if rec is None:
            return None
        if rec.get("finished_at") is None:
            for sid in (rec.get("progress") or {}).get("session_ids") or []:
                await self._stop_session(sid)
            task = self.tasks.get(probe_id)
            if task is not None:
                task.cancel()
        deadline = time.monotonic() + STOP_WAIT_SECONDS
        while time.monotonic() < deadline:
            view = await self.view(probe_id, owner)
            if view and view["status"] != "running" and not view.get("sessions_running"):
                return view
            await asyncio.sleep(0.5)
        return await self.view(probe_id, owner)

    async def view(self, probe_id: str, owner: Optional[str] = None) -> Optional[dict[str, Any]]:
        rec = await self.store.get_probe(probe_id, owner)
        if rec is None:
            return None
        progress = rec.get("progress") or {}
        status = rec["status"]
        if status == "running" and float(rec.get("heartbeat_age") or 0) > LOST_AFTER_SECONDS:
            status = "lost"
        out: dict[str, Any] = {
            "type": "job_probe", "id": rec["id"], "status": status, "step": rec["step"], "uses": rec["uses"],
            "model": rec["model"], "manifest": rec["manifest"], "video_id": rec["video_id"],
            "paid_by": "your relay" if rec.get("relay_id") else "the server",
            "provider": rec.get("provider"), "spent_usd": round(float(rec.get("cost_usd") or 0), 6),
            "seconds": round(float(rec.get("seconds") or 0), 1), "progress": progress,
            # How long the current phase has lasted, by the engine's clock.
            "phase_seconds": (round(max(0.0, time.time() - float(progress["phase_since"])), 1)
                              if status == "running" and progress.get("phase_since") else None),
            "session_ids": progress.get("session_ids") or [],
            "created_at": rec["created_at"].isoformat() if rec.get("created_at") else None,
            "finished_at": rec["finished_at"].isoformat() if rec.get("finished_at") else None,
        }
        if status == "lost":
            out["error"] = {"where": "engine", "kind": "lost",
                            "message": "The engine worker running this probe stopped reporting (it may have "
                                       "restarted); the probe is no longer running.",
                            "retry": True, "next": "Try the step again."}
        if rec.get("error"):
            out["error"] = rec["error"]
        if rec.get("result") is not None:
            out["result"] = rec["result"]
        if status in ("running", "stopped", "failed", "lost") and out["session_ids"]:
            running = []
            for sid in out["session_ids"]:
                try:
                    if await self.session_status(sid) == "running":
                        running.append(sid)
                except Exception:  # noqa: BLE001 - unknown counts as not confirmed
                    running.append(sid)
            out["sessions_running"] = running
        return out
