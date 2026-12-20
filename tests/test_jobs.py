"""Jobs queue, against a real Postgres when one is reachable (skipped otherwise).

No model is called: every run uses the fake executor. Tables live in a
throwaway schema that is dropped afterwards.
"""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import unittest
import uuid

from ambient.config import settings
from ambient.jobs.executors import FakeExecutor, ItemError, ItemResult, check_output
from ambient.jobs.store import JobStore
from ambient.jobs.worker import work

PG = os.environ.get("TEST_DATABASE_URL") or settings.database_url
ITEMS = [f"v{i:03d}" for i in range(40)]


class JobsCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        try:
            import asyncpg
            self.admin = await asyncpg.connect(PG, timeout=2)
        except Exception as exc:
            self.skipTest(f"no Postgres: {exc}")
        self.schema = f"jobs_test_{uuid.uuid4().hex[:10]}"
        self.store = JobStore(PG, schema=self.schema)
        await self.store.connect()

    async def asyncTearDown(self) -> None:
        await self.store.close()
        await self.admin.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        await self.admin.close()

    async def start(self, fake: dict | None = None, items=ITEMS, name="r", **kw) -> str:
        spec = {"executor": "fake", "fake": {"seconds": 0.02, **(fake or {})},
                "output_schema": {"type": "object", "required": ["answer"]}}
        version = await self.store.save_recipe(name, spec)
        kw.setdefault("retry_seconds", 0.01)
        return await self.store.create_run(name, version, list(items), **kw)


class RecipeAndSampleTest(JobsCase):
    async def test_versions_are_kept_and_unchanged_spec_is_not_a_new_version(self):
        self.assertEqual(await self.store.save_recipe("r", {"prompt": "a"}), 1)
        self.assertEqual(await self.store.save_recipe("r", {"prompt": "a"}), 1)
        self.assertEqual(await self.store.save_recipe("r", {"prompt": "b"}), 2)
        self.assertEqual((await self.store.get_recipe("r", 1))["spec"], {"prompt": "a"})
        self.assertEqual((await self.store.get_recipe("r"))["version"], 2)

    async def test_a_sample_keeps_its_items(self):
        await self.store.save_sample("s", ["a", "b", "a"])
        self.assertEqual((await self.store.get_sample("s"))["items"], ["a", "b"])
        with self.assertRaises(ValueError):
            await self.store.save_sample("s", ["a", "c"])


