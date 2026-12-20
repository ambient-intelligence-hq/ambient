"""Agent steps: one session of the engine's agent per row. The executor with a
fake agent, and the real service against a fake engine (no model, no video)."""
from __future__ import annotations

import asyncio
import json
import unittest
from typing import Any

import httpx

from ambient.jobs.executors import ItemError
from ambient.jobs.manifest import ManifestError, load_manifest
from ambient.jobs.manifest.docs import EXAMPLES, read_topic, topic_for
from ambient.jobs.manifest_run import ManifestExecutor, ModelAnswer, ModelCallError, RowsFailed, Services
from ambient.jobs.manifest_services import build_services
from tests.test_manifest_runs import MemoryRows

RECORD = {"setting": "kitchen", "people": 1, "actions": ["chops"], "objects": ["knife"],
          "on_screen_text": [], "summary": "someone cooks"}


def files(change=None, windows: bool = False) -> dict[str, str]:
    out = dict(EXAMPLES["agent-record"]["files"])
    if windows:
        out["manifest.yaml"] = out["manifest.yaml"].replace("  video: true", "  windows: 30")
    if change:
        out["manifest.yaml"] = change(out["manifest.yaml"])
    return out


def problems(fs: dict[str, str]) -> list[tuple[str, str]]:
    try:
        load_manifest(fs)
    except ManifestError as exc:
        return exc.problems
    return []


class FormatTest(unittest.TestCase):
    def test_settings_and_their_defaults(self):
        step = load_manifest(files()).step("record")
        self.assertEqual((step.uses, step.model, step.max_turns, step.timeout_seconds, step.at_once, step.system),
                         ("agent", None, 20, 300.0, 2, ""))
        bare = load_manifest(files(lambda t: t.replace("    max_turns: 20\n    timeout: 300\n", ""))).step("record")
        self.assertEqual((bare.max_turns, bare.timeout_seconds), (40, 600))
        self.assertEqual(bare.call_settings()["model"], "(the engine's agent model)")

    def test_defaults_model_is_for_model_steps_only(self):
        fs = files(lambda t: t.replace("steps:\n", "defaults:\n  model: some/vision-model\nsteps:\n"))
        self.assertIsNone(load_manifest(fs).step("record").model)

    def test_what_an_agent_step_does_not_take_and_what_only_it_takes(self):
        bad = files(lambda t: t.replace("    max_turns: 20\n", "    max_turns: 20\n    max_tokens: 900\n"
                                        "    frames: {fps: 1}\n    group: video\n"))
        where = {w for w, _ in problems(bad)}
        self.assertEqual(where, {"steps.record.max_tokens", "steps.record.frames", "steps.record.group"})
        model = dict(EXAMPLES["video-record"]["files"])
        model["manifest.yaml"] = model["manifest.yaml"].replace("    max_tokens: 6000\n", "    max_turns: 5\n")
        self.assertEqual(problems(model), [("steps.record.max_turns", "only agent steps take this")])
        self.assertEqual(topic_for("steps.record.max_turns"), "agent_steps")
        self.assertIn("| `max_turns` |", read_topic("agent_steps")["text"])

    def test_the_hash_covers_what_is_asked_not_how_it_is_run(self):
        base = load_manifest(files()).step("record").hash
        same = [lambda t: t.replace("timeout: 300", "timeout: 900"),
                lambda t: t.replace("    timeout: 300\n", "    timeout: 300\n    at_once: 5\n")]
        for change in same:
            self.assertEqual(load_manifest(files(change)).step("record").hash, base)
        for change in [lambda t: t.replace("max_turns: 20", "max_turns: 21"),
                       lambda t: t.replace("    uses: agent\n", "    uses: agent\n    model: other/model\n")]:
            self.assertNotEqual(load_manifest(files(change)).step("record").hash, base)


