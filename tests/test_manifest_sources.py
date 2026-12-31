"""Rows made from the video itself (`source: video`, `source: windows`), and
the manifest reference: its examples load and run, its defaults are the code's."""
from __future__ import annotations

import unittest
from typing import Any

from ambient.jobs.executors import ItemError
from ambient.jobs.manifest import ManifestError, load_manifest
from ambient.jobs.manifest import spec as S
from ambient.jobs.manifest.docs import EXAMPLES, list_topics, read_topic, topic_for
from ambient.jobs.manifest_run import ManifestExecutor, ModelAnswer, Services, video_rows
from tests.test_manifest_runs import MemoryRows


def files(name: str, change=None) -> dict[str, str]:
    out = dict(EXAMPLES[name]["files"])
    if change:
        out["manifest.yaml"] = change(out["manifest.yaml"])
    return out


def problems(fs: dict[str, str]) -> list[tuple[str, str]]:
    try:
        load_manifest(fs)
    except ManifestError as exc:
        return exc.problems
    return []


class SourceFormatTest(unittest.TestCase):
    def test_the_three_sources_load(self):
        self.assertEqual(load_manifest(files("video-record")).source, {"video": True})
        self.assertEqual(load_manifest(files("window-records")).source, {"windows": 30.0})
        layer = load_manifest(files("layer-check"))
        self.assertEqual((layer.source, layer.source_layer), ({"layer": "captions"}, "captions"))

    def test_exactly_one_source(self):
        both = files("video-record", lambda t: t.replace("  video: true\n", "  video: true\n  windows: 30\n"))
        self.assertIn(("source", "give exactly one of: layer, video, windows, table"), problems(both))
        none = files("video-record", lambda t: t.replace("source:\n  video: true\n", "source: {}\n"))
        self.assertIn(("source", "give exactly one of: layer, video, windows, table"), problems(none))

    def test_window_length_is_bounded_and_takes_seconds_either_way(self):
        short = files("window-records", lambda t: t.replace("windows: 30", "windows: 0.2"))
        self.assertTrue(any(w.startswith("source") for w, _ in problems(short)))
        a = load_manifest(files("window-records"))
        b = load_manifest(files("window-records", lambda t: t.replace("windows: 30", "windows: 30s")))
        c = load_manifest(files("window-records", lambda t: t.replace("windows: 30", "windows: 60")))
        self.assertEqual(a.step("describe").hash, b.step("describe").hash)
        self.assertNotEqual(a.step("describe").hash, c.step("describe").hash)

    def test_a_field_the_source_does_not_have_is_a_problem(self):
        bad = files("video-record", lambda t: t.replace("source.filename, source.duration", "source.text"))
        found = problems(bad)
        self.assertTrue(any(w == "steps.record.read[0]" and "no field 'text'" in p and "duration" in p
                            for w, p in found), found)
        # `index` belongs to windows only
        bad = files("video-record", lambda t: t.replace("[source.filename, source.duration]",
                                                        "[source.filename, source.duration, source.index]"))
        self.assertTrue(any("no field 'index'" in p for _, p in problems(bad)))

    def test_a_layer_source_hashes_as_its_name(self):
        # Layer manifests keep the hashes they had before other sources existed.
        m = load_manifest(files("layer-check"))
        self.assertEqual(m.source_layer, m.source["layer"])
        self.assertIsNone(m.source_fields)
        self.assertEqual(load_manifest(files("window-records")).source_fields, S.WINDOW_SOURCE_FIELDS)