class QueueTest(JobsCase):
    async def test_every_item_finishes_once(self):
        run = await self.start(concurrency=5)
        self.assertEqual(await work(self.store, run), "done")
        p = await self.store.progress(run)
        self.assertEqual((p["status"], p["done"], p["failed"]), ("done", len(ITEMS), 0))
        self.assertAlmostEqual(p["spent"], 0.001 * len(ITEMS))
        self.assertTrue(all(i["attempts"] == 1 for i in await self.store.list_items(run)))

    async def test_limit_holds_with_more_workers_than_the_limit(self):
        run = await self.start(concurrency=3)
        live = {"now": 0, "peak": 0}

        class Counting(FakeExecutor):
            async def run(self, spec, item_id, attempt):
                live["now"] += 1
                live["peak"] = max(live["peak"], live["now"])
                try:
                    return await super().run(spec, item_id, attempt)
                finally:
                    live["now"] -= 1

        ex = Counting()
        await asyncio.gather(*(work(self.store, run, executor=ex, tasks=6, poll_seconds=0.01) for _ in range(2)))
        self.assertEqual(live["peak"], 3)
        self.assertEqual((await self.store.progress(run))["done"], len(ITEMS))

    async def test_server_errors_are_retried_then_succeed(self):
        run = await self.start({"server_error": 0.3}, concurrency=4, max_attempts=6)
        await work(self.store, run, poll_seconds=0.01)
        items = await self.store.list_items(run)
        self.assertTrue(all(i["state"] == "done" for i in items))
        self.assertTrue(any(i["attempts"] > 1 for i in items))
        # Failed attempts that were billed are counted too.
        self.assertGreater((await self.store.progress(run))["spent"], 0.001 * len(ITEMS))

    async def test_missing_video_and_bad_output_fail_once_and_the_run_goes_on(self):
        run = await self.start({"missing": 0.2, "bad_output": 0.2}, concurrency=4)
        self.assertEqual(await work(self.store, run, poll_seconds=0.01), "done")
        p = await self.store.progress(run)
        self.assertEqual(p["done"] + p["failed"], len(ITEMS))
        self.assertTrue({"missing", "schema"} <= set(p["failed_by_kind"]))
        failed = [i for i in await self.store.list_items(run) if i["state"] == "failed"]
        self.assertTrue(all(i["attempts"] == 1 for i in failed))

    async def test_retries_stop_at_the_attempt_cap(self):
        run = await self.start({"server_error": 1.0}, items=ITEMS[:3], concurrency=3, max_attempts=3)
        await work(self.store, run, poll_seconds=0.01)
        items = await self.store.list_items(run)
        self.assertEqual({(i["state"], i["attempts"], i["error_kind"]) for i in items}, {("failed", 3, "server")})

    async def test_rate_limit_cuts_the_limit_and_it_climbs_back(self):
        run = await self.start(items=ITEMS[:2], concurrency=8)
        _, item = await self.store.claim(run, "w1")
        await self.store.fail(run, item["item_id"], "w1", "rate_limit", "429", retryable=True)
        self.assertEqual((await self.store.get_run(run))["current_limit"], 4)
        await work(self.store, run, poll_seconds=0.01)
        r = await self.store.get_run(run)
        self.assertGreater(r["current_limit"], 4)
        self.assertLessEqual(r["current_limit"], 8)

    async def test_budget_pauses_and_resume_finishes(self):
        run = await self.start(concurrency=2, budget_usd=0.01)
        self.assertEqual(await work(self.store, run, poll_seconds=0.01), "paused")
        p = await self.store.progress(run)
        self.assertEqual((p["status"], p["pause_reason"]), ("paused", "budget"))
        # Overshoot is bounded by what was in flight when the budget was reached.
        self.assertLessEqual(p["spent"], 0.01 + 0.001 * 2)
        self.assertGreater(p["pending"], 0)
        await self.store.set_budget(run, 1.0)
        self.assertTrue(await self.store.set_status(run, "running"))
        self.assertEqual(await work(self.store, run, poll_seconds=0.01), "done")
        self.assertEqual((await self.store.progress(run))["done"], len(ITEMS))

    async def test_a_held_item_keeps_its_cost_and_a_late_cost_counts_toward_the_budget(self):
        run = await self.start(items=ITEMS[:2], budget_usd=0.05)
        _, item = await self.store.claim(run, "w1")
        # Held (a key limit, a spend cap): the attempt is not counted, its spend is.
        await self.store.release(run, item["item_id"], "w1", cost_usd=0.02)
        self.assertAlmostEqual((await self.store.progress(run))["spent"], 0.02)
        # An answer billed after its call was given up on, charged to that item.
        self.assertTrue(await self.store.add_cost(run, item["item_id"], 0.04))
        self.assertFalse(await self.store.add_cost(run, item["item_id"], 0.04, owner="someone_else"))
        self.assertAlmostEqual((await self.store.progress(run))["spent"], 0.06)
        self.assertEqual(await work(self.store, run, poll_seconds=0.01), "paused")
        self.assertEqual((await self.store.get_run(run))["pause_reason"], "budget")

    async def test_a_relay_refusal_pauses_the_run_until_it_is_resumed(self):
        class Refused:
            async def run(self, spec, item_id, attempt):
                raise ItemError("relay_refused", "the relay refused the call: spend cap reached", cost_usd=0.01)

        run = await self.start(items=ITEMS[:3], concurrency=1)
        self.assertEqual(await work(self.store, run, executor=Refused(), poll_seconds=0.01), "paused")
        r, p = await self.store.get_run(run), await self.store.progress(run)
        self.assertEqual((r["status"], r["pause_reason"]), ("paused", "relay_refused"))
        # Nothing was failed or used up, and what was spent is counted.
        self.assertEqual((p["failed"], p["pending"]), (0, 3))
        self.assertAlmostEqual(p["spent"], 0.01)

        class Fine:
            async def run(self, spec, item_id, attempt):
                return ItemResult(output={"answer": "yes"}, cost_usd=0.0)

        self.assertTrue(await self.store.set_status(run, "running"))
        self.assertEqual(await work(self.store, run, executor=Fine(), poll_seconds=0.01), "done")

    async def test_pause_by_hand_and_cancel(self):
        run = await self.start(concurrency=2)
        await self.store.set_status(run, "paused", "by hand")
        self.assertEqual(await work(self.store, run), "paused")
        self.assertEqual((await self.store.progress(run))["done"], 0)
        await self.store.set_status(run, "cancelled")
        self.assertEqual(await work(self.store, run), "done")
        self.assertEqual((await self.store.progress(run))["done"], 0)
        self.assertFalse(await self.store.set_status(run, "running"))

    async def test_a_lost_worker_cannot_overwrite_the_item_it_lost(self):
        run = await self.start(items=ITEMS[:1], concurrency=1, lease_seconds=0.05)
        _, item = await self.store.claim(run, "old")
        await asyncio.sleep(0.1)
        state, again = await self.store.claim(run, "new")
        self.assertEqual((state, again["attempts"]), ("item", 2))
        self.assertFalse(await self.store.complete(run, item["item_id"], "old", {"answer": "stale"}, 0.5))
        self.assertFalse(await self.store.heartbeat(run, item["item_id"], "old"))
        self.assertTrue(await self.store.complete(run, item["item_id"], "new", {"answer": "fresh"}, 0.1))
        row = (await self.store.list_items(run))[0]
        self.assertEqual((row["output"], row["cost_usd"]), ({"answer": "fresh"}, 0.1))

    async def test_a_long_item_keeps_its_lease(self):
        run = await self.start({"seconds": 0.4}, items=ITEMS[:2], concurrency=2, lease_seconds=0.15)
        await work(self.store, run, poll_seconds=0.01)
        self.assertTrue(all(i["attempts"] == 1 and i["state"] == "done" for i in await self.store.list_items(run)))

    async def test_unexpected_error_is_retried(self):
        run = await self.start(items=ITEMS[:1], concurrency=1)
        calls = []

        class Flaky:
            async def run(self, spec, item_id, attempt):
                calls.append(attempt)
                if attempt == 1:
                    raise RuntimeError("boom")
                return ItemResult({"answer": "yes"}, 0.0)

        await work(self.store, run, executor=Flaky(), poll_seconds=0.01)
        self.assertEqual(calls, [1, 2])

    async def test_a_second_run_of_the_same_version_reuses_finished_items(self):
        first = await self.start(items=ITEMS[:10], concurrency=5)
        await work(self.store, first)
        second = await self.start(items=ITEMS[:15], concurrency=5)
        p = await self.store.progress(second)
        self.assertEqual((p["reused"], p["pending"]), (10, 5))
        await work(self.store, second)
        p = await self.store.progress(second)
        self.assertEqual(p["done"], 15)
        self.assertAlmostEqual(p["spent"], 0.005)
        # A new version of the recipe starts from nothing.
        third = await self.start({"label": "b"}, items=ITEMS[:10], concurrency=5)
        self.assertEqual((await self.store.progress(third))["reused"], 0)


