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

    async def test_a_request_is_a_chat_completion_unless_it_names_another_path(self):
        await self.connect()
        got = self.fake_relay(lambda req: {"status": 200, "body": {"ok": True}})
        await relay.call(self.broker, self.rid, {"model": "m"}, timeout=5)
        await relay.call(self.broker, self.rid, {"model": "m", "state": []}, timeout=5, path="/decisions")
        self.assertEqual([r["path"] for r in got], ["/chat/completions", "/decisions"])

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

    async def test_the_trace_says_whether_a_timed_out_request_was_ever_taken(self):
        await self.connect()
        # Nobody took it: still on the queue when the caller gave up.
        with self.assertLogs("ambient.relay", "INFO") as logs, self.assertRaises(relay.RelayTimeout):
            await relay.call(self.broker, self.rid, {"model": "m"}, timeout=1)
        text = "\n".join(logs.output)
        self.assertIn("queued rreq_", text)
        self.assertIn("never taken; still queued: yes", text)

        # A program took it and never answered: the trace names that program.
        async def take() -> None:
            await relay.next_request(self.broker, self.rid, wait=5, instance="4242-abc123")
        taker = asyncio.create_task(take())
        self.tasks.append(taker)
        with self.assertLogs("ambient.relay", "INFO") as logs, self.assertRaises(relay.RelayTimeout):
            await relay.call(self.broker, self.rid, {"model": "m"}, timeout=2)
        text = "\n".join(logs.output)
        self.assertIn("handed rreq_", text)
        self.assertIn("to program 4242-abc123", text)
        self.assertRegex(text, r"no answer for rreq_\w+ after \d+s \(taken by 4242-abc123 \d+s ago; still queued: no\)")

    async def test_a_late_answer_is_traced_with_its_program(self):
        await self.connect()
        with self.assertLogs("ambient.relay", "WARNING") as logs, self.assertRaises(relay.RelayGone):
            await relay.answer(self.broker, self.rid, "rreq_gone", {"error": "AbortError: stalled"},
                               instance="4242-abc123")
        self.assertIn("late answer for rreq_gone from program 4242-abc123 (error: AbortError: stalled)",
                      logs.output[0])

    async def test_a_late_answer_is_charged_to_the_run_item_it_was_for(self):
        await self.connect()
        charge = {"run_id": "run_1", "item_id": "vid_1", "owner": ""}

        async def take() -> None:
            await relay.next_request(self.broker, self.rid, wait=5, instance="4242-abc123")
        self.tasks.append(asyncio.create_task(take()))
        with self.assertRaises(relay.RelayTimeout):
            await relay.call(self.broker, self.rid, {"model": "m"}, timeout=2, charge=charge)
        rid = (await self.redis.keys("relay:charge:*"))[0].split(":")[-1]
        with self.assertRaises(relay.RelayGone) as ctx:
            await relay.answer(self.broker, self.rid, rid, {"status": 200, "body": {
                "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.0123}}})
        self.assertEqual((ctx.exception.charge, ctx.exception.cost_usd), (charge, 0.0123))
        # Charged once: a second late answer for it carries nothing.
        with self.assertRaises(relay.RelayGone) as ctx:
            await relay.answer(self.broker, self.rid, rid, {"status": 200, "body": {"usage": {"cost": 1}}})
        self.assertIsNone(ctx.exception.charge)

    async def test_a_request_nobody_took_leaves_nothing_to_charge(self):
        await self.connect()
        with self.assertRaises(relay.RelayTimeout):
            await relay.call(self.broker, self.rid, {"model": "m"}, timeout=1,
                             charge={"run_id": "run_1", "item_id": "vid_1", "owner": ""})
        self.assertEqual(await self.redis.keys("relay:charge:*"), [])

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

    async def test_a_relayed_call_waits_as_long_as_the_relay_does(self):
        # The relay gives its provider 600 s, so a slow answer is not dropped at
        # the request's own (shorter) timeout.
        await self.connect(provider_base_url="https://openrouter.ai/api/v1")
        seen = []

        async def call(_self, body, timeout):
            seen.append(timeout)
            return {"status": 200, "body": _answer()}

        with mock.patch.object(relay.Channel, "call", call):
            await self.collect(model="m", messages=[], tools=[], timeout=300)
            await self.collect(model="m", messages=[], tools=[], timeout=900)
        self.assertEqual(seen, [relay.ANSWER_WAIT_SECONDS, 930])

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

    async def test_a_decision_call_goes_to_the_relay_with_its_path_and_comes_back_as_numbers(self):
        await self.connect(provider_base_url="https://openrouter.ai/api/v1")
        got = self.fake_relay(lambda req: {"status": 200, "body": {
            "answers": {"object": {"noul": 0.02}}, "usage": {"input_tokens": 11075, "cost": 0.0022}}})
        questions = {"object": {"type": "noul", "instructions": "The object is the right kind of thing."}}
        options = {"relay_id": self.rid, "api": "decisions", "api_files": {"questions": questions}, "params": {}}
        answer = await self.services().model("google/gemini-decision-2", "Name to check", [], {}, options)
        self.assertEqual(answer.output, {"object": 0.02})
        self.assertAlmostEqual(answer.cost_usd, 0.0022)
        self.assertEqual(got[0]["path"], "/decisions")
        self.assertEqual(got[0]["body"], {"model": "google/gemini-decision-2", "state": ["Name to check"],
                                          "questions": questions})

    async def test_through_a_relay_a_blocked_input_is_rejected_and_an_old_relay_says_to_update(self):
        await self.connect(provider_base_url="https://openrouter.ai/api/v1")
        replies = [{"status": 400, "body": {"error": {"message": "Input blocked"}}},
                   {"refused": 'this relay only makes chat completion calls, not "/decisions"'}]
        got = self.fake_relay(lambda req: replies.pop(0))
        options = {"relay_id": self.rid, "api": "decisions", "api_files": {"questions": {"object": {}}}}
        with self.assertRaises(ModelCallError) as ctx:
            await self.services().model("google/gemini-decision-2", "Name to check", [], {}, options)
        self.assertEqual(ctx.exception.kind, "rejected")
        self.assertIn("Input blocked", str(ctx.exception))
        self.assertEqual(len(got), 1)                       # not sent again
        with self.assertRaises(ModelCallError) as ctx:
            await self.services().model("google/gemini-decision-2", "Name to check", [], {}, options)
        self.assertEqual(ctx.exception.kind, "relay_refused")
        self.assertIn("update ambient-mcp", str(ctx.exception))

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
        self.app = app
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

    async def test_a_late_answer_reaches_the_run_it_was_for(self):
        charged = []

        class Store:
            async def add_cost(self, run_id, item_id, cost, owner=""):
                charged.append((run_id, item_id, cost, owner))
                return True

        self.app.state.jobs = type("Jobs", (), {"store": Store()})()
        await self.http.post(f"{self.base}/hello", json={})
        await self.redis.set("relay:charge:rreq_late", json.dumps({"run_id": "run_1", "item_id": "vid_1",
                                                                    "owner": ""}))
        r = await self.http.post(f"{self.base}/answer", json={
            "id": "rreq_late", "status": 200, "body": {"usage": {"cost": 0.5}}})
        self.assertEqual(r.status_code, 404)        # nobody waits for it...
        self.assertEqual(charged, [("run_1", "vid_1", 0.5, "")])   # ...but it is paid for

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
        # An agent step's model must keep every call on the relay: checked at start.
        with mock.patch.object(relay, "check_session_model", side_effect=ValueError("model 'm' takes no images")):
            r = await self.http.post("/runs", json={"recipe": "agent-record", "items": ["v"], "budget_usd": 0.1,
                                                    "relay_id": self.rid})
        self.assertEqual(r.status_code, 400)
        self.assertIn("step record: model 'm' takes no images", r.text)
        with mock.patch.object(relay, "check_session_model", return_value=None):
            r = await self.http.post("/runs", json={"recipe": "agent-record", "items": ["v"], "budget_usd": 0.1,
                                                    "relay_id": self.rid})
        self.assertEqual(r.status_code, 201, r.text)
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


# --- sessions on a relay ---------------------------------------------------

from ambient import tools as tool_sets  # noqa: E402
from ambient.config import model_modalities  # noqa: E402
from ambient.server.sandbox import SandboxLimits, ToolDispatcher  # noqa: E402


def _mods(*m):
    return [model_modalities(x) for x in m]


class ToolSetTest(unittest.TestCase):
    def tools(self, mods, self_analysis):
        with mock.patch.object(tool_sets, "get_model_modalities", return_value=_mods(*mods)), \
                mock.patch.object(tool_sets, "self_video_analysis_enabled", return_value=self_analysis):
            schemas, registry = tool_sets.tools_for("some/model")
            itself = tool_sets.calls_models_itself("some/model")
        return [t["function"]["name"] for t in schemas], registry, itself

    def test_a_vision_model_views_clips_itself_and_no_tool_calls_a_model(self):
        names, registry, itself = self.tools(["text", "image", "video"], True)
        self.assertIn("focus_clip", names)
        self.assertIn("grab_frames", names)
        self.assertNotIn("search_clip", names)
        self.assertIs(registry["focus_clip"], tool_sets.self_focus_clip)
        self.assertFalse(itself)
        self.assertEqual(set(names) - {"upload_artifact", "bash"}, set(registry) - {"upload_artifact", "bash"})

    def test_a_text_model_gets_tools_that_call_the_servers_model(self):
        names, registry, itself = self.tools(["text"], False)
        self.assertIn("search_clip", names)
        self.assertIn("annotate_frames", names)
        self.assertIs(registry["focus_clip"], tool_sets.focus_clip)
        self.assertTrue(itself)

    def test_relayed_sessions_refuse_models_whose_tools_call_a_model(self):
        with mock.patch("ambient.config.get_model_modalities", return_value=[]):
            with self.assertRaisesRegex(ValueError, "not one this engine knows"):
                relay.check_session_model("nobody/model")
        with mock.patch("ambient.config.get_model_modalities", return_value=_mods("text")):
            with self.assertRaisesRegex(ValueError, "takes no images or video"):
                relay.check_session_model("text/model")
        with mock.patch("ambient.config.get_model_modalities", return_value=_mods("text", "image")), \
                mock.patch.object(tool_sets, "calls_models_itself", return_value=True):
            with self.assertRaisesRegex(ValueError, "DISABLE_SELF_VIDEO_ANALYSIS_TOOL"):
                relay.check_session_model("vision/model")
        with mock.patch("ambient.config.get_model_modalities", return_value=_mods("text", "image")), \
                mock.patch.object(tool_sets, "calls_models_itself", return_value=False), \
                mock.patch.object(settings, "inline_clips", True):
            with self.assertRaisesRegex(ValueError, "INLINE_CLIPS"):
                relay.check_session_model("vision/model")
        with mock.patch("ambient.config.get_model_modalities", return_value=_mods("text", "image")), \
                mock.patch.object(tool_sets, "calls_models_itself", return_value=False), \
                mock.patch.object(settings, "inline_clips", False):
            relay.check_session_model("vision/model")


class DispatcherTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_the_tools_a_session_was_offered_run(self):
        ran = []

        async def focus(**kw):
            ran.append(kw)
            return "seen", []
        d = ToolDispatcher(video_id="vid_a", registry={"focus_clip": focus})
        events = [e async for e in d.call_tool("t1", "search_clip", {"query": "x", "start_time": 0, "end_time": 5})]
        self.assertEqual((events[-1].type, events[-1].data["code"]), ("failed", "unknown_tool"))
        self.assertEqual(ran, [])


class SessionRecordTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        from tests.test_sdk_compat import _FakeAgentStore, _FakeRequest
        from ambient.server.routes import managed_agents as ma
        self.ma = ma
        self.store = _FakeAgentStore()
        self.agent = await ma.create_agent(_FakeRequest(self.store), {
            "name": "n", "model": "server/model", "base_url": None})
        rec = self.store.agents[self.agent["id"]]
        rec["api_key"] = "sk-agents-own-key"

    async def session(self, **meta):
        return await self.ma.build_session_record(
            {"agent": self.agent["id"], "metadata": {"video_id": "vid_x", **meta}}, self.store)

    async def test_a_relayed_session_runs_on_the_users_model_and_no_server_key(self):
        with mock.patch.object(relay, "check_session_model", return_value=None) as checked:
            rec = await self.session(relay_id="user-1", model="qwen/qwen3-vl-32b-instruct")
        checked.assert_called_once_with("qwen/qwen3-vl-32b-instruct")
        self.assertEqual((rec["model"], rec["relay_id"]), ("qwen/qwen3-vl-32b-instruct", "user-1"))
        self.assertIsNone(rec["api_key"])
        self.assertIsNone(rec["base_url"])
        with mock.patch.object(relay, "check_session_model", return_value=None):
            rec = await self.session(relay_id="user-1")
        self.assertEqual(rec["model"], "server/model")            # the agent's, when none is chosen

    async def test_what_a_relayed_session_may_not_be(self):
        from ambient.server.errors import APIError
        with mock.patch.object(relay, "check_session_model", side_effect=ValueError("takes no images or video")):
            with self.assertRaises(APIError) as ctx:
                await self.session(relay_id="user-1", model="text/model")
        self.assertIn("takes no images", str(ctx.exception.detail))
        for meta in ({"model": "a/b"}, {"relay_id": "has space"}, {"relay_id": "u", "model": ""}):
            with mock.patch.object(relay, "check_session_model", return_value=None):
                with self.assertRaises(APIError, msg=meta):
                    await self.session(**meta)
        rec = await self.session()
        self.assertIsNone(rec["relay_id"])
        self.assertEqual(rec["api_key"], "sk-agents-own-key")


class RunnerTest(RedisCase):
    def runner(self, relay_id):
        from ambient.server.runner import SessionRunner
        from tests.test_run_budget import _Store

        broker = SimpleNamespace(redis=self.redis, renew=mock.AsyncMock(), release=mock.AsyncMock())
        r = SessionRunner(session_id="ses_relay", video_id="vid_test", model="m", max_turns_per_run=5,
                          backend="inprocess", limits=SandboxLimits(), store=_Store(), broker=broker,
                          relay_id=relay_id, api_key="sk-agents-own-key")
        self.events: list = []

        async def emit(t, p):
            self.events.append((t, p))
        r._emit = emit
        return r

    async def test_a_turn_goes_through_the_relay_without_any_key(self):
        await self.connect(provider_base_url="https://openrouter.ai/api/v1")
        got = self.fake_relay(lambda req: {"status": 200, "body": _answer("done")})
        r = self.runner(self.rid)
        with mock.patch.object(settings, "agent_api_key", "sk-server-agent-key"), \
                mock.patch.object(settings, "llm_api_key", "sk-server-key"):
            chunks = await r._stream_turn("run_1", 1, "m", [{"role": "user", "content": "hi"}])
        self.assertEqual(len(got), 1)
        self.assertNotIn("sk-", json.dumps(got[0]))
        msg, *_ = llm_client.assemble_assistant_message(chunks)
        self.assertEqual(msg["content"][0]["text"], "done")

    async def test_relayed_spend_is_not_added_to_the_servers_day(self):
        r = self.runner(self.rid)
        r._spend_pending = 0.5
        with mock.patch.object(spend, "add", new=mock.AsyncMock()) as add, \
                mock.patch.object(settings, "track_usage", False):
            await r._persist_usage()
        add.assert_not_called()

    async def test_a_relayed_run_needs_its_relay_and_says_so(self):
        from ambient.server.runner import _error_code
        r = self.runner(self.rid)
        with self.assertRaises(relay.NeedsRelay):
            await r.submit_user_message("what happens?")
        self.assertEqual(_error_code(relay.NeedsRelay("x")), "needs_relay")
        self.assertEqual(_error_code(relay.RelayRefused("cap")), "relay_refused")
        self.assertEqual(_error_code(RuntimeError("HTTP 500")), "llm_error")
        await self.connect(provider_base_url="https://openrouter.ai/api/v1")
        with mock.patch.object(r, "_run_until_done", new=mock.AsyncMock()), \
                mock.patch.object(r, "_build_seed_text", new=mock.AsyncMock(return_value="seed")):
            await r.submit_user_message("what happens?")
        self.assertEqual(r._agent_base_url(), "https://openrouter.ai/api/v1")

    def test_a_relayed_session_never_makes_a_description(self):
        r = self.runner("user-1")
        r._maybe_start_description()
        self.assertIsNone(r._description_task)


class AgentStepTest(unittest.IsolatedAsyncioTestCase):
    """An agent step's session on the run's relay (the engine faked over HTTP)."""

    async def test_the_session_is_opened_on_the_relay_and_its_errors_keep_their_kind(self):
        from ambient.jobs.manifest_services import build_services

        opened: list[dict] = []
        outcome = {"code": "needs_relay"}

        def handle(req: httpx.Request) -> httpx.Response:
            path = req.url.path
            if path.endswith("/agents"):
                return httpx.Response(200, json={"id": "agt_1"})
            if path.endswith("/sessions"):
                opened.append(json.loads(req.content))
                return httpx.Response(201, json={"id": "ses_1"})
            if path.endswith("/events") and req.method == "POST":
                return httpx.Response(200, json={"seq": 1})
            return httpx.Response(200, json={"last_seq": 2, "data": [
                {"type": "session.error", "error": {"code": outcome["code"], "message": "gone"}},
                {"type": "session.status_idle", "stop_reason": "error", "usage": {}}]})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://engine/v1")
        svc = build_services(None, None, None, None, engine=lambda: client)
        with self.assertRaises(ModelCallError) as ctx:
            await svc.agent("vid_a", "Make a record", {"type": "object"}, {"relay_id": "user-1", "max_turns": 5})
        self.assertEqual(ctx.exception.kind, "needs_relay")
        self.assertEqual(opened[0]["metadata"]["relay_id"], "user-1")
        outcome["code"] = "relay_refused"
        with self.assertRaises(ModelCallError) as ctx:
            await svc.agent("vid_a", "Make a record", {"type": "object"}, {"relay_id": "user-1"})
        self.assertEqual(ctx.exception.kind, "relay_refused")
        outcome["code"] = None
        with self.assertRaises(ModelCallError) as ctx:
            await svc.agent("vid_a", "Make a record", {"type": "object"}, {})
        self.assertEqual(ctx.exception.kind, "server")
        self.assertNotIn("relay_id", opened[-1]["metadata"])
        await client.aclose()

    async def test_no_relay_when_opening_is_needs_relay(self):
        from ambient.jobs.engine import _raise_for
        resp = httpx.Response(503, json={"detail": {"error": {"code": "needs_relay", "message": "no relay"}}})
        with self.assertRaises(ItemError) as ctx:
            _raise_for(resp, "sending the prompt")
        self.assertEqual(ctx.exception.kind, "needs_relay")