class FakeAgent:
    def __init__(self) -> None:
        self.rows = MemoryRows()
        self.asked: list[tuple[str, str, dict]] = []
        self.now = 0
        self.most = 0
        self.answer: Any = RECORD
        self.error: ModelCallError | None = None
        self.published: dict[tuple[str, str], list] = {}

    def services(self, with_agent: bool = True) -> Services:
        async def agent(video_id: str, text: str, schema: dict, options: dict) -> ModelAnswer:
            self.asked.append((video_id, text, options))
            self.now += 1
            self.most = max(self.most, self.now)
            await asyncio.sleep(0.01)
            self.now -= 1
            if self.error is not None:
                raise self.error
            return ModelAnswer(self.answer, 0.05, call={
                "session_id": "ses_1", "finish_reason": "end_turn", "usage": {"input_tokens": 900, "cost": 0.05},
                "answer": json.dumps(self.answer), "model": "agent/model", "model_requests": 3, "tool_calls": 2,
                "trace": [{"type": "tool_use", "name": "search_clip", "input": "{}"},
                          {"type": "tool_result", "is_error": False, "text": "a kitchen"}],
                "trace_cut": False, "seconds": 4.2, "checks": [{"check": "json", "ok": True}]})

        async def video(video_id: str) -> dict[str, Any]:
            return {"duration": 95.0, "filename": "kitchen.mp4"}

        async def nothing(*a, **k):
            raise AssertionError("an agent step reads no layer, takes no frames and calls no model itself")

        async def publish(video_id, layer, rows, src):
            self.published[(video_id, layer)] = rows

        return Services(rows=self.rows, source=nothing, frames=nothing, model=nothing, publish=publish,
                        video=video, agent=agent if with_agent else None)

    def spec(self, **kw) -> dict[str, Any]:
        return {"executor": "manifest", "manifest": files(**kw)}


class RunTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_row_is_one_session_and_its_record_says_what_the_agent_did(self):
        f = FakeAgent()
        result = await ManifestExecutor(f.services()).run(f.spec(), "v1", 1)
        self.assertEqual(result.output["steps"]["record"]["ok"], 1)
        self.assertAlmostEqual(result.cost_usd, 0.05)
        video_id, text, options = f.asked[0]
        self.assertEqual(video_id, "v1")
        self.assertIn("kitchen.mp4, 95.0 seconds", text)
        self.assertIn("This row is about 0.0s to 95.0s", text)
        self.assertEqual(options, {"system": None, "model": None, "max_turns": 20, "timeout": 300.0})
        (row,) = f.rows.rows.values()
        self.assertEqual((row["state"], row["output"]["summary"]), ("ok", "someone cooks"))
        call = f.rows.kept_calls[row["call_ids"][0]]
        self.assertEqual(call["request"]["kind"], "agent")
        self.assertEqual(call["request"]["settings"], {"max_turns": 20, "timeout": 300.0})
        self.assertNotIn("frames", call["request"])
        resp = call["response"]
        self.assertEqual((resp["session_id"], resp["finish_reason"], resp["model_requests"], resp["tool_calls"]),
                         ("ses_1", "end_turn", 3, 2))
        self.assertEqual([e["type"] for e in resp["trace"]], ["tool_use", "tool_result"])
        self.assertEqual(call["checks"], [{"check": "json", "ok": True}, {"check": "schema", "ok": True}])
        self.assertEqual(f.published[("v1", "records/agent")][0]["data"]["setting"], "kitchen")
        # A second run reuses the row: no session.
        await ManifestExecutor(f.services()).run(f.spec(), "v1", 1)
        self.assertEqual(len(f.asked), 1)

    async def test_an_answer_that_breaks_the_schema_fails_the_row_and_is_not_tried_again(self):
        f = FakeAgent()
        f.answer = {"setting": "kitchen"}
        with self.assertRaises(RowsFailed) as ctx:
            await ManifestExecutor(f.services()).run(f.spec(), "v1", 1)
        self.assertEqual(ctx.exception.kind, "rows_rejected")
        (row,) = f.rows.rows.values()
        self.assertEqual((row["state"], row["error_kind"]), ("failed", "bad_answer"))
        self.assertFalse(f.rows.kept_calls[row["call_ids"][0]]["checks"][-1]["ok"])
        self.assertEqual(len(f.asked), 1)             # no repair for agent steps

    async def test_a_session_without_an_answer_is_recorded_with_how_it_ended(self):
        f = FakeAgent()
        f.error = ModelCallError("no_answer", "the session ended (max_turns) without an answer", cost_usd=0.2,
                                 call={"session_id": "ses_9", "finish_reason": "max_turns", "usage": {},
                                       "answer": "", "trace": [], "checks": []})
        with self.assertRaises(RowsFailed) as ctx:
            await ManifestExecutor(f.services()).run(f.spec(), "v1", 1)
        self.assertEqual((ctx.exception.kind, round(ctx.exception.cost_usd, 2)), ("rows_rejected", 0.2))
        (row,) = f.rows.rows.values()
        call = f.rows.kept_calls[row["call_ids"][0]]
        self.assertEqual((row["error_kind"], call["response"]["finish_reason"], call["error"]["kind"]),
                         ("no_answer", "max_turns", "no_answer"))

    async def test_no_free_run_slot_ends_the_video_for_now_and_records_nothing(self):
        f = FakeAgent()
        f.error = ModelCallError("rate_limit", "opening the session: no run slot is free")
        with self.assertRaises(ItemError) as ctx:
            await ManifestExecutor(f.services()).run(f.spec(), "v1", 1)
        self.assertEqual((ctx.exception.kind, ctx.exception.retryable), ("rate_limit", True))
        self.assertEqual(f.rows.rows, {})

    async def test_at_once_bounds_the_sessions_of_a_video(self):
        f = FakeAgent()
        spec = {"executor": "manifest", "calls_per_video": 8, "manifest": files(windows=True)}
        out = (await ManifestExecutor(f.services()).run(spec, "v1", 1)).output
        self.assertEqual((out["steps"]["record"]["ok"], len(f.asked), f.most), (4, 4, 2))
        one = FakeAgent()
        spec["manifest"] = files(lambda t: t.replace("max_turns: 20", "max_turns: 20\n    at_once: 1"), windows=True)
        await ManifestExecutor(one.services()).run(spec, "v1", 1)
        self.assertEqual(one.most, 1)

    async def test_preview_shows_the_message_and_try_runs_one_session_and_keeps_nothing(self):
        f = FakeAgent()
        ex = ManifestExecutor(f.services())
        seen = await ex.probe(f.spec(), "v1", "record")
        self.assertEqual((seen["uses"], seen["settings"]["max_turns"], seen["request"]["kind"]), ("agent", 20, "agent"))
        self.assertIn("kitchen.mp4", seen["request"]["prompt"]["text"])
        self.assertEqual(f.asked, [])
        tried = await ex.probe(f.spec(), "v1", "record", call=True)
        self.assertEqual((tried["rows"][0]["state"], tried["calls"][0]["response"]["session_id"], tried["cost_usd"]),
                         ("ok", "ses_1", 0.05))
        self.assertEqual((len(f.asked), f.rows.rows, f.rows.kept_calls), (1, {}, {}))

    async def test_an_engine_without_the_agent_says_so_on_the_row(self):
        f = FakeAgent()
        with self.assertRaises(RowsFailed):
            await ManifestExecutor(f.services(with_agent=False)).run(f.spec(), "v1", 1)
        (row,) = f.rows.rows.values()
        self.assertEqual(row["error_kind"], "unavailable")