class VideoRowsTest(unittest.TestCase):
    def test_one_row_for_the_whole_video(self):
        rows = video_rows("v1", {"video": True}, {"duration": 95.5, "filename": "a.mp4"})
        self.assertEqual([(r.start, r.end) for r in rows], [(0.0, 95.5)])
        self.assertEqual(rows[0].values, {"source.start": 0.0, "source.end": 95.5, "source.duration": 95.5,
                                          "source.filename": "a.mp4"})

    def test_windows_cover_the_video_and_the_last_one_ends_with_it(self):
        rows = video_rows("v1", {"windows": 30.0}, {"duration": 95.0, "filename": "a.mp4"})
        self.assertEqual([(r.start, r.end) for r in rows], [(0.0, 30.0), (30.0, 60.0), (60.0, 90.0), (90.0, 95.0)])
        self.assertEqual([r.values["source.index"] for r in rows], [0, 1, 2, 3])
        exact = video_rows("v1", {"windows": 30.0}, {"duration": 90.0})
        self.assertEqual(len(exact), 3)

    def test_ids_stay_the_same_and_differ_between_videos_and_sources(self):
        a = video_rows("v1", {"windows": 30.0}, {"duration": 95.0})
        self.assertEqual([r.id for r in a], [r.id for r in video_rows("v1", {"windows": 30.0}, {"duration": 95.0})])
        self.assertNotEqual(a[0].id, video_rows("v2", {"windows": 30.0}, {"duration": 95.0})[0].id)
        self.assertNotEqual(a[0].id, video_rows("v1", {"windows": 60.0}, {"duration": 95.0})[0].id)
        self.assertEqual(len({r.id for r in a}), 4)

    def test_a_video_of_unknown_length_or_too_many_windows_is_refused(self):
        with self.assertRaises(ItemError) as ctx:
            video_rows("v1", {"video": True}, {"duration": None})
        self.assertEqual(ctx.exception.kind, "no_duration")
        with self.assertRaises(ItemError) as ctx:
            video_rows("v1", {"windows": 1.0}, {"duration": 30000.0})
        self.assertEqual(ctx.exception.kind, "too_many_rows")
        self.assertFalse(ctx.exception.retryable)


class Fake:
    def __init__(self, duration: float | None = 95.0) -> None:
        self.rows = MemoryRows()
        self.duration = duration
        self.frames_asked: list[tuple] = []
        self.prompts: list[str] = []
        self.published: dict[tuple[str, str], list] = {}

    def services(self) -> Services:
        async def source(video_id: str, layer: str):
            raise AssertionError("a video or windows source reads no layer")

        async def video(video_id: str) -> dict[str, Any]:
            if video_id == "gone":
                raise FileNotFoundError(video_id)
            return {"duration": self.duration, "filename": "kitchen.mp4"}

        async def frames(video_id, start, end, fps, max_side, n):
            self.frames_asked.append((start, end, n))
            return ["f"] * n

        async def model(model_id, text, frame_list, schema, options) -> ModelAnswer:
            self.prompts.append(text)
            empty = "about 1:30" in text or "about 90" in text
            out = {"setting": "kitchen", "people": 1, "actions": [] if empty else ["chops"],
                   "objects": [] if empty else ["knife"], "on_screen_text": []}
            if "summary" in schema.get("properties", {}):
                out["summary"] = "someone cooks"
            return ModelAnswer(out, 0.01)

        async def publish(video_id, layer, rows, src):
            self.published[(video_id, layer)] = rows

        return Services(rows=self.rows, source=source, frames=frames, model=model, publish=publish, video=video)


