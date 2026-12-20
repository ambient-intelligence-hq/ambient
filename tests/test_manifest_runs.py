"""Running a manifest on videos: the `manifest` executor with fake services
(no model, no video), and once through the jobs worker against a real Postgres
when one is reachable."""
from __future__ import annotations

import asyncio
import json
import os
import re
import unittest
import uuid
from pathlib import Path
from typing import Any

from ambient.jobs.executors import ItemError
from ambient.jobs.manifest import read_folder
from ambient.jobs.manifest_run import (
    ManifestExecutor,
    ModelAnswer,
    ModelCallError,
    RowsFailed,
    Services,
    source_rows,
)

EGO = Path(__file__).parent / "fixtures" / "manifests" / "ego-coach"


def _expect(text: str) -> str:
    m = re.search(r"\[(\w+)\]", text)
    return m.group(1) if m else "followed"


def annotations_for(video_id: str) -> list[dict[str, Any]]:
    """Four source rows. The status the fake model gives a row is written in its
    request, in brackets."""
    reqs = [("Pick up the knife [followed]", "dataset", None),
            ("Close the lid [not_followed]", "dataset", None),
            ("Pour the water [not_yet]", "dataset", None),
            ("Wash the cup [not_followed]", "model", "followed")]
    out = []
    for i, (req, origin, ref) in enumerate(reqs):
        data = {"request": req, "decision": "speak", "plan": ["pick knife", "close lid", "pour water"],
                "line": f"Now {req.split(' [')[0].lower()}", "origin": origin}
        if ref:
            data["reference_status"] = ref
        out.append({"id": i + 1, "start": 10.0 * i, "end": 10.0 * i, "text": req, "data": data})
    return out


class MemoryRows:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.kept_calls: dict[str, dict[str, Any]] = {}

    async def get_step_rows(self, step_hash: str, row_ids: list[str]) -> dict[str, dict[str, Any]]:
        return {rid: dict(self.rows[(step_hash, rid)]) for rid in row_ids if (step_hash, rid) in self.rows}

    async def put_step_rows(self, rows: list[dict[str, Any]]) -> None:
        for r in rows:
            key = (r["step_hash"], r["row_id"])
            old = self.rows.get(key)
            if old is not None and old["state"] != "failed":
                continue
            self.rows[key] = {**r, "attempts": (old["attempts"] + 1) if old else 1,
                              "call_ids": (old["call_ids"] if old else []) + list(r.get("call_ids") or [])}

    async def put_calls(self, calls: list[dict[str, Any]]) -> None:
        for c in calls:
            self.kept_calls[c["call_id"]] = c


