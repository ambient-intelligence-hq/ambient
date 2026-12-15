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

    async def get_step_rows(self, step_hash: str, row_ids: list[str]) -> dict[str, dict[str, Any]]:
        return {rid: dict(self.rows[(step_hash, rid)]) for rid in row_ids if (step_hash, rid) in self.rows}

    async def put_step_rows(self, rows: list[dict[str, Any]]) -> None:
        for r in rows:
            key = (r["step_hash"], r["row_id"])
            old = self.rows.get(key)
            if old is not None and old["state"] != "failed":
                continue
            self.rows[key] = {**r, "attempts": (old["attempts"] + 1) if old else 1}


class Fakes:
    """Fake services. `calls` counts model calls by step; `fail` and
    `bad_once` make some calls go wrong."""

    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.files = files or read_folder(EGO)
        self.rows = MemoryRows()
        self.calls: dict[str, int] = {}
        self.frames_asked: list[tuple] = []
        self.published: dict[tuple[str, str], tuple[list, dict]] = {}
        self.fail: dict[str, str] = {}          # step -> error kind, for every call
        self.fail_text: dict[tuple[str, str], str] = {}   # (step, text in the prompt) -> error kind
        self.bad_once: set[str] = set()         # steps whose first answer breaks the schema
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

        async def model(model_id: str, text: str, frame_list: list, schema: dict) -> ModelAnswer:
            step = self.step_of(text)
            self.calls[step] = self.calls.get(step, 0) + 1
            await asyncio.sleep(0)
            if step in self.fail:
                raise ModelCallError(self.fail[step], f"{self.fail[step]} from the provider", cost_usd=0.001)
            for (where, needle), kind in self.fail_text.items():
                if where == step and needle in text:
                    raise ModelCallError(kind, f"{kind} from the provider", cost_usd=0.001)
            if step in self.bad_once:
                self.bad_once.discard(step)
                return ModelAnswer({"nonsense": True}, 0.01)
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

        return Services(rows=self.rows, source=source, frames=frames, model=model, publish=publish)

    def spec(self) -> dict[str, Any]:
        return {"executor": "manifest", "manifest": self.files, "calls_per_video": 4}


class ExecutorTest(unittest.IsolatedAsyncioTestCase):
    async def run_video(self, fakes: Fakes, video="v1", executor=None):
        executor = executor or ManifestExecutor(fakes.services())
        return await executor.run(fakes.spec(), video, 0)

    async def summary(self, fakes: Fakes, video="v1", executor=None) -> dict:
        """The per-step counts, whether or not some rows failed."""
        try:
            return (await self.run_video(fakes, video, executor)).output
        except RowsFailed as exc:
            return {**exc.summary, "raised": True}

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

    async def test_rows_built_on_model_lines_need_the_reference_to_agree(self):
        # The fourth row came from the model and its reference coach says "followed". With recover's
        # "underway" it is kept (previous test). If recover fails on it, check's "not_followed"
        # stands, the reference disagrees, and status drops the row.
        f = Fakes()
        f.fail_text[("recover", "about 30.0s")] = "server"    # recover fails only for row 4
        out = await self.summary(f)
        self.assertTrue(out["raised"])                        # a failed row: the video is not done
        self.assertEqual(out["steps"]["recover"]["failed"], 1)
        self.assertEqual(out["steps"]["status"]["dropped"], 1)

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
        # status still runs on every check row; recover's fields are absent, so check's
        # not_followed stands and the model-built row without the reference's agreement drops
        self.assertEqual((out["steps"]["status"]["ok"], out["steps"]["status"]["dropped"]), (3, 1))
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

    async def test_an_answer_that_breaks_the_schema_is_asked_again(self):
        f = Fakes()
        f.bad_once.add("see")
        result = await self.run_video(f)
        self.assertEqual(result.output["steps"]["see"]["ok"], 4)
        self.assertEqual(f.calls["see"], 5)

    async def test_group_rows_missing_from_the_answer_fail(self):
        f = Fakes()
        f.missing_rows_in_group = True
        out = await self.summary(f)
        self.assertEqual(out["steps"]["reword"]["failed"], 1)
        # coach keeps the source line where reword has nothing
        rows, _ = f.published[("v1", "coach")]
        self.assertEqual(rows[0]["text"], "Now pick up the knife")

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
        # A new version where check (which every later step takes its rows from) fails on every row.
        # (A failure in see would not do it: check only reads see.line, and runs without it.)
        f.files = {**f.files, "prompts/check.md": f.files["prompts/check.md"] + "\nBe brief."}
        f.fail["check"] = "server"
        out = await self.summary(f)
        self.assertTrue(out["raised"])
        self.assertIs(f.published[("v1", "coach")], good)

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

    def test_frames_are_thinned_to_the_models_limits(self):
        from types import SimpleNamespace
        from ambient.jobs.manifest_services import fit_frames
        frames = [SimpleNamespace(frame_url="data:" + "x" * 100, timestamp=i) for i in range(16)]
        self.assertEqual([f.timestamp for f in fit_frames(frames, 3, None)], [0, 8, 15])
        self.assertEqual(len(fit_frames(frames, 100, None)), 16)
        self.assertEqual([f.timestamp for f in fit_frames(frames, 1, None)], [8])
        self.assertLessEqual(sum(len(f.frame_url) for f in fit_frames(frames, 100, 500)), 500)
