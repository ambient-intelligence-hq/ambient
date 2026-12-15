"""The /v1/jobs routes and the in-engine job service, against a real Postgres
when one is reachable (skipped otherwise). No model is called."""
from __future__ import annotations

import asyncio
import json
import os
import unittest
import uuid
from unittest import mock

import httpx
from fastapi import FastAPI

from ambient.config import settings
from ambient.jobs.engine import EngineExecutor
from ambient.jobs.store import JobStore
from ambient.jobs.worker import work
from ambient.server import pricing
from ambient.server.jobs import JobService
from ambient.server.routes import jobs as jobs_routes

PG = os.environ.get("TEST_DATABASE_URL") or settings.database_url
FAKE = {"executor": "fake", "fake": {"seconds": 0.02}}


class _Files:
    async def find_files(self, collection_id=None, limit=0, **_):
        return [{"video_id": f"vid_{i:02d}"} for i in range(12)] if collection_id == "col_1" else []


class _Index:
    async def get_collection(self, ref):
        return {"id": "col_1", "name": "demo"} if ref in ("col_1", "demo") else None


class ApiCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        try:
            import asyncpg
            self.admin = await asyncpg.connect(PG, timeout=2)
        except Exception as exc:
            self.skipTest(f"no Postgres: {exc}")
        self.schema = f"jobs_api_{uuid.uuid4().hex[:10]}"
        self.app = FastAPI()
        self.app.include_router(jobs_routes.router)
        self.app.state.store = _Files()
        self.app.state.index = _Index()
        self.svc = JobService(self.app, broker=None, store=JobStore(PG, schema=self.schema))
        self.app.state.jobs = self.svc
        with mock.patch.object(settings, "jobs_poll_seconds", 0.2):
            await self.svc.start()
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://t/v1/jobs",
                                      headers={"x-api-key": settings.api_key})

    async def asyncTearDown(self) -> None:
        await self.http.aclose()
        await self.svc.stop()
        await self.admin.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        await self.admin.close()

    async def wait(self, run_id: str, until=lambda r: r["status"] == "done", seconds: float = 15) -> dict:
        for _ in range(int(seconds / 0.1)):
            run = (await self.http.get(f"/runs/{run_id}")).json()
            if until(run):
                return run
            await asyncio.sleep(0.1)
        self.fail(f"run did not get there: {run}")


