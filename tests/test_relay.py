"""Model calls through a user's relay (ambient/server/relay.py).

The queue tests use a real Redis (REDIS_URL, database 15), skipped when none is
reachable: blocking list pops are the whole mechanism. A fake relay answers from
a script. No model is called and no network is used.
"""
from __future__ import annotations

import asyncio
import json
import os
import unittest
import uuid
from types import SimpleNamespace
from typing import Any
from unittest import mock

import httpx
from fastapi import FastAPI

from ambient.config import settings
from ambient.jobs.executors import ItemError
from ambient.jobs.manifest_run import ManifestExecutor, ModelCallError
from ambient.server import llm_client, relay, spend
from ambient.server.routes import relay as relay_routes
from tests.test_manifest_runs import Fakes


def _answer(content: str = '{"line": "ok"}', cost: float = 0.0012) -> dict[str, Any]:
    return {"id": "gen-1", "model": "some/model",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content, "reasoning": "looked"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 9, "cost": cost}}


class RedisCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        import redis.asyncio as aioredis

        base = (os.environ.get("REDIS_URL") or settings.redis_url).rsplit("/", 1)
        url = (base[0] if base[-1].isdigit() else "/".join(base)) + "/15"
        self.redis = aioredis.from_url(url, decode_responses=True, socket_connect_timeout=1, socket_timeout=30)
        try:
            await self.redis.ping()
        except Exception as exc:  # noqa: BLE001
            await self.redis.aclose()
            self.skipTest(f"Redis not reachable: {exc}")
        self.broker = SimpleNamespace(redis=self.redis)
        self.rid = f"test-{uuid.uuid4().hex[:10]}"
        self.tasks: list[asyncio.Task] = []

    async def asyncTearDown(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        keys = [k async for k in self.redis.scan_iter(f"relay:{self.rid}*")]
        keys += [k async for k in self.redis.scan_iter("relay:req:*")]
        if keys:
            await self.redis.delete(*keys)
        await self.redis.aclose()

    def fake_relay(self, reply, relay_id: str | None = None) -> list[dict]:
        """A relay that answers every request with `reply(request)`. Returns the
        list of requests it got."""
        got: list[dict] = []
        rid = relay_id or self.rid

        async def loop() -> None:
            while True:
                req = await relay.next_request(self.broker, rid, wait=2)
                if req is None:
                    continue
                got.append(req)
                await relay.answer(self.broker, rid, req["id"], reply(req))

        self.tasks.append(asyncio.create_task(loop()))
        return got

    async def connect(self, relay_id: str | None = None, **info) -> None:
        await relay.hello(self.broker, relay_id or self.rid, info)


class QueueTest(RedisCase):
    async def test_a_request_reaches_the_relay_and_its_answer_comes_back(self):
        await self.connect(provider_base_url="https://openrouter.ai/api/v1")
        got = self.fake_relay(lambda req: {"status": 200, "body": _answer()})
        out = await relay.call(self.broker, self.rid, {"model": "m", "messages": []}, timeout=5)
        self.assertEqual(out["status"], 200)
        self.assertEqual(out["body"]["usage"]["cost"], 0.0012)
        self.assertEqual(got[0]["path"], "/chat/completions")
        self.assertEqual(got[0]["body"], {"model": "m", "messages": []})
        # Nothing is left behind once the call is done.
        self.assertEqual(await self.redis.llen(f"relay:{self.rid}:pending"), 0)
        self.assertFalse(await self.redis.exists(f"relay:req:{got[0]['id']}"))

    async def test_no_relay_no_call(self):
        with self.assertRaises(relay.NeedsRelay):
            await relay.call(self.broker, self.rid, {"model": "m"}, timeout=5)
        self.assertEqual(await self.redis.llen(f"relay:{self.rid}:pending"), 0)

    async def test_an_unanswered_request_times_out_and_leaves_the_queue(self):
        await self.connect()
        with self.assertRaises(relay.RelayTimeout):
            await relay.call(self.broker, self.rid, {"model": "m"}, timeout=1)
        self.assertEqual(await self.redis.llen(f"relay:{self.rid}:pending"), 0)
        self.assertEqual([k async for k in self.redis.scan_iter("relay:req:*")], [])

    async def test_a_relay_that_goes_away_is_noticed_before_the_timeout(self):
        await self.connect()
        call = asyncio.create_task(relay.call(self.broker, self.rid, {"model": "m"}, timeout=60))
        await asyncio.sleep(0.2)
        await self.redis.delete(f"relay:{self.rid}:seen")     # as if its last word was 40 s ago
        with self.assertRaises(relay.NeedsRelay):
            await asyncio.wait_for(call, 10)

    async def test_a_refusal_carries_the_relays_reason(self):
        await self.connect()
        self.fake_relay(lambda req: {"refused": "spend cap reached ($0.50 of $0.50)"})
        with self.assertRaises(relay.RelayRefused) as ctx:
            await relay.call(self.broker, self.rid, {"model": "m"}, timeout=5)
        self.assertIn("spend cap", str(ctx.exception))

    async def test_one_relay_never_takes_or_answers_anothers_requests(self):
        other = f"{self.rid}-b"
        await self.connect()
        await self.connect(other)
        call = asyncio.create_task(relay.call(self.broker, self.rid, {"model": "mine"}, timeout=5))
        await asyncio.sleep(0.2)
        self.assertIsNone(await relay.next_request(self.broker, other, wait=1))
        req_id = (await self.redis.lrange(f"relay:{self.rid}:pending", 0, -1))[0]
        with self.assertRaises(relay.RelayGone):
            await relay.answer(self.broker, other, req_id, {"status": 200, "body": _answer("forged")})
        req = await relay.next_request(self.broker, self.rid, wait=1)
        await relay.answer(self.broker, self.rid, req["id"], {"status": 200, "body": _answer("real")})
        self.assertEqual((await call)["body"]["choices"][0]["message"]["content"], "real")
        # A second answer to the same request is refused.
        with self.assertRaises(relay.RelayGone):
            await relay.answer(self.broker, self.rid, req["id"], {"status": 200, "body": _answer("again")})
        keys = [k async for k in self.redis.scan_iter(f"relay:{other}*")]
        await self.redis.delete(*keys)

    async def test_what_a_relay_reports_keeps_known_fields_only(self):
        details = await relay.hello(self.broker, self.rid, {
            "provider_base_url": "https://openrouter.ai/api/v1", "spend_cap_usd": 0.5, "models": ["a/b"],
            "api_key": "sk-should-never-be-kept", "authorization": "Bearer x"})
        self.assertNotIn("api_key", details)
        stored = await self.redis.get(f"relay:{self.rid}:info")
        self.assertNotIn("sk-should-never-be-kept", stored)
        self.assertNotIn("Bearer", stored)
        for bad in ({"provider_base_url": "https://user:pw@host/v1"}, {"provider_base_url": "ftp://host"},
                    {"models": "a"}, {"spend_cap_usd": "lots"}):
            with self.assertRaises(ValueError, msg=bad):
                relay.clean_info(bad)
        st = await relay.status(self.broker, self.rid)
        self.assertTrue(st["connected"])
        self.assertEqual(st["info"]["spend_cap_usd"], 0.5)

    def test_relay_ids_are_checked(self):
        for bad in ("", "has space", "-starts", "a" * 129, None, 7, "a/b"):
            with self.assertRaises(ValueError, msg=bad):
                relay.check_relay_id(bad)
        self.assertEqual(relay.check_relay_id("7a380702-3b22-4a81-9841-9e10731d977d"),
                         "7a380702-3b22-4a81-9841-9e10731d977d")


class ClientTest(RedisCase):
    async def collect(self, **kw) -> list[dict]:
        chunks = []
        async for c in llm_client.stream_chat_completion(relay=relay.Channel(self.broker, self.rid), **kw):
            chunks.append(c)
        return chunks

    async def test_a_relayed_call_is_shaped_for_the_relays_provider_and_carries_no_key(self):
        await self.connect(provider_base_url="https://openrouter.ai/api/v1")
        got = self.fake_relay(lambda req: {"status": 200, "body": _answer()})
        with mock.patch.object(settings, "llm_api_key", "sk-server-key"), \
                mock.patch.object(settings, "agent_api_key", "sk-server-agent-key"):
            chunks = await self.collect(model="qwen/qwen3-vl", messages=[{"role": "user", "content": "hi"}],
                                        tools=[], max_tokens=500, timeout=5)
        body = got[0]["body"]
        self.assertFalse(body["stream"])
        self.assertNotIn("stream_options", body)
        self.assertEqual(body["usage"], {"include": True})        # OpenRouter reports cost with it
        self.assertNotIn("sk-server", json.dumps(got[0]))         # the server's key never travels
        msg, finish, _tools, reasoning, usage = llm_client.assemble_assistant_message(chunks)
        self.assertEqual((finish, reasoning, usage["cost"]), ("stop", "looked", 0.0012))
        self.assertEqual(msg["content"][0]["text"], '{"line": "ok"}')

    async def test_tool_calls_in_a_whole_answer_become_tool_uses(self):
        await self.connect(provider_base_url="https://openrouter.ai/api/v1")
        answer = _answer(content=None)
        answer["choices"][0]["finish_reason"] = "tool_calls"
        answer["choices"][0]["message"]["tool_calls"] = [
            {"id": "call_1", "type": "function",
             "function": {"name": "focus_clip", "arguments": '{"start_time": 3, "end_time": 9}'}}]
        self.fake_relay(lambda req: {"status": 200, "body": answer})
        chunks = await self.collect(model="m", messages=[], tools=[{"type": "function"}], timeout=5)
        _msg, finish, tool_uses, _r, _u = llm_client.assemble_assistant_message(chunks)
        self.assertEqual(finish, "tool_calls")
        self.assertEqual(tool_uses[0]["input"], {"start_time": 3, "end_time": 9})

    async def test_a_busy_provider_is_asked_again_and_a_bad_request_is_not(self):
        await self.connect(provider_base_url="https://openrouter.ai/api/v1")
        replies = iter([{"status": 503, "body": {"error": "busy"}}, {"status": 200, "body": _answer()}])
        got = self.fake_relay(lambda req: next(replies))
        with mock.patch.object(llm_client, "_RETRY_DELAYS", (0.0, 0.0)):
            await self.collect(model="m", messages=[], tools=[], timeout=5)
        self.assertEqual(len(got), 2)
        self.fake_relay(lambda req: {"status": 400, "body": {"error": {"message": "bad"}}}, relay_id=f"{self.rid}-x")
        await self.connect(f"{self.rid}-x", provider_base_url="https://openrouter.ai/api/v1")
        with self.assertRaises(RuntimeError) as ctx:
            async for _ in llm_client.stream_chat_completion(relay=relay.Channel(self.broker, f"{self.rid}-x"),
                                                             model="m", messages=[], tools=[], timeout=5):
                pass
        self.assertIn("HTTP 400 from openrouter.ai (through the relay)", str(ctx.exception))
        await self.redis.delete(*[k async for k in self.redis.scan_iter(f"relay:{self.rid}-x*")])


class ModelServiceTest(RedisCase):
    def services(self):
        from ambient.jobs.manifest_services import build_services
        return build_services(None, None, self.broker, None)

    async def test_relayed_calls_skip_the_daily_cap_and_are_not_added_to_todays_spend(self):
        await self.connect(provider_base_url="https://openrouter.ai/api/v1")
        self.fake_relay(lambda req: {"status": 200, "body": _answer(cost=0.004)})
        tag = uuid.uuid4().hex[:8]
        with mock.patch.object(spend, "_spend_key", lambda: f"test:{tag}:spend"), \
                mock.patch.object(spend, "PAUSE_KEY", f"test:{tag}:pause"), \
                mock.patch.object(settings, "daily_spend_cap_usd", 0.001):
            await self.redis.set(f"test:{tag}:spend", "5")          # far over the cap
            answer = await self.services().model("some/model", "Describe", [], {"type": "object"},
                                                 {"relay_id": self.rid})
            self.assertEqual(answer.output, {"line": "ok"})
            self.assertAlmostEqual(answer.cost_usd, 0.004)           # the provider's own figure
            self.assertEqual(await self.redis.get(f"test:{tag}:spend"), "5")
            # The pause switch still stops it.
            await self.redis.set(f"test:{tag}:pause", json.dumps({"reason": "by an admin"}))
            with self.assertRaises(ModelCallError) as ctx:
                await self.services().model("some/model", "Describe", [], {}, {"relay_id": self.rid})
            self.assertEqual(ctx.exception.kind, "engine_paused")
        await self.redis.delete(f"test:{tag}:spend", f"test:{tag}:pause")

    async def test_relay_failures_become_kinds_the_run_knows(self):
        svc = self.services()
        with self.assertRaises(ModelCallError) as ctx:
            await svc.model("m", "x", [], {}, {"relay_id": self.rid})
        self.assertEqual(ctx.exception.kind, "needs_relay")
        await self.connect(provider_base_url="https://openrouter.ai/api/v1")
        self.fake_relay(lambda req: {"refused": "model 'm' is not in this relay's allowed models"})
        with self.assertRaises(ModelCallError) as ctx:
            await svc.model("m", "x", [], {}, {"relay_id": self.rid})
        self.assertEqual(ctx.exception.kind, "relay_refused")
        self.assertIn("allowed models", str(ctx.exception))


class ExecutorTest(unittest.IsolatedAsyncioTestCase):
    """The manifest executor with fake services: no Redis needed."""

    def spec(self, f: Fakes, relay_id="me") -> dict:
        return {**f.spec(), "_relay_id": relay_id}

    async def test_no_relay_holds_the_video_before_anything_runs(self):
        f = Fakes()
        services = f.services()

        async def gone(relay_id):
            return None
        services.relay = gone
        with self.assertRaises(ItemError) as ctx:
            await ManifestExecutor(services).run(self.spec(f), "v1", 1)
        self.assertEqual(ctx.exception.kind, "needs_relay")
        self.assertEqual(f.calls, {})
        self.assertEqual(f.rows.rows, {})

    async def test_model_calls_carry_the_relay_and_frames_fit_its_provider(self):
        f = Fakes()
        services = f.services()
        fitted: list[str | None] = []

        async def here(relay_id):
            return {"provider_base_url": "https://openrouter.ai/api/v1"}

        def fit(model_id, frames, base_url=None):
            fitted.append(base_url)
            return frames
        services.relay, services.fit = here, fit
        await ManifestExecutor(services).run(self.spec(f), "v1", 1)
        self.assertTrue(all(o.get("relay_id") == "me" for o in f.options.values()), f.options)
        self.assertEqual(set(fitted), {"https://openrouter.ai/api/v1"})

    async def test_a_relay_that_leaves_mid_run_holds_the_video(self):
        f = Fakes()
        f.fail["check"] = "needs_relay"
        services = f.services()

        async def here(relay_id):
            return {}
        services.relay = here
        with self.assertRaises(ItemError) as ctx:
            await ManifestExecutor(services).run(self.spec(f), "v1", 1)
        self.assertEqual(ctx.exception.kind, "needs_relay")

    async def test_a_run_without_a_relay_passes_none(self):
        f = Fakes()
        await ManifestExecutor(f.services()).run(f.spec(), "v1", 1)
        self.assertTrue(all("relay_id" not in o for o in f.options.values()))


class RoutesTest(RedisCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        app = FastAPI()
        app.include_router(relay_routes.router)
        app.state.broker = self.broker
        self.patch = mock.patch.object(settings, "api_key", "k")
        self.patch.start()
        self.base = f"/v1/relay/{self.rid}"
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                                      headers={"x-api-key": "k"})

    async def asyncTearDown(self) -> None:
        await self.http.aclose()
        self.patch.stop()
        await super().asyncTearDown()

    async def test_hello_next_answer_and_status(self):
        r = await self.http.post(f"{self.base}/hello", json={"provider_base_url": "https://openrouter.ai/api/v1",
                                                 "api_key": "sk-x"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("api_key", r.json()["info"])
        self.assertEqual((await self.http.post(f"{self.base}/next", json={"wait": 1})).status_code, 204)
        call = asyncio.create_task(relay.call(self.broker, self.rid, {"model": "m"}, timeout=10))
        nxt = await self.http.post(f"{self.base}/next", json={"wait": 5})
        self.assertEqual(nxt.status_code, 200)
        req = nxt.json()
        self.assertEqual((req["path"], req["body"]), ("/chat/completions", {"model": "m"}))
        ok = await self.http.post(f"{self.base}/answer", json={"id": req["id"], "status": 200, "body": _answer()})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual((await call)["status"], 200)
        self.assertEqual((await self.http.post(f"{self.base}/answer", json={"id": req["id"], "status": 200})).status_code, 404)
        st = (await self.http.get(self.base)).json()
        self.assertEqual((st["connected"], st["waiting"]), (True, 0))

    async def test_needs_the_full_key_and_is_closed_to_the_public_scope(self):
        self.assertEqual((await self.http.get(self.base, headers={"x-api-key": "wrong"})).status_code, 401)
        self.assertEqual((await self.http.get(self.base, headers={"x-ambient-scope": "public"})).status_code, 403)
        self.assertEqual((await self.http.post(f"{self.base}/next", headers={"x-ambient-scope": "public"})).status_code, 403)

    async def test_bad_input_is_refused(self):
        self.assertEqual((await self.http.get("/v1/relay/has%20space")).status_code, 400)
        self.assertEqual((await self.http.post(f"{self.base}/hello", json={"provider_base_url": "ftp://x"})).status_code, 400)
        self.assertEqual((await self.http.post(f"{self.base}/answer", json={"id": "rreq_nope", "status": 200})).status_code, 404)


if __name__ == "__main__":
    unittest.main()


from tests.test_jobs_api import ApiCase  # noqa: E402


class RunTest(ApiCase):
    """Runs on a relay, through the job routes and the jobs worker (Postgres and Redis)."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        import redis.asyncio as aioredis

        base = (os.environ.get("REDIS_URL") or settings.redis_url).rsplit("/", 1)
        url = (base[0] if base[-1].isdigit() else "/".join(base)) + "/15"
        self.redis = aioredis.from_url(url, decode_responses=True, socket_connect_timeout=1, socket_timeout=30)
        try:
            await self.redis.ping()
        except Exception as exc:  # noqa: BLE001
            await self.redis.aclose()
            self.skipTest(f"Redis not reachable: {exc}")
        self.broker = SimpleNamespace(redis=self.redis)
        self.svc.broker = self.broker
        self.app.state.broker = self.broker
        self.rid = f"test-{uuid.uuid4().hex[:10]}"

    async def asyncTearDown(self) -> None:
        await super().asyncTearDown()
        if hasattr(self, "redis"):
            keys = [k async for k in self.redis.scan_iter(f"relay:{self.rid}*")]
            if keys:
                await self.redis.delete(*keys)
            await self.redis.aclose()

    async def save(self, name: str) -> None:
        from ambient.jobs.manifest.docs import EXAMPLES
        r = await self.http.post("/recipes", json={"name": name, "spec": {
            "executor": "manifest", "manifest": EXAMPLES[name]["files"]}})
        self.assertEqual(r.status_code, 201, r.text)

    async def test_a_relayed_run_waits_for_its_relay_and_starts_when_it_connects(self):
        await self.save("video-record")
        with mock.patch.object(settings, "model_prices", ""):
            r = await self.http.post("/runs", json={"recipe": "video-record", "items": ["vid_x"], "budget_usd": 0.1,
                                                    "relay_id": self.rid, "max_attempts": 1})
        self.assertEqual(r.status_code, 201, r.text)
        run = r.json()
        self.assertEqual(run["relay_id"], self.rid)
        self.assertTrue(any("no relay is connected" in w for w in run["warnings"]), run["warnings"])
        held = await self.wait(run["id"], lambda x: x["status"] == "paused")
        self.assertEqual(held["pause_reason"], "needs_relay")
        await relay.hello(self.broker, self.rid, {"provider_base_url": "https://openrouter.ai/api/v1"})
        # Back to work by itself; the fake index has no such video, so it ends there.
        await self.wait(run["id"], lambda x: x["status"] != "paused")
        # A retry of it stays on the same relay.
        done = await self.wait(run["id"])
        if done["failed"]:
            again = (await self.http.post(f"/runs/{run['id']}/retry")).json()
            self.assertEqual(again["relay_id"], self.rid)

    async def test_what_a_relayed_run_may_be(self):
        await self.save("agent-record")
        r = await self.http.post("/runs", json={"recipe": "agent-record", "items": ["v"], "budget_usd": 0.1,
                                                "relay_id": self.rid})
        self.assertEqual(r.status_code, 400)
        self.assertIn("agent steps cannot run through a relay yet", r.text)
        await self.save("video-record")
        r = await self.http.post("/runs", json={"recipe": "video-record", "items": ["v"], "relay_id": self.rid})
        self.assertEqual(r.status_code, 400)                      # a budget is still required
        r = await self.http.post("/runs", json={"recipe": "video-record", "items": ["v"], "budget_usd": 0.1,
                                                "relay_id": "has space"})
        self.assertEqual(r.status_code, 400)
        # Unpriced models: refused on the server's key, a warning on the user's.
        with mock.patch.object(settings, "model_prices", ""):
            direct = await self.http.post("/runs", json={"recipe": "video-record", "items": ["v"], "budget_usd": 0.1})
            relayed = await self.http.post("/runs", json={"recipe": "video-record", "items": ["v"], "budget_usd": 0.1,
                                                          "relay_id": self.rid})
        self.assertEqual(direct.status_code, 400)
        self.assertEqual(relayed.status_code, 201, relayed.text)
        self.assertTrue(any("budget counts the cost the provider reports" in w for w in relayed.json()["warnings"]))