class FakeEngine:
    """The session routes an agent step uses, answering from a script."""

    def __init__(self, events: list[dict], refuse_session: int | None = None,
                 lose_events: bool = False, usage: dict | None = None) -> None:
        self.events = events
        self.refuse_session = refuse_session
        self.lose_events = lose_events      # reading the session's events fails
        self.usage = usage or {}            # what the session has saved as spent
        self.seen: list[tuple[str, str, Any]] = []

    def client(self) -> httpx.AsyncClient:
        def handle(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content) if req.content else None
            path = req.url.path
            self.seen.append((req.method, path, body))
            if path == "/v1/agents":
                return httpx.Response(201, json={"id": "agent_1"})
            if path == "/v1/sessions":
                if self.refuse_session:
                    return httpx.Response(self.refuse_session, json={"error": {"code": "busy", "message": "no run slot is free"}})
                return httpx.Response(201, json={"id": "ses_42"})
            if req.method == "POST":
                return httpx.Response(200, json={})
            if path == "/v1/sessions/ses_42":
                return httpx.Response(200, json={"id": "ses_42", "usage": self.usage})
            if self.lose_events:
                raise httpx.ConnectError("engine went away")
            return httpx.Response(200, json={"data": self.events, "last_seq": len(self.events)})
        return httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://engine/v1")


def said(text: str) -> dict:
    return {"type": "agent.message", "content": [{"type": "text", "text": text}]}


def idle(stop: str = "end_turn", cost: float = 0.03) -> dict:
    return {"type": "session.status_idle", "stop_reason": stop, "usage": {"input_tokens": 1200, "cost": cost}}


