"""Run limits (ambient/server/concurrency.py) and the ffmpeg job limit.

The run-limit tests use a real Redis (REDIS_URL, database 15) because the slot
logic is a Lua script; they are skipped when Redis isn't reachable.
"""
from __future__ import annotations

import os
import threading
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

from ambient.config import settings
from ambient.server import concurrency
from ambient.server.errors import APIError
from ambient.tools import media_limit


def _limits(runs: int = 0, per_user: int = 1):
    return mock.patch.multiple(settings, max_concurrent_runs=runs, max_runs_per_user=per_user)


class RunLimitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import redis.asyncio as aioredis

        base = (os.environ.get("REDIS_URL") or settings.redis_url).rsplit("/", 1)
        url = (base[0] if base[-1].isdigit() else "/".join(base)) + "/15"
        self.redis = aioredis.from_url(url, decode_responses=True, socket_connect_timeout=1)
        try:
            await self.redis.ping()
        except Exception as exc:  # noqa: BLE001
            await self.redis.aclose()
            self.skipTest(f"Redis not reachable: {exc}")
        # Own key names per test so runs don't collide with each other or with data.
        tag = uuid.uuid4().hex[:8]
        self.patches = [
            mock.patch.object(concurrency, "RUNS_KEY", f"test:{tag}:runs"),
            mock.patch.object(concurrency, "_user_key", lambda u: f"test:{tag}:user:{u}"),
            mock.patch.object(concurrency, "_session_user_key", lambda s: f"test:{tag}:ses:{s}"),
        ]
        for p in self.patches:
            p.start()
        self.tag = tag
        self.broker = SimpleNamespace(redis=self.redis)

    async def asyncTearDown(self):
        for p in getattr(self, "patches", []):
            p.stop()
        keys = [k async for k in self.redis.scan_iter(f"test:{self.tag}:*")]
        if keys:
            await self.redis.delete(*keys)
        await self.redis.aclose()

    async def _refused(self, session_id, user_id=None) -> str:
        with self.assertRaises(APIError) as ctx:
            await concurrency.acquire(self.broker, session_id, user_id)
        self.assertEqual(ctx.exception.status_code, 429)
        return ctx.exception.detail["error"]["code"]

    async def test_the_server_limit_refuses_the_run_past_it(self):
        with _limits(runs=2):
            await concurrency.acquire(self.broker, "ses_a")
            await concurrency.acquire(self.broker, "ses_b")
            self.assertEqual(await self._refused("ses_c"), "busy")
            self.assertEqual(await concurrency.running(self.broker), 2)
            await concurrency.release(self.broker, "ses_a")
            await concurrency.acquire(self.broker, "ses_c")

    async def test_a_session_that_holds_a_slot_keeps_it(self):
        with _limits(runs=1):
            await concurrency.acquire(self.broker, "ses_a")
            await concurrency.acquire(self.broker, "ses_a")
            self.assertEqual(await concurrency.running(self.broker), 1)

    async def test_no_limit_by_default(self):
        with _limits(runs=0):
            for i in range(25):
                await concurrency.acquire(self.broker, f"ses_{i}")
            self.assertEqual(await concurrency.running(self.broker), 25)

    async def test_a_dead_runs_slot_expires(self):
        with _limits(runs=1):
            await self.redis.zadd(concurrency.RUNS_KEY, {"ses_dead": time.time() - 1})
            await concurrency.acquire(self.broker, "ses_a")
            self.assertEqual(await concurrency.running(self.broker), 1)

    async def test_one_run_per_user(self):
        with _limits(per_user=1):
            await concurrency.acquire(self.broker, "ses_a", "user_1")
            self.assertEqual(await self._refused("ses_b", "user_1"), "run_in_progress")
            await concurrency.acquire(self.broker, "ses_c", "user_2")     # someone else is fine
            await concurrency.acquire(self.broker, "ses_d")               # no user id: not counted
            await concurrency.release(self.broker, "ses_a")
            await concurrency.acquire(self.broker, "ses_b", "user_1")

    async def test_the_per_user_limit_can_be_turned_off(self):
        with _limits(per_user=0):
            await concurrency.acquire(self.broker, "ses_a", "user_1")
            await concurrency.acquire(self.broker, "ses_b", "user_1")

    async def test_a_run_refused_as_busy_does_not_hold_the_users_slot(self):
        with _limits(runs=1, per_user=1):
            await concurrency.acquire(self.broker, "ses_a", "user_1")
            self.assertEqual(await self._refused("ses_b", "user_2"), "busy")
            await concurrency.release(self.broker, "ses_a")
            await concurrency.acquire(self.broker, "ses_c", "user_2")

    async def test_renew_keeps_slots_and_does_not_revive_a_released_run(self):
        with _limits(runs=1, per_user=1):
            await concurrency.acquire(self.broker, "ses_a", "user_1")
            await self.redis.zadd(concurrency.RUNS_KEY, {"ses_a": time.time() + 1})
            await concurrency.renew(self.broker, "ses_a")
            self.assertGreater(await self.redis.zscore(concurrency.RUNS_KEY, "ses_a"), time.time() + 60)
            await concurrency.release(self.broker, "ses_a")
            await concurrency.renew(self.broker, "ses_a")
            self.assertEqual(await concurrency.running(self.broker), 0)

    async def test_releasing_an_old_run_leaves_the_users_newer_one(self):
        with _limits(per_user=1):
            await concurrency.acquire(self.broker, "ses_a", "user_1")
            # ses_a's user slot expired and ses_b took it; ses_a then finishes late.
            await self.redis.set(concurrency._user_key("user_1"), "ses_b")
            await concurrency.release(self.broker, "ses_a")
            self.assertEqual(await self.redis.get(concurrency._user_key("user_1")), "ses_b")


