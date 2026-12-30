"""Model steps whose model takes another request than a chat completion
(`api: decisions`): what the manifest may say, what is sent, what comes back,
and what a refused request does to its row."""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

import yaml
from aiohttp import web

from ambient.config import settings
from ambient.jobs.manifest import ManifestError, load_manifest
from ambient.jobs.manifest.apis import APIS, PATHS, api_of, frame_parts
from ambient.jobs.manifest_run import ManifestExecutor, ModelAnswer, ModelCallError, RowsFailed, Services
from tests.test_manifest_runs import MemoryRows

QUESTIONS = {
    "object": {"type": "noul", "instructions": "The object in the name is the right kind of thing.",
               "criteria": {"true": "It is the kind of thing the name says.", "false": "It is another kind of thing."}},
    "action": {"type": "noul", "instructions": "The action in the name is what the hands do.",
               "criteria": {"true": "They do that.", "false": "They do something else."}},
}
MANIFEST = {
    "format": "ambient.manifest/v1",
    "name": "name-review",
    "source": {"layer": "names"},
    "defaults": {"frames": {"fps": 2}, "max_tokens": 2000, "repair": True},
    "steps": {
        "look": {"uses": "model", "model": "some/observer", "rows": "source", "read": ["source.text"],
                 "prompt": "prompts/look.md",
                 "output": {"type": "object", "required": ["report"], "properties": {"report": {"type": "string"}}}},
        "gemini": {"uses": "model", "model": "google/gemini-decision-2", "api": "decisions", "rows": "look",
                   "read": ["source.text", "look.report"], "frames": {"fps": 2, "before": 1, "after": 1, "max": 4},
                   "prompt": "prompts/state.md", "questions": "questions/rubric.json",
                   "output": "schemas/gemini.json"},
    },
}
FILES = {
    "manifest.yaml": yaml.safe_dump(MANIFEST, sort_keys=False),
    "prompts/look.md": "Describe what the hands do. The name is hidden.",
    "prompts/state.md": "You check the name given to a short span of a video.\nName to check: \"{source.text}\"\n"
                        "Report of the other observer: {look.report}",
    "questions/rubric.json": json.dumps(QUESTIONS),
    "schemas/gemini.json": json.dumps({"type": "object", "required": ["object", "action"],
                                       "properties": {"object": {"type": "number"}, "action": {"type": "number"}}}),
}


def edit(change, files: dict[str, str] | None = None) -> dict[str, str]:
    files = dict(files or FILES)
    doc = yaml.safe_load(files["manifest.yaml"])
    change(doc, files)
    return {**files, "manifest.yaml": yaml.safe_dump(doc, sort_keys=False)}


def problems(files: dict[str, str]) -> list[tuple[str, str]]:
    with unittest.TestCase().assertRaises(ManifestError) as ctx:
        load_manifest(files)
    return ctx.exception.problems