class ProcessesTest(JobsCase):
    """Separate worker processes, one of them killed part-way."""

    def spawn(self, run: str) -> subprocess.Popen:
        env = {**os.environ, "AMBIENT_JOBS_SCHEMA": self.schema, "DATABASE_URL": PG}
        return subprocess.Popen([sys.executable, "-m", "ambient.jobs", "work", run, "--tasks", "4"],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    async def test_killed_worker_items_are_finished_by_the_others_within_the_limit(self):
        run = await self.start({"seconds": 0.15}, items=ITEMS, concurrency=4, lease_seconds=1.0)
        procs = [self.spawn(run) for _ in range(3)]
        peak = 0
        killed = False
        try:
            for _ in range(600):
                p = await self.store.progress(run)
                peak = max(peak, p["running"])
                if not killed and p["done"] >= 6:
                    # Kill a process that is in the middle of an item.
                    busy = {i["worker"].split("-")[0] for i in await self.store.list_items(run)
                            if i["state"] == "running" and i["worker"]}
                    victim = next((x for x in procs if f"w{x.pid}" in busy), None)
                    if victim is not None:
                        victim.send_signal(signal.SIGKILL)
                        killed = True
                if p["status"] == "done":
                    break
                await asyncio.sleep(0.05)
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=10)
        p = await self.store.progress(run)
        self.assertTrue(killed)
        self.assertEqual((p["status"], p["done"], p["failed"]), ("done", len(ITEMS), 0))
        self.assertLessEqual(peak, 4)
        self.assertTrue(any(i["attempts"] == 2 for i in await self.store.list_items(run)))


class CheckOutputTest(unittest.TestCase):
    def test_required_keys(self):
        check_output({"answer": 1}, {"type": "object", "required": ["answer"]})
        with self.assertRaises(ItemError):
            check_output({}, {"type": "object", "required": ["answer"]})
        with self.assertRaises(ItemError):
            check_output("text", {"type": "object"})


if __name__ == "__main__":
    unittest.main()