class Fakes:
    """Fake services. `calls` counts model calls by step; `fail` and
    `bad_once` make some calls go wrong."""

    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.files = files or read_folder(EGO)
        self.rows = MemoryRows()
        self.calls: dict[str, int] = {}
        self.frames_asked: list[tuple] = []
        self.published: dict[tuple[str, str], tuple[list, dict]] = {}
        self.stale: dict[tuple[str, str], dict] = {}
        self.fail: dict[str, str] = {}          # step -> error kind, for every call
        self.fail_text: dict[tuple[str, str], str] = {}   # (step, text in the prompt) -> error kind
        self.bad_once: set[str] = set()         # steps whose first answer breaks the schema
        self.bad: set[str] = set()              # steps whose every answer breaks the schema
        self.options: dict[str, dict] = {}      # step -> the options of its last call
        self.sent: dict[str, int] = {}          # step -> frames in its last call
        self.takes: int | None = None           # frames the model takes in one request
        self.missing_rows_in_group = False
        self.videos = {"v1", "v2"}

    @staticmethod
    def step_of(text: str) -> str:
        for prefix, step in [("Describe", "see"), ("The user was asked", "check"), ("The first look", "recover"),
                             ("Without looking ahead", "follow"), ("Reword", "reword")]:
            if text.startswith(prefix):
                return step
        raise AssertionError(text[:80])

    def services(self) -> Services:
        async def source(video_id: str, layer: str):
            if video_id not in self.videos:
                raise FileNotFoundError(video_id)
            assert layer == "decisions"
            return annotations_for(video_id)

        async def frames(video_id, start, end, fps, max_side, n):
            self.frames_asked.append((video_id, start, end, fps, n))
            return [f"frame@{start}"] * n

        async def model(model_id: str, text: str, frame_list: list, schema: dict, options: dict) -> ModelAnswer:
            step = self.step_of(text)
            self.calls[step] = self.calls.get(step, 0) + 1
            self.options[step] = options
            self.sent[step] = len(frame_list)
            await asyncio.sleep(0)
            if step in self.fail:
                raise ModelCallError(self.fail[step], f"{self.fail[step]} from the provider", cost_usd=0.001)
            for (where, needle), kind in self.fail_text.items():
                if where == step and needle in text:
                    raise ModelCallError(kind, f"{kind} from the provider", cost_usd=0.001)
            if step in self.bad_once or step in self.bad:
                self.bad_once.discard(step)
                return ModelAnswer({"nonsense": True}, 0.01, call={
                    "finish_reason": "stop", "usage": {"completion_tokens": 7}, "answer": '{"nonsense": true}',
                    "thinking": "hm", "checks": [{"check": "json", "ok": True}]})
            if step == "see":
                return ModelAnswer({"line": "hands on the counter"}, 0.01)
            if step in ("check", "recover"):
                status = _expect(text)
                if step == "recover":
                    status = "underway"
                    return ModelAnswer({"status": status, "reason": "second look", "recovery_line": "Try again"}, 0.02)
                return ModelAnswer({"status": status, "reason": "first look"}, 0.01)
            if step == "follow":
                return ModelAnswer({"status": "moved_on", "reason": "went to the next step"}, 0.01)
            listing = json.loads(text.split("in time order:\n", 1)[1].split("\n\nAnswer with", 1)[0])
            rows = [{"row_id": r["row_id"], "line": r["source.line"] + " carefully"} for r in listing]
            if self.missing_rows_in_group:
                rows = rows[1:]
            return ModelAnswer({"rows": rows}, 0.03)

        async def publish(video_id, layer, rows, src):
            self.published[(video_id, layer)] = (rows, src)

        async def stale(video_id, layer, note):
            self.stale[(video_id, layer)] = note

        fit = (lambda model_id, fs: fs[:self.takes]) if self.takes else None
        return Services(rows=self.rows, source=source, frames=frames, model=model, publish=publish, fit=fit,
                        stale=stale)

    def spec(self) -> dict[str, Any]:
        return {"executor": "manifest", "manifest": self.files, "calls_per_video": 4}