class RoutesTest(ApiCase):
    async def test_needs_the_full_key_and_is_closed_to_the_public_scope(self):
        self.assertEqual((await self.http.get("/runs", headers={"x-api-key": "wrong"})).status_code, 401)
        self.assertEqual((await self.http.get("/runs", headers={"x-ambient-scope": "public"})).status_code, 403)

    async def test_recipe_versions(self):
        r = await self.http.post("/recipes", json={"name": "r", "spec": FAKE})
        self.assertEqual((r.status_code, r.json()["version"]), (201, 1))
        self.assertEqual((await self.http.post("/recipes", json={"name": "r", "spec": FAKE})).json()["version"], 1)
        changed = {**FAKE, "fake": {"seconds": 0.02, "label": "b"}}
        self.assertEqual((await self.http.post("/recipes", json={"name": "r", "spec": changed})).json()["version"], 2)
        self.assertEqual((await self.http.get("/recipes/r", params={"version": 1})).json()["spec"]["fake"],
                         FAKE["fake"])
        self.assertEqual((await self.http.get("/recipes/nope")).status_code, 404)

    async def test_recipe_is_checked(self):
        for body in ({"name": "bad name", "spec": FAKE}, {"name": "r", "spec": {"executor": "shell"}},
                     {"name": "r", "spec": {"executor": "engine"}},
                     {"name": "r", "spec": {"prompt": "x", "mode": "slow"}}):
            self.assertEqual((await self.http.post("/recipes", json=body)).status_code, 400, body)

    async def test_sample_from_a_collection_is_fixed(self):
        r = await self.http.post("/samples", json={"name": "s", "collection_id": "demo", "count": 5, "seed": 3})
        self.assertEqual((r.status_code, r.json()["count"]), (201, 5))
        again = await self.http.post("/samples", json={"name": "s2", "collection_id": "demo", "count": 5, "seed": 3})
        self.assertEqual(again.json()["items"], r.json()["items"])
        clash = await self.http.post("/samples", json={"name": "s", "collection_id": "demo", "count": 6})
        self.assertEqual(clash.status_code, 409)
        self.assertEqual((await self.http.post("/samples", json={"name": "x", "collection_id": "nope"})).status_code, 404)
        self.assertEqual((await self.http.get("/samples/s")).json()["count"], 5)

    async def test_a_run_is_worked_by_the_engine_and_its_items_can_be_read(self):
        await self.http.post("/recipes", json={"name": "r", "spec": FAKE})
        r = await self.http.post("/runs", json={"recipe": "r", "collection_id": "col_1", "concurrency": 3})
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual((r.json()["total"], r.json()["warnings"]), (12, ["no budget_usd: this run has no spend limit"]))
        run = await self.wait(r.json()["id"])
        self.assertEqual((run["done"], run["failed"]), (12, 0))
        self.assertAlmostEqual(run["spent"], 0.012)
        page = (await self.http.get(f"/runs/{run['id']}/items", params={"limit": 5})).json()
        self.assertEqual((len(page["data"]), page["has_more"], page["last_position"]), (5, True, 4))
        rest = (await self.http.get(f"/runs/{run['id']}/items", params={"after": 4, "state": "done"})).json()
        self.assertEqual(len(rest["data"]), 7)
        self.assertEqual(rest["data"][0]["output"]["item"], "vid_05")
        self.assertIn(run["id"], [x["id"] for x in (await self.http.get("/runs")).json()["data"]])

    async def test_pause_resume_cancel(self):
        await self.http.post("/recipes", json={"name": "r", "spec": {**FAKE, "fake": {"seconds": 0.3}}})
        run = (await self.http.post("/runs", json={"recipe": "r", "collection_id": "col_1", "concurrency": 2})).json()
        paused = await self.http.post(f"/runs/{run['id']}/pause")
        self.assertEqual((paused.json()["status"], paused.json()["pause_reason"]), ("paused", "by_hand"))
        settled = await self.wait(run["id"], lambda r: r["running"] == 0)
        await asyncio.sleep(0.6)
        self.assertEqual((await self.http.get(f"/runs/{run['id']}")).json()["done"], settled["done"])
        self.assertEqual((await self.http.post(f"/runs/{run['id']}/resume")).json()["status"], "running")
        await self.wait(run["id"], lambda r: r["done"] > settled["done"])
        self.assertEqual((await self.http.post(f"/runs/{run['id']}/cancel")).json()["status"], "cancelled")
        self.assertEqual((await self.http.post(f"/runs/{run['id']}/resume")).status_code, 409)
        self.assertEqual((await self.http.post("/runs/run_nope/pause")).status_code, 404)

    async def test_budget_pause_then_resume_with_a_higher_budget(self):
        await self.http.post("/recipes", json={"name": "r", "spec": FAKE})
        run = (await self.http.post("/runs", json={"recipe": "r", "collection_id": "col_1", "concurrency": 2,
                                                   "budget_usd": 0.004})).json()
        held = await self.wait(run["id"], lambda r: r["status"] == "paused")
        self.assertEqual(held["pause_reason"], "budget")
        await self.http.post(f"/runs/{run['id']}/resume", json={"budget_usd": 1})
        self.assertEqual((await self.wait(run["id"]))["done"], 12)

    async def test_compare_two_versions(self):
        await self.http.post("/recipes", json={"name": "r", "spec": FAKE})
        a = (await self.http.post("/runs", json={"recipe": "r", "collection_id": "col_1"})).json()
        await self.http.post("/recipes", json={"name": "r", "spec": {**FAKE, "fake": {"seconds": 0.02, "label": "b"}}})
        b = (await self.http.post("/runs", json={"recipe": "r", "collection_id": "col_1"})).json()
        await self.wait(a["id"])
        await self.wait(b["id"])
        cmp = (await self.http.get(f"/runs/{a['id']}/compare/{b['id']}")).json()
        self.assertEqual((cmp["shared"], cmp["finished_in_both"], cmp["changed"]), (12, 12, 12))
        self.assertEqual((cmp["a"]["recipe_version"], cmp["b"]["recipe_version"]), (1, 2))

    async def test_a_run_that_calls_a_model_needs_a_budget_and_a_price(self):
        spec = {"executor": "engine", "prompt": "what happens?", "model": "nobody/unpriced-model"}
        await self.http.post("/recipes", json={"name": "e", "spec": spec})
        body = {"recipe": "e", "items": ["vid_x"]}
        self.assertIn("budget_usd is required", (await self.http.post("/runs", json=body)).text)
        r = await self.http.post("/runs", json={**body, "budget_usd": 1})
        self.assertEqual(r.status_code, 400)
        self.assertIn("has no price", r.text)
        self.assertEqual((await self.http.post("/runs", json={**body, "concurrency": 999, "budget_usd": 1})).status_code, 400)
        self.assertEqual((await self.http.post("/runs", json={"recipe": "e"})).status_code, 400)