class SpecTest(unittest.TestCase):
    def test_a_decision_step_loads_as_a_model_step_with_its_questions(self):
        m = load_manifest(FILES)
        step = next(s for s in m.steps if s.id == "gemini")
        self.assertEqual((step.uses, step.api, step.model), ("model", "decisions", "google/gemini-decision-2"))
        self.assertEqual(step.api_files, {"questions": QUESTIONS})
        # Chat-only settings from `defaults` do not reach it.
        self.assertFalse(step.repair)
        self.assertEqual(step.call_settings(), {
            "model": "google/gemini-decision-2", "api": "decisions", "params": {},
            "questions": "questions/rubric.json",
            "frames": {"fps": 2.0, "before": 1.0, "after": 1.0, "max_side": None, "max": 4}})
        look = next(s for s in m.steps if s.id == "look")
        self.assertEqual(look.api, "chat")
        self.assertTrue(look.repair)

    def test_writing_api_chat_changes_no_hash(self):
        plain = {s.id: s.hash for s in load_manifest(FILES).steps}
        said = {s.id: s.hash for s in load_manifest(
            edit(lambda d, f: d["steps"]["look"].update(api="chat"))).steps}
        self.assertEqual(plain, said)

    def test_the_questions_are_part_of_the_steps_hash(self):
        before = {s.id: s.hash for s in load_manifest(FILES).steps}
        changed = dict(FILES)
        changed["questions/rubric.json"] = json.dumps(
            {**QUESTIONS, "object": {**QUESTIONS["object"], "instructions": "Another wording."}})
        after = {s.id: s.hash for s in load_manifest(changed).steps}
        self.assertEqual(before["look"], after["look"])
        self.assertNotEqual(before["gemini"], after["gemini"])

    def test_questions_and_output_fields_must_be_the_same_numbers(self):
        def schema(props):
            return lambda d, f: f.update({"schemas/gemini.json": json.dumps({"type": "object", "properties": props})})
        found = problems(edit(schema({"object": {"type": "number"}, "extra": {"type": "number"}})))
        self.assertIn(("steps.gemini.output", "no output field for the question(s) action"), found)
        self.assertIn(("steps.gemini.output", "no question for the output field(s) extra"), found)
        found = problems(edit(schema({"object": {"type": "string"}, "action": {"type": "number"}})))
        self.assertEqual(found, [("steps.gemini.output",
                                  "'object' should be a number: a decision is answered with one")])

    def test_what_a_decision_step_needs_and_does_not_take(self):
        found = problems(edit(lambda d, f: d["steps"]["gemini"].pop("questions")))
        self.assertEqual(found, [("steps.gemini.questions", "a step with api: decisions needs a questions file")])
        found = problems(edit(lambda d, f: d["steps"]["gemini"].update(questions="questions/none.json")))
        self.assertEqual(found, [("steps.gemini.questions", "no file 'questions/none.json' in the manifest")])
        found = dict(problems(edit(lambda d, f: d["steps"]["gemini"].update(max_tokens=100, repair=True,
                                                                           params={"state": []}))))
        self.assertIn("does not take this", found["steps.gemini.max_tokens"])
        self.assertIn("does not take this", found["steps.gemini.repair"])
        self.assertIn("'state' is set by the engine", found["steps.gemini.params"])

    def test_other_steps_do_not_take_questions_or_an_api(self):
        found = dict(problems(edit(lambda d, f: d["steps"]["look"].update(questions="questions/rubric.json"))))
        self.assertIn("api: chat does not", found["steps.look.questions"])
        found = dict(problems(edit(lambda d, f: d["steps"].update(code={
            "uses": "code", "rows": "look", "entry": "steps/x.py:f", "api": "decisions", "output": {}}))))
        self.assertEqual(found["steps.code.api"], "only model steps take this")
        found = problems(edit(lambda d, f: d["steps"]["look"].update(api="embeddings")))
        self.assertEqual(found[0][0], "steps.look.api")

    def test_a_model_known_to_take_another_api_must_say_so(self):
        found = problems(edit(lambda d, f: d["steps"]["look"].update(model="google/gemini-decision-2")))
        self.assertEqual(found, [("steps.look.api", "google/gemini-decision-2 takes api: decisions, not chat "
                                                    "(see the topic `model_steps`)")])
        self.assertEqual(api_of("google/gemini-decision-2"), "decisions")
        self.assertEqual(api_of("gemini-decision-2"), "decisions")
        self.assertIsNone(api_of("some/observer"))
        # A model nothing is known about may be called either way.
        load_manifest(edit(lambda d, f: d["steps"]["gemini"].update(model="other/decider")))

    def test_the_docs_say_how_and_the_example_loads(self):
        from ambient.jobs.manifest.docs import EXAMPLES, list_topics, read_topic
        m = load_manifest(EXAMPLES["caption-certainty"]["files"])
        self.assertEqual([(s.id, s.api) for s in m.steps if s.uses == "model"], [("certainty", "decisions")])
        about = next(t["about"] for t in list_topics() if t["topic"] == "model_steps")
        self.assertIn("api: decisions", about)
        text = read_topic("model_steps")["text"]
        for said in ("## Models that take another request (`api`)", "questions: questions/rubric.json",
                     "kind `rejected`"):
            self.assertIn(said, text)
        self.assertNotIn("`max_rows`", text.split("**Not taken:**")[1].split("\n")[0])

    def test_every_api_has_a_path_a_relay_can_be_asked_for(self):
        self.assertEqual(PATHS, ("/chat/completions", "/decisions"))
        for api in APIS.values():
            self.assertTrue(api.path.startswith("/"))