class RunTest(unittest.IsolatedAsyncioTestCase):
    async def run_example(self, name: str, fake: Fake, video="v1"):
        spec = {"executor": "manifest", "manifest": files(name), "calls_per_video": 4}
        return await ManifestExecutor(fake.services()).run(spec, video, 1)

    async def test_one_record_per_video(self):
        f = Fake()
        out = (await self.run_example("video-record", f)).output
        self.assertEqual((out["rows"], out["steps"]["record"]["ok"]), (1, 1))
        self.assertEqual(f.frames_asked, [(0.0, 95.0, 48)])              # spread over the whole video, at most `max`
        self.assertIn("kitchen.mp4, 95.0 seconds", f.prompts[0])
        rows = f.published[("v1", "records/video")]
        self.assertEqual([(r["start"], r["end"], r["data"]["summary"]) for r in rows], [(0.0, 95.0, "someone cooks")])

    async def test_records_per_window_then_code_drops_the_empty_ones(self):
        f = Fake()
        out = (await self.run_example("window-records", f)).output
        self.assertEqual((out["rows"], out["steps"]["describe"]["ok"]), (4, 4))
        self.assertEqual(sorted(f.frames_asked), [(0.0, 30.0, 30), (30.0, 60.0, 30), (60.0, 90.0, 30), (90.0, 95.0, 5)])
        keep = out["steps"]["keep"]
        self.assertEqual((keep["ok"], keep["dropped"]), (3, 1))
        rows = f.published[("v1", "records/windows")]
        self.assertEqual([r["start"] for r in rows], [0.0, 30.0, 60.0])
        self.assertEqual(rows[0]["text"], "kitchen: chops")
        self.assertEqual(rows[0]["data"]["record"]["objects"], ["knife"])

    async def test_a_second_run_reuses_every_row(self):
        f = Fake()
        await self.run_example("window-records", f)
        calls = len(f.prompts)
        out = (await self.run_example("window-records", f)).output
        self.assertEqual(len(f.prompts), calls)
        self.assertEqual(out["steps"]["describe"]["ok"], 4)

    async def test_a_step_can_be_tried_with_nothing_recorded_before(self):
        f = Fake()
        spec = {"executor": "manifest", "manifest": files("window-records")}
        got = await ManifestExecutor(f.services()).probe(spec, "v1", "describe")
        self.assertEqual(got["request"]["frames"]["taken"], 30)
        self.assertEqual(f.rows.rows, {})

    async def test_a_missing_video_and_an_unknown_length(self):
        with self.assertRaises(ItemError) as ctx:
            await self.run_example("video-record", Fake(), video="gone")
        self.assertEqual(ctx.exception.kind, "missing")
        with self.assertRaises(ItemError) as ctx:
            await self.run_example("video-record", Fake(duration=None))
        self.assertEqual(ctx.exception.kind, "no_duration")


class DocsTest(unittest.TestCase):
    def test_every_example_is_a_manifest_that_loads(self):
        for name, ex in EXAMPLES.items():
            with self.subTest(name):
                self.assertEqual(load_manifest(ex["files"]).name, name)

    def test_every_topic_reads_and_examples_show_every_file(self):
        topics = [t["topic"] for t in list_topics()]
        self.assertEqual(topics, ["manifest", "sources", "model_steps", "agent_steps", "code_steps", "runs", "examples"])
        for t in topics:
            self.assertTrue(read_topic(t)["text"].startswith("# "), t)
        text = read_topic("examples")["text"]
        for ex in EXAMPLES.values():
            for path in ex["files"]:
                self.assertIn(f"`{path}`", text)
        with self.assertRaises(KeyError):
            read_topic("nope")

    def test_defaults_in_the_text_are_the_ones_the_loader_uses(self):
        model = read_topic("model_steps")["text"]
        for key in S._CALL:
            self.assertIn(f"| `{key}` |", model)
        self.assertIn(f"(default {S.DEFAULT_MAX_TOKENS})", model)
        self.assertIn(f"(default {S.DEFAULT_MAX_FRAMES})", model)
        self.assertIn(f"default {S.DEFAULT_MAX_ROWS}", model)
        self.assertIn(S.DEFAULT_SYSTEM, model)
        self.assertIn(f"default {S.DEFAULT_ROWS_PER_CALL}", read_topic("code_steps")["text"])
        self.assertIn("{step.field}", model)                      # braces survive the formatting

    def test_a_problem_names_the_topic_that_covers_it(self):
        for where, topic in [("source", "sources"), ("source.windows", "sources"),
                             ("steps.check.max_tokens", "model_steps"), ("steps.check.frames", "model_steps"),
                             ("steps.check.prompt", "model_steps"), ("steps.keep.entry", "code_steps"),
                             ("steps/keep.py", "code_steps"), ("steps.check.read[1]", "manifest"),
                             ("steps.check.rows", "manifest"), ("", "manifest")]:
            self.assertEqual(topic_for(where), topic, where)


if __name__ == "__main__":
    unittest.main()
