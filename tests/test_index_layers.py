"""The index's own output reads as layers (index/segments, index/spans,
index/summary) next to stored annotation layers: for manifests, for the agent's
read_layer tool, and in a dataset's details."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from ambient.index import layers
from ambient.index.store.base import clean_annotations
from ambient.index.store.sqlite import SqliteSegmentIndex
from ambient.index.types import Segment
from ambient.jobs.manifest import ManifestError, load_manifest, read_folder
from ambient.jobs.manifest_run import source_rows
from ambient.jobs.manifest_services import build_services
from ambient.tools import index_tools

EGO = Path(__file__).parent / "fixtures" / "manifests" / "ego-coach"


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.index = SqliteSegmentIndex(os.path.join(self.tmp, "idx.sqlite"))
        await self.index.connect()
        for col in ("col_a", "col_b"):
            await self.index.put_collection({"id": col, "name": col, "index": {}})
        segs = [
            Segment(0.0, 12.0, label="pick", caption="picks up the bracket",
                    extra={"on_screen_text": "", "caption_error": None, "tool": "hand"}),
            Segment(12.0, 30.0, label="fasten", caption="tightens two screws", transcript="okay done",
                    extra={"parent": [0, 40], "part": "1/2"}),
            Segment(0.0, 30.0, level=1, caption="assembles a bracket"),
            Segment(0.0, 30.0, level=2, caption="A worker assembles a bracket at a bench."),
        ]
        await self.index.replace_segments("vid_a", "col_a", segs, {"factory": "f1"})
        await self.index.replace_segments("vid_b", "col_b", [Segment(0.0, 5.0, caption="other")], {})
        await self.index.replace_annotations("vid_a", "col_a", "task", clean_annotations(
            [{"text": "Assemble the bracket", "data": {"step_count": 2}}]), {"origin": "dataset"})
        p = mock.patch.object(index_tools, "get_index", lambda: self.index)
        p.start()
        self.addCleanup(p.stop)

    async def asyncTearDown(self):
        await self.index.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


class Layers(Base):
    async def test_a_video_lists_the_index_layers_then_its_own(self):
        got = await layers.list_layers(self.index, "vid_a")
        self.assertEqual([(x["layer"], x["rows"], x["read_only"]) for x in got],
                         [("index/segments", 2, True), ("index/spans", 1, True), ("index/summary", 1, True),
                          ("task", 1, False)])
        self.assertEqual(got[0]["fields"], ["label", "tool", "transcript"])
        self.assertEqual(got[3]["fields"], ["step_count"])

    async def test_index_rows_have_the_caption_as_text_and_no_bookkeeping(self):
        rows = await layers.read_layer(self.index, "vid_a", "index/segments")
        self.assertEqual([(r["start"], r["end"], r["text"]) for r in rows],
                         [(0.0, 12.0, "picks up the bracket"), (12.0, 30.0, "tightens two screws")])
        self.assertEqual(rows[0]["data"], {"label": "pick", "tool": "hand"})
        self.assertEqual(rows[1]["data"], {"label": "fasten", "transcript": "okay done"})
        windowed = await layers.read_layer(self.index, "vid_a", "index/segments", start=15, end=20)
        self.assertEqual([r["text"] for r in windowed], ["tightens two screws"])
        stored = await layers.read_layer(self.index, "vid_a", "task")
        self.assertEqual((stored[0]["text"], stored[0]["data"]), ("Assemble the bracket", {"step_count": 2}))

    async def test_the_index_prefix_is_read_only_and_closed(self):
        with self.assertRaisesRegex(layers.LayerError, "no index layer 'index/words'"):
            await layers.read_layer(self.index, "vid_a", "index/words")
        with self.assertRaisesRegex(layers.LayerError, "read-only"):
            layers.check_writable("index/segments")
        self.assertEqual(layers.check_writable("review/segments"), "review/segments")


class Tool(Base):
    async def test_without_a_layer_it_lists_them(self):
        out = await index_tools.read_layer("vid_a")
        self.assertIn("- index/segments  2 rows  fields: label, tool, transcript  (the index's segments", out)
        self.assertIn("- task  1 rows  fields: step_count", out)

    async def test_the_listing_starts_with_the_videos_metadata(self):
        out = await index_tools.read_layer("vid_a")
        self.assertEqual(out.splitlines()[:2], ["Metadata of vid_a: factory=f1",
                                                "Layers on vid_a (read one with layer=<name>):"])
        self.assertNotIn("Metadata of", await index_tools.read_layer("vid_b"))   # none: no line, no error

    async def test_with_a_layer_it_reads_moments(self):
        out = await index_tools.read_layer("vid_a@0-30", layer="index/segments")
        self.assertEqual(out.splitlines(), [
            "index/segments on vid_a: 2 rows, in time order.",
            "vid_a@0.0-12.0  picks up the bracket | label=pick tool=hand",
            "vid_a@12.0-30.0  tightens two screws | label=fasten | speech: okay done",
        ])
        whole = await index_tools.read_layer("vid_a", layer="task")
        self.assertIn("vid_a (whole video)  Assemble the bracket | step_count=2", whole)
        self.assertIn("No rows in index/segments", await index_tools.read_layer(
            "vid_a", layer="index/segments", start_time=40, end_time=50))

    async def test_long_layers_are_cut_with_a_note(self):
        many = [Segment(float(i), float(i + 1), caption=f"step {i}") for i in range(5)]
        await self.index.replace_segments("vid_c", "col_a", many, {})
        with mock.patch.object(index_tools, "MAX_LAYER_ROWS", 3):
            out = await index_tools.read_layer("vid_c", layer="index/segments")
        self.assertTrue(out.startswith("index/segments on vid_c: 3+ rows"))
        self.assertIn("read a narrower time range", out)

    async def test_a_session_reads_only_videos_in_its_scope(self):
        with self.assertRaisesRegex(ValueError, "not in this session"):
            await index_tools.read_layer("vid_b", scope_video_ids=["vid_a"])
        with self.assertRaisesRegex(ValueError, "not in this session's collection"):
            await index_tools.read_layer("vid_b", collection_id="col_a")
        self.assertIn("Layers on vid_a", await index_tools.read_layer("vid_a", collection_id="col_a"))
        with self.assertRaisesRegex(ValueError, "not in this session's collection"):
            await index_tools.get_segments("vid_b", collection_id="col_a")

    async def test_get_segments_reads_as_it_always_has(self):
        out = await index_tools.get_segments("vid_a")
        self.assertEqual(out.splitlines(), [
            "[segment] vid_a@0.0-12.0  pick: picks up the bracket",
            "[segment] vid_a@12.0-30.0  fasten: tightens two screws | speech: okay done",
            "[span] vid_a@0.0-30.0  assembles a bracket",
            "[video summary] vid_a@0.0-30.0  A worker assembles a bracket at a bench.",
        ])

    async def test_single_video_sessions_are_offered_read_layer(self):
        from ambient.server.sandbox.dispatcher import ToolDispatcher
        d = ToolDispatcher(video_id="vid_a", registry={})
        events = [e async for e in d.call_tool("t1", "read_layer", {"video_id": "vid_b", "layer": "index/summary"})]
        result = events[-1]
        self.assertEqual(result.type, "result")
        # The session's own video, whatever the model asked for.
        self.assertIn("vid_a@0.0-30.0  A worker assembles a bracket", str(result.data))
        refused = [e async for e in d.call_tool("t2", "search_moments", {"query": "x"})]
        self.assertEqual(refused[-1].data["code"], "unknown_tool")


class Manifests(Base):
    def files(self, change):
        files = read_folder(EGO)
        doc = yaml.safe_load(files["manifest.yaml"])
        change(doc)
        return {**files, "manifest.yaml": yaml.safe_dump(doc, sort_keys=False)}

    async def test_index_segments_is_a_source_with_one_row_per_segment(self):
        m = load_manifest(self.files(lambda d: d.update(source={"layer": "index/segments"})))
        self.assertEqual(m.source_layer, "index/segments")
        services = build_services(None, self.index, None, None)
        rows = source_rows("vid_a", m.source_layer, await services.source("vid_a", m.source_layer))
        self.assertEqual([(r.start, r.end, r.values["source.text"], r.values["source.label"]) for r in rows],
                         [(0.0, 12.0, "picks up the bracket", "pick"), (12.0, 30.0, "tightens two screws", "fasten")])

    async def test_steps_read_and_filter_by_the_videos_metadata(self):
        from ambient.jobs.manifest import matches
        from ambient.jobs.manifest_run import _getter, _VideoRun

        def review_by_factory(doc):
            doc["source"] = {"layer": "index/segments"}
            first = next(iter(doc["steps"].values()))
            first["read"] = list(first.get("read") or []) + ["video.factory"]
            first["rows"] = "source where video.factory == f1"
        m = load_manifest(self.files(review_by_factory))
        step = m.steps[0]
        self.assertIn(("video", "factory"), step.read)
        services = build_services(None, self.index, None, None)
        run = _VideoRun(services, m, "vid_a", 1)
        await run._load_source()
        rows = [run.rows[r] for r in run.order]
        self.assertEqual({r.values["video.factory"] for r in rows}, {"f1"})
        self.assertTrue(all(matches(step.where, _getter(r, step.rows_from, run.layers)) for r in rows))
        # A video without metadata: its rows have no video.* fields, and the filter
        # leaves them out instead of failing.
        other = _VideoRun(services, m, "vid_b", 1)
        await other._load_source()
        rows_b = [other.rows[r] for r in other.order]
        self.assertTrue(rows_b and not any(k.startswith("video.") for r in rows_b for k in r.values))
        self.assertFalse(any(matches(step.where, _getter(r, step.rows_from, other.layers)) for r in rows_b))

    def test_video_is_reserved(self):
        def step_named_video(doc):
            doc["steps"] = {"video": next(iter(doc["steps"].values()))}
        with self.assertRaises(ManifestError):
            load_manifest(self.files(step_named_video))

    def test_publishing_under_index_is_refused(self):
        def publish_to_index(doc):
            next(st for st in doc["steps"].values() if st.get("publish"))["publish"] = "index/coach"
        with self.assertRaises(ManifestError) as ctx:
            load_manifest(self.files(publish_to_index))
        self.assertTrue(any("index's own output and are read-only" in msg for _, msg in ctx.exception.problems))

    async def test_publish_refuses_index_names_at_run_time_too(self):
        services = build_services(None, self.index, None, None)
        with self.assertRaises(layers.LayerError):
            await services.publish("vid_a", "index/segments", [], {})


if __name__ == "__main__":
    unittest.main()