class WithoutRedisTests(unittest.IsolatedAsyncioTestCase):
    async def test_everything_is_allowed_without_redis(self):
        with _limits(runs=1):
            for sid in ("a", "b"):
                await concurrency.acquire(SimpleNamespace(), sid, "user_1")
            await concurrency.renew(None, "a")
            await concurrency.release(None, "a")

    async def test_a_redis_outage_lets_the_run_through(self):
        class Broken:
            def __getattr__(self, _name):
                async def fail(*_a, **_k):
                    raise ConnectionError("redis is down")
                return fail

        with _limits(runs=1):
            await concurrency.acquire(SimpleNamespace(redis=Broken()), "ses_a", "user_1")
            await concurrency.release(SimpleNamespace(redis=Broken()), "ses_a")

    def test_user_id_comes_from_session_metadata(self):
        self.assertEqual(concurrency.user_id_of({"metadata": {"user_id": "u1"}}), "u1")
        self.assertEqual(concurrency.user_id_of({"metadata": {"user_id": 42}}), "42")
        self.assertIsNone(concurrency.user_id_of({"metadata": {"user_id": ""}}))
        self.assertIsNone(concurrency.user_id_of({"metadata": {}}))
        self.assertIsNone(concurrency.user_id_of(None))


class SendEventsSlotTests(unittest.IsolatedAsyncioTestCase):
    """The events route takes the slots for the session's user and gives them back on failure."""

    async def _send(self, runner, acquire=None):
        from ambient.server.routes import managed_agents as ma

        calls = {"acquire": [], "release": [], "lease_released": 0}

        async def fake_acquire(_broker, sid, uid=None):
            calls["acquire"].append((sid, uid))
            if acquire:
                raise acquire

        async def fake_release(_broker, sid):
            calls["release"].append(sid)

        class Store:
            async def get_session(self, _sid):
                return {"session_id": "ses_1", "metadata": {"user_id": "user_7"}}

            async def append_event(self, *_a):
                return {"event_id": "evt_1", "seq": 1, "ts": "now"}

        class Broker:
            async def claim(self, _sid):
                return True

            async def release(self, _sid):
                calls["lease_released"] += 1

        state = SimpleNamespace(store=Store(), broker=Broker(), runners={"ses_1": runner})
        request = SimpleNamespace(headers={}, app=SimpleNamespace(state=state),
                                  state=SimpleNamespace(read_only=False))
        body = {"events": [{"type": "user.message", "content": [{"type": "text", "text": "hi"}]}]}
        with mock.patch.object(ma.concurrency, "acquire", fake_acquire), \
                mock.patch.object(ma.concurrency, "release", fake_release):
            try:
                await ma.send_events("ses_1", request, body)
            except Exception as exc:  # noqa: BLE001
                calls["error"] = exc
        return calls

    async def test_a_message_takes_the_slots_for_the_sessions_user(self):
        class Runner:
            async def submit_user_message(self, *_a, **_k):
                return None

        calls = await self._send(Runner())
        self.assertEqual(calls["acquire"], [("ses_1", "user_7")])
        self.assertEqual(calls["release"], [])          # the runner gives them back
        self.assertNotIn("error", calls)

    async def test_a_refused_message_gives_back_the_lease(self):
        busy = APIError(429, "busy", "busy")
        calls = await self._send(SimpleNamespace(), acquire=busy)
        self.assertIs(calls["error"], busy)
        self.assertEqual(calls["lease_released"], 1)

    async def test_a_message_that_fails_to_start_gives_back_its_slots(self):
        class Runner:
            async def submit_user_message(self, *_a, **_k):
                raise RuntimeError("could not start")

        calls = await self._send(Runner())
        self.assertEqual(calls["release"], ["ses_1"])
        self.assertEqual(calls["lease_released"], 1)