class ExecutorTest(unittest.IsolatedAsyncioTestCase):
    async def run_video(self, fakes: Fakes, video="v1", executor=None, attempt=1):
        executor = executor or ManifestExecutor(fakes.services())
        return await executor.run(fakes.spec(), video, attempt)

    async def summary(self, fakes: Fakes, video="v1", executor=None, attempt=1) -> dict:
        """The per-step counts, whether or not some rows failed."""
        try:
            return (await self.run_video(fakes, video, executor, attempt)).output
        except RowsFailed as exc:
            return {**exc.summary, "raised": exc.kind}

    async def test_a_video_goes_through_every_step_and_publishes(self):
        f = Fakes()
        result = await self.run_video(f)
        out = result.output
        self.assertEqual(out["rows"], 4)
        steps = out["steps"]
        self.assertEqual(steps["see"]["ok"], 4)
        self.assertEqual(steps["check"]["ok"], 4)
        self.assertEqual(steps["recover"]["ok"], 2)           # only the two not_followed rows
        # recover's "underway" wins on both not_followed rows, so status keeps all four
        self.assertEqual((steps["status"]["ok"], steps["status"]["dropped"]), (4, 0))
        self.assertEqual(steps["follow"]["ok"], 1)            # only not_yet is left for follow
        self.assertEqual(steps["coach"]["ok"], 4)
        self.assertEqual(f.calls, {"see": 4, "check": 4, "recover": 2, "follow": 1, "reword": 1})
        self.assertAlmostEqual(result.cost_usd, 4 * 0.01 + 4 * 0.01 + 2 * 0.02 + 0.01 + 0.03)
        rows, src = f.published[("v1", "coach")]
        self.assertEqual(len(rows), 4)
        self.assertEqual([r["start"] for r in rows], [0.0, 10.0, 20.0, 30.0])
        self.assertTrue(all(r["text"].endswith("carefully") for r in rows))
        self.assertEqual(rows[2]["data"]["status"], "moved_on")
        self.assertEqual(rows[1]["data"]["status"], "underway")
        self.assertEqual((src["manifest"], src["step"]), ("ego-coach", "coach"))

    async def test_a_row_waits_for_an_answer_it_reads_that_failed(self):
        # status reads recover. If recover fails on row 4, status must not decide row 4 from
        # check alone (that would drop it, and the drop would be reused once recover answers).
        f = Fakes()
        f.fail_text[("recover", "about 30.0s")] = "server"    # recover fails only for row 4
        out = await self.summary(f)
        self.assertTrue(out["raised"])                        # a failed row: the video is not done
        self.assertEqual(out["steps"]["recover"]["failed"], 1)
        st = out["steps"]["status"]
        self.assertEqual((st["ok"], st["dropped"], st["waiting"]), (3, 0, 1))
        self.assertEqual(out["steps"]["decision"]["waiting"], 1)  # and so does everything after it,
        self.assertEqual(out["steps"]["reword"]["waiting"], 4)    # a group step: the whole video
        self.assertEqual(out["steps"]["coach"]["waiting"], 4)
        self.assertNotIn(("v1", "coach"), f.published)        # a part is not published
        f.fail_text.clear()
        result = await self.run_video(f)
        steps = result.output["steps"]
        # recover's "underway" now reaches status: row 4 is kept, and published with the rest
        self.assertEqual((steps["status"]["ok"], steps["status"]["reused"], steps["status"]["dropped"]), (4, 3, 0))
        self.assertEqual(len(f.published[("v1", "coach")][0]), 4)

    async def test_running_again_calls_no_model(self):
        f = Fakes()
        executor = ManifestExecutor(f.services())
        await self.run_video(f, executor=executor)
        f.calls.clear()
        result = await self.run_video(f, executor=executor)
        self.assertEqual(f.calls, {})
        self.assertEqual(result.cost_usd, 0)
        self.assertEqual(result.output["steps"]["see"]["reused"], 4)

    async def test_a_new_reword_prompt_reruns_only_reword(self):
        f = Fakes()
        await self.run_video(f)
        f.calls.clear()
        f.files = {**f.files, "prompts/reword.md": "Reword each coach line, shorter."}
        await self.run_video(f)
        self.assertEqual(f.calls, {"reword": 1})

    async def test_a_failed_row_is_kept_out_and_tried_again_next_time(self):
        f = Fakes()
        f.fail["recover"] = "server"
        out = await self.summary(f)
        self.assertEqual(out["steps"]["recover"]["failed"], 2)
        self.assertEqual(out["failed_rows"], 2)
        # status runs on the rows recover had nothing to do with, and waits on the two it failed
        st = out["steps"]["status"]
        self.assertEqual((st["ok"], st["dropped"], st["waiting"]), (2, 0, 2))
        del f.fail["recover"]
        f.calls.clear()
        result = await self.run_video(f)
        self.assertEqual(f.calls["recover"], 2)
        self.assertNotIn("see", f.calls)
        self.assertEqual(result.output["failed_rows"], 0)

    async def test_failed_rows_run_again_on_every_attempt_at_the_video(self):
        f = Fakes()
        f.fail["see"] = "server"
        for _ in range(3):
            await self.summary(f)
        self.assertEqual(f.calls["see"], 3 * 4)               # the job's max_attempts bounds this
        del f.fail["see"]
        f.calls.clear()
        out = await self.summary(f)                           # e.g. a new run after a fix
        self.assertEqual((f.calls["see"], out["failed_rows"]), (4, 0))

    async def test_a_rate_limit_ends_the_item_and_keeps_finished_rows(self):
        f = Fakes()
        f.fail["check"] = "rate_limit"
        with self.assertRaises(ItemError) as ctx:
            await self.run_video(f)
        self.assertEqual(ctx.exception.kind, "rate_limit")
        self.assertGreater(ctx.exception.cost_usd, 0)
        del f.fail["check"]
        f.calls.clear()
        await self.run_video(f)
        self.assertNotIn("see", f.calls)                      # see's rows were kept
        self.assertEqual(f.calls["check"], 4)

    async def test_the_spend_cap_holds_the_item(self):
        f = Fakes()
        f.fail["see"] = "spend_cap"
        with self.assertRaises(ItemError) as ctx:
            await self.run_video(f)
        self.assertEqual(ctx.exception.kind, "spend_cap")
        self.assertEqual(f.rows.rows, {})                     # nothing recorded as failed

    async def test_an_answer_that_breaks_the_schema_is_recorded_not_asked_again(self):
        f = Fakes()
        f.bad.add("see")
        out = await self.summary(f)
        self.assertEqual(f.calls["see"], 4)                   # one call a row, no second ask
        self.assertEqual(out["steps"]["see"]["failed"], 4)
        # An answer came and failed a check: the run does not try the video again by itself.
        self.assertEqual(out["raised"], "rows_rejected")
        await self.summary(f, attempt=2)                      # even if something else made it try again
        self.assertEqual(f.calls["see"], 4)
        f.bad.clear()
        await self.run_video(f)                               # a new run does
        self.assertEqual(f.calls["see"], 8)

    async def test_rows_with_no_answer_are_tried_again_in_the_run(self):
        f = Fakes()
        f.fail["see"] = "timeout"
        out = await self.summary(f)
        self.assertEqual(out["raised"], "rows_failed")        # retryable
        await self.summary(f, attempt=2)
        self.assertEqual(f.calls["see"], 8)

    async def test_repair_is_a_setting_of_the_step(self):
        f = Fakes()
        f.files = {**f.files, "manifest.yaml": f.files["manifest.yaml"].replace("defaults:", "defaults:\n  repair: true")}
        f.bad_once.add("see")
        result = await self.run_video(f)
        self.assertEqual(result.output["steps"]["see"]["ok"], 4)
        self.assertEqual(f.calls["see"], 5)
        row = next(r for r in f.rows.rows.values() if r["step"] == "see" and len(r["call_ids"]) == 2)
        first, second = (f.rows.kept_calls[c] for c in row["call_ids"])
        self.assertEqual(first["checks"][-1]["ok"], False)
        self.assertIn("did not match the schema", second["request"]["prompt"]["text"])

    async def test_every_call_is_kept_with_what_was_sent_and_what_came_back(self):
        f = Fakes()
        f.bad.add("follow")
        f.takes = 3
        await self.summary(f)
        row = next(r for r in f.rows.rows.values() if r["step"] == "follow")
        self.assertEqual((row["state"], row["error_kind"]), ("failed", "bad_answer"))
        call = f.rows.kept_calls[row["call_ids"][0]]
        self.assertEqual(call["row_ids"], [row["row_id"]])
        req = call["request"]
        self.assertTrue(req["prompt"]["text"].startswith("Without looking ahead"))
        self.assertIn("3 of the", req["prompt"]["text"])     # the thinning is in the prompt, and recorded
        self.assertEqual((req["frames"]["sent"], f.sent["follow"]), (3, 3))
        self.assertGreater(req["frames"]["taken"], 3)
        self.assertEqual(req["settings"]["max_tokens"], 4000)
        self.assertTrue(req["system"].startswith("You annotate video"))
        # What came back is kept as it came; the engine adds which check failed, nothing more.
        self.assertEqual(call["response"]["finish_reason"], "stop")
        self.assertEqual(call["response"]["answer"]["text"], '{"nonsense": true}')
        self.assertEqual(call["response"]["thinking"]["text"], "hm")
        self.assertEqual([c["check"] for c in call["checks"]], ["json", "schema"])
        self.assertFalse(call["checks"][1]["ok"])
        # One group call is one record, shared by its rows.
        f = Fakes()
        await self.run_video(f)
        reword = [r for r in f.rows.rows.values() if r["step"] == "reword"]
        self.assertEqual(len({tuple(r["call_ids"]) for r in reword}), 1)
        self.assertEqual(len(f.rows.kept_calls[reword[0]["call_ids"][0]]["row_ids"]), len(reword))

    async def test_a_steps_settings_reach_its_call_and_change_only_its_hash(self):
        f = Fakes()
        before = {s.id: s.hash for s in ManifestExecutor(f.services()).manifest(f.spec()).steps}
        f.files = {**f.files, "prompts/system.md": "Be terse.",
                   "manifest.yaml": f.files["manifest.yaml"].replace(
                       "    group: video", "    group: video\n    max_tokens: 12000\n    thinking: false\n"
                       "    temperature: 0.2\n    params: {top_p: 0.9}\n    system: prompts/system.md")}
        after = {s.id: s.hash for s in ManifestExecutor(f.services()).manifest(f.spec()).steps}
        self.assertEqual({k for k in before if before[k] != after[k]}, {"reword", "coach"})
        await self.run_video(f)
        self.assertEqual(f.options["reword"], {"system": "Be terse.", "max_tokens": 12000, "thinking": False,
                                               "temperature": 0.2, "params": {"top_p": 0.9}})
        self.assertEqual((f.options["see"]["max_tokens"], f.options["see"]["thinking"]), (4000, True))

    async def test_frames_max_limits_what_is_taken(self):
        f = Fakes()
        f.files = {**f.files, "manifest.yaml": f.files["manifest.yaml"].replace("fps: 2,", "fps: 2, max: 5,")}
        await self.run_video(f)
        self.assertTrue(all(a[4] <= 5 for a in f.frames_asked))

    async def test_preview_shows_the_request_and_calls_nothing(self):
        f = Fakes()
        executor = ManifestExecutor(f.services())
        await self.run_video(f, executor=executor)
        f.calls.clear()
        kept = dict(f.rows.rows)
        out = await executor.probe(f.spec(), "v1", "follow")
        self.assertEqual(f.calls, {})
        self.assertEqual((out["rows_selected"], len(out["row_ids"])), (1, 1))
        self.assertTrue(out["request"]["prompt"]["text"].startswith("Without looking ahead"))
        self.assertEqual(out["settings"]["max_tokens"], 4000)
        self.assertEqual(out["earlier_steps"]["status"]["ok"], 4)
        # A group step: the rows of one call
        out = await executor.probe(f.spec(), "v1", "reword")
        self.assertEqual(len(out["row_ids"]), 4)
        self.assertIn("in time order", out["request"]["prompt"]["text"])
        # A code step: the rows it would be given
        out = await executor.probe(f.spec(), "v1", "status")
        self.assertEqual(len(out["input"]), 4)
        self.assertIn("check.status", out["input"][0])
        self.assertEqual(f.rows.rows, kept)

    async def test_try_runs_one_step_from_unsaved_files_and_keeps_nothing(self):
        f = Fakes()
        executor = ManifestExecutor(f.services())
        await self.run_video(f, executor=executor)
        f.calls.clear()
        kept, kept_calls = dict(f.rows.rows), dict(f.rows.kept_calls)
        # An edited prompt, not saved anywhere: earlier steps' rows are still found (same hashes).
        files = {**f.files, "prompts/reword.md": "Reword each coach line, shorter."}
        out = await executor.probe({**f.spec(), "manifest": files}, "v1", "reword", call=True)
        self.assertEqual(f.calls, {"reword": 1})
        self.assertEqual([r["state"] for r in out["rows"]], ["ok"] * 4)
        self.assertEqual(len(out["calls"]), 1)
        self.assertTrue(out["calls"][0]["request"]["prompt"]["text"].startswith("Reword each coach line, shorter."))
        self.assertAlmostEqual(out["cost_usd"], 0.03)
        self.assertEqual((f.rows.rows, f.rows.kept_calls), (kept, kept_calls))
        # A step whose earlier steps have nothing recorded for the video: said, not guessed
        out = await executor.probe(f.spec(), "v2", "follow", call=True)
        self.assertEqual((out["rows_selected"], out["earlier_steps"]["status"]["ok"]), (0, 0))
        self.assertNotIn("calls", out)

    async def test_group_rows_missing_from_the_answer_fail(self):
        f = Fakes()
        f.missing_rows_in_group = True
        out = await self.summary(f)
        self.assertEqual(out["steps"]["reword"]["failed"], 1)
        # coach waits for that row rather than keep the source line for good
        self.assertEqual((out["steps"]["coach"]["ok"], out["steps"]["coach"]["waiting"]), (3, 1))
        self.assertNotIn(("v1", "coach"), f.published)
        f.missing_rows_in_group = False
        f.calls.clear()
        result = await self.run_video(f)
        self.assertEqual(f.calls, {"reword": 1})
        rows, _ = f.published[("v1", "coach")]
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(r["text"].endswith("carefully") for r in rows))
        self.assertEqual(result.output["failed_rows"], 0)

    async def test_group_steps_split_at_max_rows(self):
        f = Fakes()
        f.files = {**f.files, "manifest.yaml": f.files["manifest.yaml"].replace("max_rows: 80", "max_rows: 2")}
        await self.run_video(f)
        self.assertEqual(f.calls["reword"], 2)

    async def test_frames_follow_each_steps_window(self):
        f = Fakes()
        await self.run_video(f)
        windows = {(a[1], a[2]) for a in f.frames_asked if a[1] == 2.0 or a[1] == 0.0}
        self.assertIn((0.0, 0.5), windows)                    # see: 8 s before t=0, at least one frame
        self.assertIn((0.0, 8.0), windows)                    # check: 8 s after t=0
        asked = [a for a in f.frames_asked if a[1] == 12.0]
        self.assertTrue(asked and all(a[3] == 2.0 for a in asked))

    async def test_nothing_is_published_over_a_good_layer_when_every_row_fails(self):
        f = Fakes()
        await self.run_video(f)
        good = f.published[("v1", "coach")]
        self.assertEqual(f.stale, {})
        # A new version where check (which every later step takes its rows from) fails on every row.
        f.files = {**f.files, "prompts/check.md": f.files["prompts/check.md"] + "\nBe brief."}
        f.fail["check"] = "server"
        try:
            await ManifestExecutor(f.services()).run({**f.spec(), "_run_id": "run_v2"}, "v1", 1)
        except RowsFailed as exc:
            out = {**exc.summary, "raised": exc.kind}
        self.assertTrue(out["raised"])
        self.assertIs(f.published[("v1", "coach")], good)
        # ...but the rows that stay say this run could not replace them, and why.
        note = f.stale[("v1", "coach")]
        self.assertEqual((note["run_id"], note["error_kinds"], note["step"]), ("run_v2", ["server"], "coach"))
        self.assertGreater(note["rows_not_settled"], 0)

    async def test_a_missing_video_fails_the_item(self):
        with self.assertRaises(ItemError) as ctx:
            await self.run_video(Fakes(), video="nope")
        self.assertEqual(ctx.exception.kind, "missing")

    def test_row_ids_are_stable_and_distinct(self):
        anns = annotations_for("v1") + [{"id": 9, "start": 0.0, "end": 0.0, "text": "again", "data": {}}]
        a = [r.id for r in source_rows("v1", "decisions", anns)]
        b = [r.id for r in source_rows("v1", "decisions", list(reversed(anns)))]
        self.assertEqual(a, b)
        self.assertEqual(len(set(a)), len(a))
        self.assertNotEqual(a, [r.id for r in source_rows("v2", "decisions", anns)])