class HoldTest(ApiCase):
    """The engine refusing runs (daily spend cap) pauses the job without using up attempts."""

    async def asyncSetUp(self) -> None:
        # The service's own loop stays off: the test drives the run itself.
        with mock.patch.object(settings, "jobs_worker", False):
            await super().asyncSetUp()

    async def test_spend_cap_holds_the_run_and_it_starts_again_when_runs_are_allowed(self):
        state = {"refuse": True, "sessions": 0}

        def engine(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/agents"):
                return httpx.Response(200, json={"id": "agt_1"})
            if path.endswith("/sessions"):
                if state["refuse"]:
                    return httpx.Response(429, json={"detail": {"error": {
                        "code": "daily_spend_cap_reached", "message": "cap reached"}}})
                state["sessions"] += 1
                return httpx.Response(201, json={"id": f"ses_{state['sessions']}"})
            if request.method == "POST":
                return httpx.Response(200, json={})
            return httpx.Response(200, json={"last_seq": 2, "data": [
                {"type": "agent.message", "content": [{"type": "text", "text": json.dumps({"answer": "yes"})}]},
                {"type": "session.status_idle", "stop_reason": "end_turn", "usage": {"cost": 0.01}}]})

        client = httpx.AsyncClient(transport=httpx.MockTransport(engine), base_url="http://engine/v1")
        store = self.svc.store
        spec = {"executor": "engine", "prompt": "q", "output_schema": {"type": "object", "required": ["answer"]}}
        version = await store.save_recipe("e", spec)
        run = await store.create_run("e", version, ["v1", "v2", "v3"], concurrency=2, budget_usd=1)
        self.assertEqual(await work(store, run, executor=EngineExecutor(client), poll_seconds=0.01), "paused")
        p = await store.progress(run)
        self.assertEqual((p["status"], p["pause_reason"], p["pending"], p["failed"]), ("paused", "spend_cap", 3, 0))
        self.assertTrue(all(i["attempts"] == 0 for i in await store.list_items(run)))

        state["refuse"] = False
        # No Redis here, so the engine reports runs as allowed: the service resumes the run.
        with mock.patch.object(JobService, "_work", lambda self, r: asyncio.sleep(0)):
            await self.svc.tick()
        self.assertEqual((await store.get_run(run))["status"], "running")
        self.assertEqual(await work(store, run, executor=EngineExecutor(client), poll_seconds=0.01), "done")
        p = await store.progress(run)
        self.assertEqual(p["done"], 3)
        self.assertAlmostEqual(p["spent"], 0.03)
        self.assertEqual((await store.list_items(run))[0]["output"]["answer"], "yes")
        await client.aclose()


class ReservedSlotsTest(unittest.IsolatedAsyncioTestCase):
    async def test_jobs_leave_run_slots_free_for_people(self):
        svc = JobService(app=None, broker=None, store=object())
        with mock.patch("ambient.server.jobs.concurrency.running", mock.AsyncMock(return_value=3)):
            with mock.patch.object(settings, "max_concurrent_runs", 0):
                self.assertTrue(await svc.may_claim())
            with mock.patch.object(settings, "max_concurrent_runs", 4), \
                    mock.patch.object(settings, "jobs_reserved_run_slots", 1):
                self.assertFalse(await svc.may_claim())
            with mock.patch.object(settings, "max_concurrent_runs", 5), \
                    mock.patch.object(settings, "jobs_reserved_run_slots", 1):
                self.assertTrue(await svc.may_claim())


class ModelPricesTest(unittest.TestCase):
    def tearDown(self) -> None:
        pricing._overrides.cache_clear()

    def test_a_price_given_in_settings_is_used_for_a_model_the_catalogue_lacks(self):
        usage = {"input_tokens": 1_000_000, "output_tokens": 500_000}
        self.assertEqual(pricing.estimate_cost("nobody/unpriced-model", usage), 0.0)
        self.assertFalse(pricing.is_priced("nobody/unpriced-model"))
        pricing._overrides.cache_clear()
        prices = json.dumps({"nobody/unpriced-model": {"input_per_mtok": 0.4, "output_per_mtok": 1.2}})
        with mock.patch.object(settings, "model_prices", prices):
            self.assertAlmostEqual(pricing.estimate_cost("nobody/unpriced-model", usage), 1.0)
            self.assertTrue(pricing.is_priced("nobody/unpriced-model"))


if __name__ == "__main__":
    unittest.main()


class ManifestRoutesTest(ApiCase):
    def files(self) -> dict:
        from pathlib import Path

        from ambient.jobs.manifest import read_folder
        return read_folder(Path(__file__).parent / "fixtures" / "manifests" / "ego-coach")

    async def test_a_manifest_is_checked_when_saved(self):
        files = self.files()
        r = await self.http.post("/recipes", json={"name": "ego-coach", "spec": {"executor": "manifest",
                                                                               "manifest": files}})
        self.assertEqual(r.status_code, 201, r.text)
        spec = r.json()["spec"]
        self.assertEqual([s["id"] for s in spec["steps"]][:2], ["see", "check"])
        self.assertEqual(len(spec["manifest_hash"]), 64)
        broken = {**files, "prompts/follow.md": "Was {status.status} right? See {see.line}."}
        r = await self.http.post("/recipes", json={"name": "ego-coach", "spec": {"executor": "manifest",
                                                                               "manifest": broken}})
        self.assertEqual(r.status_code, 400)
        problems = r.json()["detail"]["error"]["details"]["problems"]
        self.assertEqual(problems[0]["where"], "steps.follow.prompt")
        r = await self.http.post("/recipes", json={"name": "x", "spec": {"executor": "manifest"}})
        self.assertEqual(r.status_code, 400)

    async def test_starting_needs_a_budget_and_priced_models(self):
        await self.http.post("/recipes", json={"name": "ego-coach", "spec": {"executor": "manifest",
                                                                           "manifest": self.files()}})
        r = await self.http.post("/runs", json={"recipe": "ego-coach", "items": ["v1"]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("budget_usd", r.text)
        r = await self.http.post("/runs", json={"recipe": "ego-coach", "items": ["v1"], "budget_usd": 1})
        self.assertEqual(r.status_code, 400)
        self.assertIn("no price for", r.text)
        with mock.patch.object(pricing, "is_priced", lambda m: True):
            r = await self.http.post("/runs", json={"recipe": "ego-coach", "items": ["v1"], "budget_usd": 1,
                                                    "concurrency": 1})
        self.assertEqual(r.status_code, 201, r.text)

    async def test_steps_rows_and_retry_of_a_manifest_run(self):
        files = self.files()
        spec = (await self.http.post("/recipes", json={"name": "ego-coach", "spec": {
            "executor": "manifest", "manifest": files}})).json()["spec"]
        store = self.svc.store
        self.svc._loop_task.cancel()              # nothing runs it: its rows are written by hand below
        run_id = await store.create_run("ego-coach", 1, ["v1", "v2"], concurrency=1, kind="trial")
        see = next(st for st in spec["steps"] if st["id"] == "see")
        await store.put_step_rows([
            {"step_hash": see["hash"], "row_id": "r1", "video_id": "v1", "step": "see", "manifest": "ego-coach",
             "state": "ok", "output": {"line": "hands"}, "cost_usd": 0.01, "start": 12.0, "end": 12.0},
            {"step_hash": see["hash"], "row_id": "r2", "video_id": "v2", "step": "see", "manifest": "ego-coach",
             "state": "failed", "error_kind": "server", "error": "502", "start": 3.5, "end": 4.0},
            {"step_hash": see["hash"], "row_id": "r3", "video_id": "v9", "step": "see", "manifest": "ego-coach",
             "state": "ok", "output": {"line": "elsewhere"}},     # not one of this run's videos
        ])
        steps = (await self.http.get(f"/runs/{run_id}/steps")).json()
        first = steps["data"][0]
        self.assertEqual((first["id"], first["ok"], first["failed"]), ("see", 1, 1))
        self.assertAlmostEqual(first["cost_usd"], 0.01)
        rows = (await self.http.get(f"/runs/{run_id}/rows", params={"step": "see"})).json()["data"]
        # A point in time gets the window the step looked at (see: 8 s before); a span stays as it is.
        self.assertEqual([r["moment_id"] for r in rows], ["v1@4-12", "v2@3.5-4"])
        failed = (await self.http.get(f"/runs/{run_id}/rows", params={"step": "see", "state": "failed"})).json()
        self.assertEqual([r["error"] for r in failed["data"]], ["502"])
        self.assertEqual((await self.http.get(f"/runs/{run_id}/rows", params={"step": "nope"})).status_code, 400)
        # Retry: only failed videos, as a new run of the same version and kind.
        self.assertEqual((await self.http.post(f"/runs/{run_id}/retry")).status_code, 409)
        async with store._pool.acquire() as conn:
            await conn.execute("UPDATE job_items SET state='failed' WHERE run_id=$1 AND item_id='v2'", run_id)
            await conn.execute("UPDATE job_items SET state='done' WHERE run_id=$1 AND item_id='v1'", run_id)
        r = await self.http.post(f"/runs/{run_id}/retry", json={"budget_usd": 0.5})
        self.assertEqual(r.status_code, 201, r.text)
        new = r.json()
        self.assertEqual((new["total"], new["kind"], new["budget_usd"]), (1, "trial", 0.5))
        self.assertEqual([i["item_id"] for i in await store.list_items(new["id"])], ["v2"])

    async def test_the_reference_is_served_and_problems_point_into_it(self):
        topics = (await self.http.get("/docs")).json()["data"]
        self.assertIn("sources", [t["topic"] for t in topics])
        doc = (await self.http.get("/docs/sources")).json()
        self.assertEqual((doc["type"], doc["topic"]), ("job_doc", "sources"))
        self.assertIn("windows: <seconds>", doc["text"])
        missing = await self.http.get("/docs/nope")
        self.assertEqual(missing.status_code, 404)
        self.assertIn("model_steps", missing.json()["detail"]["error"]["message"])

        files = self.files()
        files["manifest.yaml"] = files["manifest.yaml"].replace("layer: decisions", "layer: decisions\n  video: true")
        bad = await self.http.post("/recipes", json={"name": "ego-coach", "spec": {
            "executor": "manifest", "manifest": files}})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json()["detail"]["error"]["details"]["problems"], [
            {"where": "source", "problem": "give exactly one of: layer, video, windows", "docs": "sources"}])

        # An agent step's model needs a price too, and the refusal says who sets it.
        from ambient.jobs.manifest.docs import EXAMPLES as EX
        agent_files = dict(EX["agent-record"]["files"])
        agent_files["manifest.yaml"] = agent_files["manifest.yaml"].replace(
            "    uses: agent\n", "    uses: agent\n    model: nobody/unpriced-model\n")
        ok = await self.http.post("/recipes", json={"name": "agent-record", "spec": {
            "executor": "manifest", "manifest": agent_files}})
        self.assertEqual(ok.json()["spec"]["steps"][0]["call"]["max_turns"], 20)
        body = {"recipe": "agent-record", "items": ["v1"]}
        self.assertIn("budget_usd is required", (await self.http.post("/runs", json=body)).text)
        refused = await self.http.post("/runs", json={**body, "budget_usd": 1})
        self.assertEqual(refused.status_code, 400)
        self.assertIn("no price for nobody/unpriced-model", refused.text)
        self.assertIn("the operator's to set: MODEL_PRICES", refused.text)

        # A manifest that starts from the video saves, and says what its source is.
        from ambient.jobs.manifest.docs import EXAMPLES
        saved = await self.http.post("/recipes", json={"name": "window-records", "spec": {
            "executor": "manifest", "manifest": EXAMPLES["window-records"]["files"]}})
        self.assertEqual(saved.status_code, 201)
        self.assertEqual(saved.json()["spec"]["source"], {"windows": 30.0})

    async def test_calls_preview_try_and_models(self):
        from ambient.jobs.manifest_run import ManifestExecutor
        from tests.test_manifest_runs import Fakes

        fakes = Fakes()
        fakes.rows = self.svc.store                 # the real tables, fake model and video
        fakes.bad.add("follow")
        self.svc._manifests = ManifestExecutor(fakes.services())
        self.svc._loop_task.cancel()
        files = self.files()
        saved = (await self.http.post("/recipes", json={"name": "ego-coach", "spec": {
            "executor": "manifest", "manifest": files}})).json()
        # Saving says what each model step's call will use, defaults filled in.
        see = next(st for st in saved["spec"]["steps"] if st["id"] == "see")
        self.assertEqual((see["call"]["max_tokens"], see["call"]["thinking"], see["call"]["repair"]), (4000, True, False))
        run_id = await self.svc.store.create_run("ego-coach", 1, ["v1"], concurrency=1, kind="trial")
        with self.assertRaises(Exception):
            await self.svc._manifests.run({**saved["spec"], "_run_kind": "trial"}, "v1", 1)

        # A row lists the calls behind it, in short; the whole record is one call away.
        rows = (await self.http.get(f"/runs/{run_id}/rows", params={"step": "follow"})).json()["data"]
        self.assertEqual((rows[0]["state"], rows[0]["error_kind"]), ("failed", "bad_answer"))
        brief = rows[0]["calls"][0]
        self.assertEqual((brief["finish_reason"], brief["tokens_out"], brief["max_tokens"], brief["answer_chars"]),
                         ("stop", 7, 4000, 18))
        self.assertEqual([c["ok"] for c in brief["checks"]], [True, False])
        call = (await self.http.get(f"/calls/{brief['call_id']}")).json()
        self.assertEqual(call["response"]["answer"]["text"], '{"nonsense": true}')
        self.assertTrue(call["request"]["prompt"]["text"].startswith("Without looking ahead"))
        self.assertEqual((await self.http.get("/calls/call_nope")).status_code, 404)

        # Preview: what a step would send, with no call.
        fakes.calls.clear()
        r = await self.http.post("/manifests/probe", json={"recipe": "ego-coach", "video_id": "v1", "step": "check"})
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()
        self.assertEqual((out["called"], out["rows_selected"], fakes.calls), (False, 4, {}))
        self.assertIn("prompt", out["request"])
        # Try: unsaved files, one call, nothing kept.
        fakes.bad.clear()
        before = await self.svc.store.step_row_counts([st["hash"] for st in saved["spec"]["steps"]])
        edited = {**files, "prompts/follow.md": files["prompts/follow.md"] + "\nBe brief."}
        r = await self.http.post("/manifests/probe", json={"manifest": edited, "video_id": "v1", "step": "follow",
                                                           "call": True})
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()
        self.assertEqual((out["called"], out["rows"][0]["state"], len(out["calls"]), fakes.calls), (True, "ok", 1, {"follow": 1}))
        self.assertIn("Be brief.", out["calls"][0]["request"]["prompt"]["text"])
        self.assertEqual(await self.svc.store.step_row_counts([st["hash"] for st in saved["spec"]["steps"]]), before)
        # Problems are said the same way as when saving.
        r = await self.http.post("/manifests/probe", json={"manifest": edited, "video_id": "v1", "step": "nope"})
        self.assertEqual(r.status_code, 400)
        r = await self.http.post("/manifests/probe", json={"recipe": "ego-coach", "video_id": "nope", "step": "see"})
        self.assertEqual(r.status_code, 404)

        models = (await self.http.get("/models", params={"model": "some/model"})).json()["data"]
        self.assertEqual(models[0]["model"], "some/model")
        self.assertGreaterEqual(models[0]["request"]["images"], 1)

    async def test_call_records_are_pruned_after_their_keep_time(self):
        store = self.svc.store
        await store.put_calls([{"call_id": "call_old", "step_hash": "h", "step": "see", "manifest": "m",
                                "video_id": "v1", "row_ids": ["r1"], "request": {}, "response": {}},
                               {"call_id": "call_new", "step_hash": "h", "step": "see", "manifest": "m",
                                "video_id": "v1", "row_ids": ["r1"], "request": {}, "response": {}}])
        async with store._pool.acquire() as conn:
            await conn.execute("UPDATE job_calls SET created_at = now() - interval '40 days' WHERE call_id='call_old'")
        self.assertEqual(await store.prune_calls(0), 0)          # 0 keeps them for good
        self.assertEqual(await store.prune_calls(30), 1)
        self.assertEqual(set(await store.get_calls(["call_old", "call_new"])), {"call_new"})