class MediaLimitTests(unittest.TestCase):
    def _peak(self, limit: int, jobs: int = 8) -> int:
        active = peak = 0
        lock = threading.Lock()

        def job():
            nonlocal active, peak
            with media_limit.media_slot():
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.03)
                with lock:
                    active -= 1

        with mock.patch.object(settings, "max_concurrent_media_jobs", limit):
            threads = [threading.Thread(target=job) for _ in range(jobs)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        return peak

    def test_jobs_past_the_limit_wait(self):
        self.assertEqual(self._peak(2), 2)

    def test_zero_means_no_limit(self):
        self.assertGreater(self._peak(0), 2)

    def test_run_holds_a_slot_and_returns_the_result(self):
        with mock.patch.object(settings, "max_concurrent_media_jobs", 1), \
                mock.patch.object(media_limit.subprocess, "run", return_value="done") as run:
            self.assertEqual(media_limit.run(["ffmpeg", "-version"], capture_output=True), "done")
        run.assert_called_once_with(["ffmpeg", "-version"], capture_output=True)

    def test_thread_cap_covers_decoder_filters_and_encoder(self):
        cmd = ["ffmpeg", "-nostdin", "-ss", "1", "-i", "in.mp4", "-vf", "fps=1", "out_%04d.jpg"]
        with mock.patch.object(settings, "ffmpeg_threads", 2):
            self.assertEqual(media_limit.with_thread_cap(cmd), [
                "ffmpeg", "-filter_threads", "2", "-nostdin", "-ss", "1",
                "-threads", "2", "-i", "in.mp4", "-vf", "fps=1",
                "-threads", "2", "out_%04d.jpg"])

    def test_thread_cap_leaves_other_commands_alone(self):
        own = ["ffmpeg", "-i", "in.mp4", "-threads", "1", "out.jpg"]
        with mock.patch.object(settings, "ffmpeg_threads", 2):
            self.assertEqual(media_limit.with_thread_cap(own), own)
            self.assertEqual(media_limit.with_thread_cap(["ffprobe", "-i", "in.mp4"]),
                             ["ffprobe", "-i", "in.mp4"])
        with mock.patch.object(settings, "ffmpeg_threads", 0):
            cmd = ["ffmpeg", "-i", "in.mp4", "out.jpg"]
            self.assertEqual(media_limit.with_thread_cap(cmd), cmd)

    def test_capped_command_still_produces_frames(self):
        import shutil, subprocess, tempfile, os
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not installed")
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "in.mp4")
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                            "testsrc=size=96x96:rate=10", "-t", "2", src], check=True)
            with mock.patch.object(settings, "ffmpeg_threads", 2):
                r = media_limit.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-ss", "0",
                                     "-i", src, "-t", "2", "-vf", "fps=2", "-pix_fmt", "yuvj420p",
                                     "-q:v", "3", os.path.join(d, "f_%04d.jpg")], capture_output=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(len([f for f in os.listdir(d) if f.startswith("f_")]), 4)


if __name__ == "__main__":
    unittest.main()
