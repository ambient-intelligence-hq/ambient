"""Session reaper, sandbox recovery and the readiness route.

No e2b, DB or Redis: the store, broker, sandbox and kill call are fakes.
"""
from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ambient.config import settings
from ambient.server.reaper import SessionReaper
from ambient.server.routes import health
from ambient.server.runner import SandboxNotReady, SessionRunner
from ambient.server.sandbox import SandboxLimits


class Store:
    def __init__(self, sessions=()):
        self.sessions = {s["session_id"]: s for s in sessions}
        self.asked = None
        self.touched = []

    async def list_sessions_with_idle_sandbox(self, idle_cutoff, hard_cutoff, limit=200):
        self.asked = (idle_cutoff, hard_cutoff)
        return [s for s in self.sessions.values() if (s.get("sandbox") or {}).get("id")]

    async def update_session(self, session_id, mutator, touch=True):
        if session_id not in self.sessions:
            raise KeyError(session_id)
        self.sessions[session_id] = mutator(self.sessions[session_id])
        self.touched.append((session_id, touch))
        return self.sessions[session_id]

    async def get_file(self, _vid):
        return None


class Broker:
    def __init__(self, running=()):
        self.running = set(running)

    async def owner(self, session_id):
        return "worker-1" if session_id in self.running else None


def _session(sid, box="box_1"):
    return {"session_id": sid, "status": "ready", "sandbox": {"backend": "e2b", "id": box, "status": "ready"}}


class FakeRunner:
    def __init__(self, idle_for=0.0, running=False):
        self.last_active = time.monotonic() - idle_for
        self._running = running
        self.released = False

    def is_running(self):
        return self._running

    async def release_local(self):
        self.released = True


