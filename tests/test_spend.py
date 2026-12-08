"""Daily spend counter, daily cap and the pause switch (ambient/server/spend.py).

No network, DB or Redis: the broker carries an in-memory stand-in for Redis.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ambient.config import settings
from ambient.server import spend
from ambient.server.errors import APIError
from ambient.server.routes import admin
from ambient.server.runner import SessionRunner
from ambient.server.sandbox import SandboxLimits


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}
        self.broken = False

    def _check(self):
        if self.broken:
            raise ConnectionError("redis is down")

    async def get(self, key):
        self._check()
        return self.data.get(key)

    async def set(self, key, value):
        self._check()
        self.data[key] = value

    async def delete(self, key):
        self._check()
        self.data.pop(key, None)

    async def incrbyfloat(self, key, amount):
        self._check()
        self.data[key] = str(float(self.data.get(key) or 0) + amount)

    async def expire(self, key, _seconds):
        self._check()


def _broker() -> SimpleNamespace:
    return SimpleNamespace(redis=FakeRedis())


def _cap(usd: float):
    return mock.patch.object(settings, "daily_spend_cap_usd", usd)


class SpendTests(unittest.IsolatedAsyncioTestCase):
    async def test_costs_add_up_for_the_day(self):
        b = _broker()
        await spend.add(b, 0.25)
        await spend.add(b, 0.5)
        await spend.add(b, 0)        # nothing to add
        await spend.add(b, -1)       # never subtracts
        self.assertAlmostEqual(await spend.today(b), 0.75)
        self.assertEqual(list(b.redis.data), [spend._spend_key()])

    async def test_runs_are_allowed_under_the_cap_and_refused_at_it(self):
        b = _broker()
        with _cap(1.0):
            await spend.add(b, 0.99)
            await spend.require_runs_allowed(b)
            await spend.add(b, 0.01)
            with self.assertRaises(APIError) as ctx:
                await spend.require_runs_allowed(b)
        self.assertEqual(ctx.exception.status_code, 429)
        err = ctx.exception.detail["error"]
        self.assertEqual(err["code"], "daily_spend_cap_reached")
        self.assertTrue(err["details"]["resets_at"].endswith("T00:00:00Z"))

    async def test_the_cap_does_not_stop_imports_or_search(self):
        b = _broker()
        with _cap(1.0):
            await spend.add(b, 5)
            await spend.require_imports_allowed(b)
            self.assertFalse(await spend.paid_search_allowed(b))   # search runs, without rerank

    async def test_no_cap_means_no_limit(self):
        b = _broker()
        with _cap(0):
            await spend.add(b, 10_000)
            await spend.require_runs_allowed(b)
            st = await spend.status(b)
        self.assertIsNone(st["daily_spend_cap_usd"])
        self.assertTrue(st["runs_allowed"])

    async def test_yesterdays_spend_does_not_count(self):
        b = _broker()
        b.redis.data[spend._spend_key("2000-01-01")] = "999"
        with _cap(1.0):
            await spend.require_runs_allowed(b)

    async def test_pause_refuses_runs_and_imports_until_resume(self):
        b = _broker()
        await spend.pause(b, "provider outage")
        for check in (spend.require_runs_allowed, spend.require_imports_allowed):
            with self.assertRaises(APIError) as ctx:
                await check(b)
            self.assertEqual(ctx.exception.status_code, 503)
            self.assertEqual(ctx.exception.detail["error"]["code"], "paused")
            self.assertIn("provider outage", ctx.exception.detail["error"]["message"])
        st = await spend.status(b)
        self.assertTrue(st["paused"])
        self.assertFalse(st["runs_allowed"])
        await spend.resume(b)
        await spend.require_runs_allowed(b)
        await spend.require_imports_allowed(b)

    async def test_a_redis_outage_lets_requests_through(self):
        b = _broker()
        await spend.pause(b)
        b.redis.broken = True
        with _cap(0.01):
            await spend.add(b, 1)                 # logged and dropped
            await spend.require_runs_allowed(b)   # can't tell: allowed

    async def test_without_redis_everything_is_allowed(self):
        await spend.add(None, 1)
        await spend.require_runs_allowed(SimpleNamespace())
        self.assertEqual(await spend.today(None), 0.0)


class RunnerSpendTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_runs_cost_reaches_the_daily_total(self):
        b = _broker()

        class Store:
            async def update_session(self, *_a, **_k):
                return {}

        r = SessionRunner(session_id="ses_1", video_id="vid_1", model="m", max_turns_per_run=5,
                          backend="inprocess", limits=SandboxLimits(), store=Store(), broker=b)

        async def emit(*_a):
            return None

        r._emit = emit
        await r._record_usage("run_1", 1, "m", {"prompt_tokens": 10, "completion_tokens": 2, "cost": 0.3}, "agent")
        await r._record_usage("run_1", 1, "m", {"prompt_tokens": 10, "completion_tokens": 2, "cost": 0.2},
                              "tool:focus_clip")
        self.assertEqual(await spend.today(b), 0.0)      # flushed with the usage, not per call
        await r._persist_usage()
        await r._persist_usage()                         # nothing new: not counted twice
        self.assertAlmostEqual(await spend.today(b), 0.5)


class RouteRefusalTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_message_is_refused_before_a_run_starts(self):
        from ambient.server.routes import managed_agents as ma

        b = _broker()
        claimed = []

        async def claim(_sid):
            claimed.append(1)
            return True

        b.claim = claim

        class Store:
            async def get_session(self, _sid):
                return {"session_id": "ses_1"}

        request = SimpleNamespace(headers={}, state=SimpleNamespace(read_only=False),
                                  app=SimpleNamespace(state=SimpleNamespace(store=Store(), broker=b, runners={})))
        body = {"events": [{"type": "user.message", "content": [{"type": "text", "text": "hi"}]}]}
        with _cap(1.0):
            await spend.add(b, 2)
            with self.assertRaises(APIError) as ctx:
                await ma.send_events("ses_1", request, body)
        self.assertEqual(ctx.exception.detail["error"]["code"], "daily_spend_cap_reached")
        self.assertEqual(claimed, [])       # no lease taken, nothing to clean up


class AdminRouteTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(admin.router)
        app.state.broker = _broker()
        self.app = app
        self.client = TestClient(app)
        self.keys = mock.patch.multiple(settings, api_key="full-key", api_key_read="read-key")
        self.keys.start()
        self.addCleanup(self.keys.stop)

    def _h(self, key="full-key", **extra):
        return {"Authorization": f"Bearer {key}", **extra}

    def test_pause_status_resume(self):
        r = self.client.post("/v1/admin/pause", json={"reason": "maintenance"}, headers=self._h())
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["paused"])
        self.assertEqual(r.json()["pause_reason"], "maintenance")
        self.assertFalse(self.client.get("/v1/admin/status", headers=self._h()).json()["runs_allowed"])
        r = self.client.post("/v1/admin/resume", headers=self._h())
        self.assertFalse(r.json()["paused"])
        self.assertTrue(r.json()["runs_allowed"])

    def test_status_reports_todays_spend_and_the_cap(self):
        import asyncio
        asyncio.run(spend.add(self.app.state.broker, 1.5))
        with _cap(1.0):
            st = self.client.get("/v1/admin/status", headers=self._h()).json()
        self.assertEqual(st["spend_today_usd"], 1.5)
        self.assertEqual(st["daily_spend_cap_usd"], 1.0)
        self.assertTrue(st["cap_reached"])
        self.assertFalse(st["runs_allowed"])
        self.assertTrue(st["imports_allowed"])

    def test_needs_the_full_key(self):
        self.assertEqual(self.client.get("/v1/admin/status").status_code, 401)
        self.assertEqual(self.client.post("/v1/admin/pause", headers=self._h("read-key")).status_code, 403)
        self.assertEqual(self.client.post("/v1/admin/pause",
                                          headers=self._h(**{"X-Ambient-Scope": "public"})).status_code, 403)
        self.assertFalse(self.client.get("/v1/admin/status", headers=self._h()).json()["paused"])


if __name__ == "__main__":
    unittest.main()