class ServiceTest(unittest.IsolatedAsyncioTestCase):
    def agent(self, engine: FakeEngine):
        client = engine.client()
        self.addAsyncCleanup(client.aclose)
        return build_services(None, None, None, None, engine=lambda: client).agent

    async def test_a_session_becomes_an_answer_with_its_trace_and_cost(self):
        engine = FakeEngine([
            {"type": "agent.thinking", "content": [{"type": "text", "text": "look at the start"}]},
            {"type": "agent.tool_use", "name": "search_clip", "input": {"query": "x" * 2000}},
            {"type": "agent.tool_result", "content": [{"type": "text", "text": "a kitchen"}], "is_error": False},
            {"type": "span.model_request_end", "model": "agent/model"},
            {"type": "span.model_request_end", "model": "agent/model"},
            said('```json\n{"summary": "someone cooks"}\n```'), idle()])
        got = await self.agent(engine)("vid_1", "Make a record.", {"type": "object"},
                                       {"system": "be brief", "model": "agent/model", "max_turns": 7, "timeout": 120})
        self.assertEqual((got.output, got.cost_usd), ({"summary": "someone cooks"}, 0.03))
        c = got.call
        self.assertEqual((c["session_id"], c["finish_reason"], c["model"], c["model_requests"], c["tool_calls"]),
                         ("ses_42", "end_turn", "agent/model", 2, 1))
        self.assertEqual([e["type"] for e in c["trace"]], ["thinking", "tool_use", "tool_result"])
        self.assertTrue(c["trace"][1]["input"].endswith("chars)") and len(c["trace"][1]["input"]) < 700)
        self.assertEqual(c["checks"], [{"check": "json", "ok": True}])
        # What was asked of the engine: an agent with the task text and model, a session on the
        # video with the turn and time limits, one message with the schema.
        self.assertEqual(engine.seen[0][2], {"name": "job:agent-step", "system": "be brief", "model": "agent/model",
                                             "tools": [{"type": "video_agent_20260825"}]})
        self.assertEqual(engine.seen[1][2]["metadata"], {"video_id": "vid_1", "mode": "agent",
                                                         "max_turns_per_run": 7, "max_seconds_per_run": 120,
                                                         "job_step": True})
        self.assertEqual(engine.seen[2][2]["output_structure"], {"type": "object"})
        self.assertEqual(engine.seen[2][2]["events"][0]["content"][0]["text"], "Make a record.")

    async def test_the_agent_definition_is_made_once_per_system_and_model(self):
        engine = FakeEngine([said("{}"), idle()])
        agent = self.agent(engine)
        for _ in range(2):
            await agent("vid_1", "x", {}, {"system": None, "model": None})
        self.assertEqual(sum(1 for _, path, _b in engine.seen if path == "/v1/agents"), 1)

    async def test_how_a_session_can_fail(self):
        async def kind_of(engine: FakeEngine) -> ModelCallError:
            with self.assertRaises(ModelCallError) as ctx:
                await self.agent(engine)("vid_1", "x", {}, {})
            return ctx.exception

        none = await kind_of(FakeEngine([idle("max_turns", cost=0.4)]))
        self.assertEqual((none.kind, none.cost_usd, none.call["finish_reason"]), ("no_answer", 0.4, "max_turns"))
        prose = await kind_of(FakeEngine([said("I could not tell."), idle()]))
        self.assertEqual((prose.kind, prose.call["checks"][0]["ok"], prose.call["answer"]),
                         ("bad_answer", False, "I could not tell."))
        broke = await kind_of(FakeEngine([{"type": "session.error", "error": {"message": "llm down"}}, idle("error")]))
        self.assertEqual(broke.kind, "server")
        self.assertIn("llm down", str(broke))
        busy = await kind_of(FakeEngine([], refuse_session=429))
        self.assertEqual((busy.kind, busy.call), ("rate_limit", None))
        gone = await kind_of(FakeEngine([], refuse_session=404))
        self.assertEqual(gone.kind, "missing")
        # A session that never finished still cost what it spent: its saved usage is charged.
        lost = await kind_of(FakeEngine([], lose_events=True, usage={"input_tokens": 9000, "cost": 0.21}))
        self.assertEqual((lost.kind, lost.cost_usd), ("server", 0.21))

    async def test_without_an_engine_client_agent_steps_are_unavailable(self):
        with self.assertRaises(ModelCallError) as ctx:
            await build_services(None, None, None, None).agent("v", "x", {}, {})
        self.assertEqual(ctx.exception.kind, "unavailable")


if __name__ == "__main__":
    unittest.main()