class ReaperTests(unittest.IsolatedAsyncioTestCase):
    def _reaper(self, store, broker=None, runners=None, kill=None):
        self.killed = []
        return SessionReaper(store=store, broker=broker or Broker(), runners=runners if runners is not None else {},
                             kill=kill or self.killed.append)

    async def test_an_idle_sessions_sandbox_is_stopped_and_the_session_kept(self):
        store = Store([_session("ses_a", "box_a")])
        runner = FakeRunner()
        runners = {"ses_a": runner}
        self.assertEqual(await self._reaper(store, runners=runners).reap_sandboxes(), 1)
        self.assertEqual(self.killed, ["box_a"])
        rec = store.sessions["ses_a"]
        self.assertEqual(rec["sandbox"], {"backend": "e2b", "id": None, "status": "stopped"})
        self.assertEqual(rec["status"], "ready")                 # still usable
        self.assertEqual(store.touched, [("ses_a", False)])      # reaping is not activity
        self.assertEqual(runners, {})
        self.assertTrue(runner.released)

    async def test_a_session_with_a_run_in_flight_is_left_alone(self):
        store = Store([_session("ses_busy"), _session("ses_idle", "box_2")])
        await self._reaper(store, Broker(running={"ses_busy"})).reap_sandboxes()
        self.assertEqual(self.killed, ["box_2"])
        self.assertEqual(store.sessions["ses_busy"]["sandbox"]["status"], "ready")

    async def test_a_sandbox_that_is_already_gone_is_still_recorded_as_stopped(self):
        def kill(_id):
            raise RuntimeError("not found")

        store = Store([_session("ses_a")])
        self.assertEqual(await self._reaper(store, kill=kill).reap_sandboxes(), 1)
        self.assertEqual(store.sessions["ses_a"]["sandbox"]["status"], "stopped")

    async def test_cutoffs_follow_the_settings_and_zero_turns_one_off(self):
        store = Store()
        with mock.patch.multiple(settings, session_idle_ttl_seconds=600, session_hard_ttl_seconds=0):
            await self._reaper(store).reap_sandboxes()
        idle_cutoff, hard_cutoff = store.asked
        self.assertIsNone(hard_cutoff)
        self.assertRegex(idle_cutoff, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        store.asked = None
        with mock.patch.multiple(settings, session_idle_ttl_seconds=0, session_hard_ttl_seconds=0):
            self.assertEqual(await self._reaper(store).reap_sandboxes(), 0)
        self.assertIsNone(store.asked)

    async def test_only_the_lock_holder_reaps(self):
        class Redis:
            def __init__(self, got):
                self.got = got

            async def set(self, *_a, **_k):
                return self.got

        store = Store([_session("ses_a")])
        broker = Broker()
        broker.redis = Redis(False)
        self.assertEqual(await self._reaper(store, broker).reap_sandboxes(), 0)
        broker.redis = Redis(True)
        self.assertEqual(await self._reaper(store, broker).reap_sandboxes(), 1)

    async def test_idle_runners_leave_memory_and_busy_or_recent_ones_stay(self):
        idle, recent, busy = FakeRunner(idle_for=4000), FakeRunner(idle_for=10), FakeRunner(idle_for=4000, running=True)
        runners = {"idle": idle, "recent": recent, "busy": busy}
        with mock.patch.object(settings, "session_idle_ttl_seconds", 1800):
            self.assertEqual(await self._reaper(Store(), runners=runners).evict_idle_runners(), 1)
        self.assertEqual(sorted(runners), ["busy", "recent"])
        self.assertTrue(idle.released)


class Box:
    """Stand-in for E2BMediaSandbox."""
    made = 0

    def __init__(self, alive=True, connectable=True):
        self.alive, self.connectable, self.id = alive, connectable, "box_old"

    def create(self, **_k):
        Box.made += 1
        self.id, self.alive = f"box_new_{Box.made}", True

    def connect(self, sid):
        if not self.connectable:
            raise RuntimeError("sandbox not found")
        self.id = sid

    def is_running(self):
        return self.alive


def _runner(store, mode="agent"):
    return SessionRunner(session_id="ses_a", video_id="vid", model="m", max_turns_per_run=5, backend="e2b",
                         limits=SandboxLimits(), store=store, broker=Broker(), mode=mode)


class SandboxRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Box.made = 0
        p = mock.patch("ambient.server.runner.self_video_analysis_enabled", lambda _m: True)
        p.start()
        self.addCleanup(p.stop)

    def _boxes(self, **kw):
        return mock.patch("ambient.sandboxes.e2b.media_sandbox.E2BMediaSandbox", lambda: Box(**kw))

    async def test_a_stopped_session_gets_a_fresh_sandbox_on_its_next_message(self):
        store = Store([_session("ses_a", None)])
        r = _runner(store)
        with self._boxes():
            await r.attach_sandbox({"backend": "e2b", "id": None, "status": "stopped"})
        self.assertEqual(r.sandbox_id, "box_new_1")
        sandbox = dict(store.sessions["ses_a"]["sandbox"])
        # The hard lifetime counts from when this sandbox started.
        self.assertRegex(sandbox.pop("started_at"), r"^\d{4}-\d\d-\d\dT[\d:.]+Z$")
        self.assertEqual(sandbox, {"backend": "e2b", "id": "box_new_1", "status": "ready"})

    async def test_a_sandbox_that_cannot_be_reached_is_replaced(self):
        store = Store([_session("ses_a", "box_old")])
        r = _runner(store)
        with self._boxes(connectable=False):
            await r.attach_sandbox({"backend": "e2b", "id": "box_old", "status": "ready"})
        self.assertEqual(r.sandbox_id, "box_new_1")

    async def test_a_live_sandbox_is_reused(self):
        store = Store([_session("ses_a", "box_old")])
        r = _runner(store)
        with self._boxes():
            await r.attach_sandbox({"backend": "e2b", "id": "box_old", "status": "ready"})
        self.assertEqual(r.sandbox_id, "box_old")
        self.assertEqual(Box.made, 0)

    async def test_a_session_still_booting_is_not_given_a_second_sandbox(self):
        r = _runner(Store([_session("ses_a", None)]))
        with self._boxes(), self.assertRaises(SandboxNotReady):
            await r.attach_sandbox({"backend": "e2b", "id": None, "status": "starting"})
        self.assertEqual(Box.made, 0)

    async def test_fast_mode_waits_until_a_turn_needs_a_sandbox(self):
        r = _runner(Store([_session("ses_a", None)]), mode="fast")
        with self._boxes():
            await r.attach_sandbox({"backend": "e2b", "id": None, "status": "stopped"})
        self.assertEqual(Box.made, 0)
        self.assertIsNone(r._media_box)

    async def test_a_cached_runner_replaces_a_sandbox_that_died_under_it(self):
        store = Store([_session("ses_a", "box_old")])
        r = _runner(store)
        r._media_box = Box(alive=False)
        with self._boxes():
            await r._ensure_live_box()
        self.assertEqual(r.sandbox_id, "box_new_1")
        self.assertIs(r._dispatcher.media_box, r._media_box)
        live = r._media_box
        with self._boxes():
            await r._ensure_live_box()           # alive now: nothing to do
        self.assertIs(r._media_box, live)
        self.assertEqual(Box.made, 1)


class ReadyzTests(unittest.TestCase):
    def _client(self, **fail):
        def part(name):
            async def ping():
                if fail.get(name):
                    raise ConnectionError("down")
            return SimpleNamespace(ping=ping)

        app = FastAPI()
        app.include_router(health.router)
        app.state.store, app.state.broker, app.state.index = part("postgres"), part("redis"), part("index")
        return TestClient(app)

    def test_ready_when_everything_answers(self):
        r = self._client().get("/v1/readyz")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"status": "ok", "checks": {"postgres": "ok", "redis": "ok", "index": "ok"}})

    def test_503_names_the_part_that_failed_without_details(self):
        r = self._client(redis=True).get("/v1/readyz")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["checks"], {"postgres": "ok", "redis": "failed: ConnectionError", "index": "ok"})

    def test_liveness_does_not_depend_on_anything(self):
        self.assertEqual(self._client(postgres=True, redis=True).get("/v1/healthz").json(), {"status": "ok"})


if __name__ == "__main__":
    unittest.main()