PG = os.environ.get("TEST_DATABASE_URL")


class WorkerTest(unittest.IsolatedAsyncioTestCase):
    """The executor under the jobs worker, with the real JobStore."""

    async def asyncSetUp(self) -> None:
        from ambient.config import settings
        from ambient.jobs.store import JobStore
        dsn = PG or settings.database_url
        try:
            import asyncpg
            self.admin = await asyncpg.connect(dsn, timeout=2)
        except Exception as exc:
            self.skipTest(f"no Postgres: {exc}")
        self.schema = f"manifest_test_{uuid.uuid4().hex[:10]}"
        self.store = JobStore(dsn, schema=self.schema)
        await self.store.connect()

    async def asyncTearDown(self) -> None:
        await self.store.close()
        await self.admin.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        await self.admin.close()

    async def test_a_run_over_videos(self):
        from ambient.jobs.manifest import recipe_spec
        from ambient.jobs.worker import work

        f = Fakes()
        f.videos = {"v1", "v2", "v3"}
        f.rows = self.store                                   # step rows in Postgres
        spec = recipe_spec(f.files)
        version = await self.store.save_recipe("ego-coach", spec)
        run_id = await self.store.create_run("ego-coach", version, ["v1", "v2", "v3", "gone"], concurrency=2,
                                             budget_usd=5.0, kind="full")
        executor = ManifestExecutor(f.services())
        self.assertEqual(await work(self.store, run_id, executor=executor, poll_seconds=0.05), "done")
        p = await self.store.progress(run_id)
        self.assertEqual((p["done"], p["failed"]), (3, 1))
        self.assertAlmostEqual(p["spent"], 3 * (0.08 + 0.04 + 0.01 + 0.03), places=6)
        self.assertEqual(len(f.published), 3)
        coach_hash = next(s["hash"] for s in spec["steps"] if s["id"] == "coach")
        counts = await self.store.step_row_counts([coach_hash])
        self.assertEqual(counts[coach_hash], {"ok": 12})
        # A second run of the same version on the same videos calls no model.
        f.calls.clear()
        run2 = await self.store.create_run("ego-coach", version, ["v1"], concurrency=1, budget_usd=1.0,
                                           kind="full", reuse=False)
        await work(self.store, run2, executor=executor, poll_seconds=0.05)
        self.assertEqual(f.calls, {})
        # The rows of one run, per step, with their times.
        counts = await self.store.run_step_counts(run2, [coach_hash])
        self.assertEqual(counts[coach_hash]["ok"], 4)
        # All four were made by the first run: this one reused them and paid nothing.
        self.assertEqual((counts[coach_hash]["new"], counts[coach_hash]["reused"]), (0, 4))
        self.assertEqual(counts[coach_hash]["cost_usd"], 0.0)
        first = (await self.store.run_step_counts(run_id, [coach_hash]))[coach_hash]
        self.assertEqual((first["new"], first["reused"], first["reused_cost_usd"]), (12, 0, 0.0))
        # What those rows cost when the first run made them stays visible, apart.
        self.assertAlmostEqual(counts[coach_hash]["reused_cost_usd"] * 3, first["cost_usd"], places=6)
        rows = await self.store.run_step_rows(run2, coach_hash)
        self.assertEqual([r["start_s"] for r in rows], [0.0, 10.0, 20.0, 30.0])
        self.assertTrue(all(r["video_id"] == "v1" for r in rows))

    async def test_a_trial_run_does_not_publish(self):
        from ambient.jobs.manifest import recipe_spec
        from ambient.jobs.worker import work

        f = Fakes()
        f.rows = self.store
        version = await self.store.save_recipe("ego-coach", recipe_spec(f.files))
        run_id = await self.store.create_run("ego-coach", version, ["v1"], concurrency=1, budget_usd=1.0,
                                             kind="trial")
        self.assertEqual(await work(self.store, run_id, executor=ManifestExecutor(f.services()),
                                    poll_seconds=0.05), "done")
        self.assertEqual(f.published, {})
        item = (await self.store.list_items(run_id))[0]
        self.assertEqual(item["output"]["published"], [])

    async def test_failed_rows_are_replaced_but_ok_rows_never_are(self):
        row = {"step_hash": "h", "row_id": "r", "video_id": "v", "step": "s", "manifest": "m",
               "state": "failed", "output": None, "error_kind": "server", "error": "x", "cost_usd": 0.1}
        await self.store.put_step_rows([row])
        await self.store.put_step_rows([{**row, "state": "ok", "output": {"a": 1}, "error": None}])
        await self.store.put_step_rows([{**row, "state": "ok", "output": {"a": 2}}])
        got = (await self.store.get_step_rows("h", ["r"]))["r"]
        self.assertEqual((got["state"], got["output"], got["attempts"]), ("ok", {"a": 1}, 2))
        self.assertAlmostEqual(got["cost_usd"], 0.2)