class BodyTest(unittest.TestCase):
    def test_the_request_is_the_prompt_then_each_frame_with_its_time(self):
        api = APIS["decisions"]
        body = api.body("google/gemini-decision-2", "Name to check: \"Rinse mug\"",
                        [(0.17, "data:image/jpeg;base64,AAA"), (0.5, "data:image/jpeg;base64,BBB")],
                        {"questions": QUESTIONS}, {"provider": {"order": ["google"]}})
        self.assertEqual(body["model"], "google/gemini-decision-2")
        self.assertEqual(body["questions"], QUESTIONS)
        self.assertEqual(body["provider"], {"order": ["google"]})
        self.assertEqual(body["state"], [
            "Name to check: \"Rinse mug\"",
            "Frame at 0.17 s:", {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA"}},
            "Frame at 0.5 s:", {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,BBB"}}])
        self.assertEqual(frame_parts([(None, "u")]), [{"type": "image_url", "image_url": {"url": "u"}}])

    def test_the_answer_becomes_one_number_a_question(self):
        api = APIS["decisions"]
        files = {"questions": QUESTIONS}
        self.assertEqual(api.output(files, {"answers": {"object": {"noul": 0.0216}, "action": {"noul": 0.9012}},
                                            "usage": {"input_tokens": 11075, "cost": 0.0022}}),
                         {"object": 0.0216, "action": 0.9012})
        self.assertEqual(api.output(files, {"answers": {"object": 0.1, "action": {"p": 1}}}),
                         {"object": 0.1, "action": 1})
        for bad in ({}, {"answers": {"object": {"noul": 0.5}}}, {"answers": {"object": {"noul": "high"},
                                                                             "action": {"noul": 0.1}}}):
            with self.assertRaises(ValueError):
                api.output(files, bad)


def _frame(t: float) -> SimpleNamespace:
    return SimpleNamespace(timestamp=t, frame_url=f"data:image/jpeg;base64,F{t}", frame_file_path=None)


class ServiceTest(unittest.IsolatedAsyncioTestCase):
    """The engine's own call (no relay), against a local stand-in for the provider."""

    async def asyncSetUp(self) -> None:
        self.got: list[dict[str, Any]] = []
        self.replies: list[tuple[int, Any]] = []

        async def decisions(request: web.Request) -> web.Response:
            self.got.append({"auth": request.headers.get("Authorization"), "body": await request.json()})
            status, body = self.replies.pop(0) if self.replies else (
                200, {"answers": {"object": {"noul": 0.02}, "action": {"noul": 0.9}},
                      "usage": {"input_tokens": 11075, "cost": 0.0022}})
            return web.json_response(body, status=status)

        app = web.Application()
        app.router.add_post("/v1/decisions", decisions)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.patch = mock.patch.multiple(settings, llm_base_url=f"http://127.0.0.1:{port}/v1", llm_api_key="sk-test")
        self.patch.start()
        from ambient.jobs.manifest_services import build_services
        self.model = build_services(None, None, None, None).model
        self.options = {"api": "decisions", "api_files": {"questions": QUESTIONS}, "params": {}}

    async def asyncTearDown(self) -> None:
        self.patch.stop()
        await self.runner.cleanup()

    async def test_one_post_with_state_and_questions_and_numbers_back(self):
        answer = await self.model("google/gemini-decision-2", "Name to check", [_frame(0.5)], {}, self.options)
        self.assertEqual(answer.output, {"object": 0.02, "action": 0.9})
        self.assertAlmostEqual(answer.cost_usd, 0.0022)          # the provider's own figure
        self.assertEqual(answer.call["checks"], [{"check": "decisions", "ok": True}])
        self.assertEqual(len(self.got), 1)
        sent = self.got[0]
        self.assertEqual(sent["auth"], "Bearer sk-test")
        self.assertEqual(sent["body"]["state"], ["Name to check", "Frame at 0.5 s:",
                                                 {"type": "image_url", "image_url": {"url": _frame(0.5).frame_url}}])
        self.assertNotIn("messages", sent["body"])
        self.assertNotIn("stream", sent["body"])

    async def test_a_refused_input_fails_the_row_as_rejected_and_is_not_sent_again(self):
        self.replies = [(400, {"error": {"message": "Input blocked: the input image violates the policy"}})]
        with self.assertRaises(ModelCallError) as ctx:
            await self.model("google/gemini-decision-2", "Name to check", [_frame(0.5)], {}, self.options)
        self.assertEqual(ctx.exception.kind, "rejected")
        self.assertIn("HTTP 400", str(ctx.exception))
        self.assertIn("Input blocked", str(ctx.exception))
        self.assertEqual(ctx.exception.call["status"], 400)
        self.assertEqual(len(self.got), 1)

    async def test_a_403_for_a_flagged_input_is_rejected_and_one_about_the_key_is_not(self):
        self.replies = [(403, {"error": {"message": "Your input was flagged", "metadata": {"reasons": ["x"]}}}),
                        (403, {"error": {"message": "Key limit exceeded"}})]
        kinds = []
        for _ in range(2):
            with self.assertRaises(ModelCallError) as ctx:
                await self.model("google/gemini-decision-2", "Name to check", [], {}, self.options)
            kinds.append(ctx.exception.kind)
        self.assertEqual(kinds, ["rejected", "server"])

    async def test_a_busy_provider_is_asked_again(self):
        self.replies = [(503, {"error": {"message": "overloaded"}})]
        with mock.patch("ambient.jobs.manifest_services._AGAIN_DELAYS", (0.0, 0.0)):
            answer = await self.model("google/gemini-decision-2", "Name to check", [], {}, self.options)
        self.assertEqual(answer.output, {"object": 0.02, "action": 0.9})
        self.assertEqual(len(self.got), 2)

    async def test_an_answer_without_a_number_is_a_bad_answer_that_still_costs(self):
        self.replies = [(200, {"answers": {"object": {"noul": 0.5}}, "usage": {"input_tokens": 10, "cost": 0.001}})]
        with self.assertRaises(ModelCallError) as ctx:
            await self.model("google/gemini-decision-2", "Name to check", [], {}, self.options)
        self.assertEqual(ctx.exception.kind, "bad_answer")
        self.assertAlmostEqual(ctx.exception.cost_usd, 0.001)


class RunTest(unittest.IsolatedAsyncioTestCase):
    """A run of the manifest with fake services: what the decision step is given."""

    def services(self, blocked: str | None = None):
        self.calls: list[dict[str, Any]] = []
        self.rows = MemoryRows()

        async def source(video_id: str, layer: str):
            return [{"id": 1, "start": 0.0, "end": 5.7, "text": "Rinse and place coffee jug", "data": {}},
                    {"id": 2, "start": 5.7, "end": 10.4, "text": "Rinse red lid", "data": {}}]

        async def frames(video_id, start, end, fps, max_side, n):
            return [_frame(start + i) for i in range(n)]

        async def model(model_id: str, text: str, frame_list: list, schema: dict, options: dict) -> ModelAnswer:
            self.calls.append({"model": model_id, "text": text, "frames": len(frame_list), "options": options})
            if not options.get("api"):
                return ModelAnswer({"report": "rinses a beige mug"}, 0.01)
            if blocked and blocked in text:
                raise ModelCallError("rejected", "HTTP 400 from openrouter.ai: Input blocked", 0.0)
            return ModelAnswer({"object": 0.02, "action": 0.9}, 0.002)

        async def publish(video_id, layer, rows, src):
            raise AssertionError("nothing is published")

        return Services(rows=self.rows, source=source, frames=frames, model=model, publish=publish)

    async def test_the_decision_step_gets_its_api_its_questions_and_a_prompt_without_the_json_line(self):
        executor = ManifestExecutor(self.services())
        result = await executor.run({"executor": "manifest", "manifest": FILES}, "v1", 1)
        self.assertEqual(result.output["steps"]["gemini"]["ok"], 2)
        chat = [c for c in self.calls if c["model"] == "some/observer"]
        decide = [c for c in self.calls if c["model"] == "google/gemini-decision-2"]
        self.assertEqual((len(chat), len(decide)), (2, 2))
        self.assertIn("Answer with one JSON object", chat[0]["text"])
        self.assertNotIn("api", chat[0]["options"])
        first = next(c for c in decide if "coffee jug" in c["text"])
        self.assertEqual(first["options"]["api"], "decisions")
        self.assertEqual(first["options"]["api_files"], {"questions": QUESTIONS})
        self.assertIn('Name to check: "Rinse and place coffee jug"', first["text"])
        self.assertIn("Report of the other observer: rinses a beige mug", first["text"])
        self.assertNotIn("Answer with one JSON object", first["text"])
        self.assertEqual(first["frames"], 4)
        kept = [r for r in self.rows.rows.values() if r["step"] == "gemini"]
        self.assertEqual({json.dumps(r["output"], sort_keys=True) for r in kept},
                         {'{"action": 0.9, "object": 0.02}'})
        record = next(c for c in self.rows.kept_calls.values() if c["step"] == "gemini")
        self.assertEqual(record["request"]["settings"]["api"], "decisions")
        self.assertEqual((record["request"]["kind"], record["request"]["system"]), ("decisions", None))
        self.assertEqual(record["request"]["settings"]["questions"], QUESTIONS)

    async def test_a_rejected_row_fails_alone_and_the_run_does_not_try_the_video_again(self):
        executor = ManifestExecutor(self.services(blocked="Rinse red lid"))
        with self.assertRaises(RowsFailed) as ctx:
            await executor.run({"executor": "manifest", "manifest": FILES}, "v1", 1)
        self.assertEqual(ctx.exception.kind, "rows_rejected")       # not "rows_failed": no retry by itself
        tally = ctx.exception.summary["steps"]["gemini"]
        self.assertEqual((tally["ok"], tally["failed"]), (1, 1))
        failed = next(r for r in self.rows.rows.values() if r["step"] == "gemini" and r["state"] == "failed")
        self.assertEqual(failed["error_kind"], "rejected")
        # A second try in the same run leaves the rejected row as it is.
        before = len(self.calls)
        with self.assertRaises(RowsFailed):
            await executor.run({"executor": "manifest", "manifest": FILES}, "v1", 2)
        self.assertEqual(len(self.calls), before)


if __name__ == "__main__":
    unittest.main()