if __name__ == "__main__":
    unittest.main()


class ServicesHelpersTest(unittest.TestCase):
    def test_answers_with_thinking_or_fences_still_parse(self):
        from ambient.jobs.manifest_services import _parse_json
        want = {"status": "not_followed", "reason": "no"}
        for text in ['{"status": "not_followed", "reason": "no"}',
                     '{\n  "status": "not_followed",\n  "reason": "no"\n}<think>\nThe task: {braces} here',
                     '<think>first I look {x}</think>\n{"status": "not_followed", "reason": "no"}',
                     '```json\n{"status": "not_followed", "reason": "no"}\n```',
                     'Sure: {"status": "not_followed", "reason": "no"} hope that helps']:
            self.assertEqual(_parse_json(text), want, text[:40])
        with self.assertRaises(ModelCallError):
            _parse_json("<think>no answer at all")

    def test_a_cut_off_answer_comes_back_with_its_facts(self):
        from unittest import mock
        from ambient.jobs.manifest_services import build_services

        seen = {}

        async def stream(**kwargs):
            seen.update(kwargs)
            yield {"choices": [{"delta": {"reasoning": "Let me look at each row in turn " * 40}}]}
            yield {"choices": [{"delta": {}, "finish_reason": "length"}]}
            yield {"choices": [], "usage": {"prompt_tokens": 900, "completion_tokens": 4000}}

        model = build_services(None, None, None, None).model
        options = {"system": "Be terse.", "max_tokens": 4000, "thinking": True, "temperature": 0.3,
                   "params": {"top_p": 0.9}}
        with mock.patch("ambient.server.llm_client.stream_chat_completion", stream):
            with self.assertRaises(ModelCallError) as ctx:
                asyncio.run(model("some-model", "Reword these.", [], {"type": "object"}, options))
        self.assertEqual(seen["max_tokens"], 4000)
        self.assertEqual(seen["messages"][0], {"role": "system", "content": "Be terse."})
        self.assertEqual(seen["extra_body"], {"temperature": 0.3, "top_p": 0.9})
        # No diagnosis: the kind says which check failed, the call says what came back.
        self.assertEqual(ctx.exception.kind, "bad_answer")
        call = ctx.exception.call
        self.assertEqual((call["finish_reason"], call["usage"]["completion_tokens"], call["answer"]),
                         ("length", 4000, ""))
        self.assertTrue(call["thinking"].startswith("Let me look"))
        self.assertEqual(call["checks"], [{"check": "json", "ok": False, "message": str(ctx.exception)}])

    def test_frames_are_thinned_to_the_models_limits(self):
        from types import SimpleNamespace
        from ambient.jobs.manifest_services import fit_frames
        frames = [SimpleNamespace(frame_url="data:" + "x" * 100, timestamp=i) for i in range(16)]
        self.assertEqual([f.timestamp for f in fit_frames(frames, 3, None)], [0, 8, 15])
        self.assertEqual(len(fit_frames(frames, 100, None)), 16)
        self.assertEqual([f.timestamp for f in fit_frames(frames, 1, None)], [8])
        self.assertLessEqual(sum(len(f.frame_url) for f in fit_frames(frames, 100, 500)), 500)
