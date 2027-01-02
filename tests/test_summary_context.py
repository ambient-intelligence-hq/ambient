"""Summaries are given the task line, not the video's metadata, and can be written
again on their own from the steps already stored.

Given every metadata field, the summary model wrote the phone, the screen orientation
and the recording instructions into summaries ("Using an Apple iPhone 12 in landscape,
a person tidies a playroom").
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ambient.config import settings
from ambient.index import llm
from ambient.index import pipeline as pl
from ambient.index.captioner import LLMCaptioner
from ambient.index.store.sqlite import SqliteSegmentIndex
from ambient.index.types import IndexConfig, Segment
from ambient.server.routes import index as index_routes
from tests.test_video_index import HAVE_FFMPEG, MemFiles, _make_video

WAKE = {"task": "Iron or steam clothes", "task_title": "Iron or steam clothes",
        "task_instructions": "Record one continuous first-person video in landscape. Keep your hands and the work "
                             "visible. Iron or steam each section, then fold or hang the finished garment.",
        "device_model": "Apple iPhone 12", "task_category": "Micro tasks", "country": "BR",
        "contributor_id": "58d57545cbf5481a", "recorded_month": "2026-11"}
FIELDS = ("task_title", "task_instructions")
# The task line Tempora gets for these fields: the filming sentence ("Record ... in landscape") is left out.
LINE = ("Iron or steam clothes: keep your hands and the work visible. Iron or steam each section, "
        "then fold or hang the finished garment.")


class SummaryTask(unittest.TestCase):
    def test_the_collections_task_fields_without_filming_notes_or_other_metadata(self):
        cfg = IndexConfig(segmenter="fixed", segment_task_fields=FIELDS)
        task = pl.summary_task(cfg, WAKE)
        self.assertEqual(task, LINE)
        for leak in ("iPhone", "landscape", "Micro", "BR", "58d5", "2026"):
            self.assertNotIn(leak, task)

    def test_the_segmenters_task_line_wins(self):
        cfg = IndexConfig(segmenter="tempora_glm", segment_task_fields=FIELDS)
        self.assertEqual(pl.summary_task(cfg, WAKE, "Iron a towel"), "Iron a towel")

    def test_no_fields_picked_is_the_videos_own_task_and_off_is_none(self):
        self.assertEqual(pl.summary_task(IndexConfig(segmenter="fixed"), WAKE), "Iron or steam clothes")
        self.assertIsNone(pl.summary_task(IndexConfig(segmenter="fixed", segment_task="off"), WAKE))
        self.assertIsNone(pl.summary_task(IndexConfig(segmenter="fixed"), {"device_model": "Apple iPhone 12"}))


class SummaryPrompt(unittest.IsolatedAsyncioTestCase):
    async def test_the_task_is_named_as_a_task_and_the_recording_is_ruled_out(self):
        seen = {}

        async def chat_json(*, system, content, **kw):
            seen.update(system=system, content=content)
            return {"label": "Ironing", "summary": "A person irons a towel."}
        with mock.patch.object(llm, "chat_json", chat_json):
            out = await LLMCaptioner().rollup("v", [Segment(0, 10, caption="The iron moves over the towel.")], 10,
                                              context="Iron or steam clothes")
        self.assertTrue(seen["content"].startswith("Task: Iron or steam clothes\n\n[0-10s] The iron moves"))
        self.assertIn("describe only what the captions show happened", seen["system"])
        self.assertIn("Never mention the camera, phone or device", seen["system"])
        self.assertEqual(out[-1].caption, "A person irons a towel.")


class RecordingCaptioner:
    """Steps get known captions; each roll-up records the task it was given."""
    def __init__(self, summary="A person irons a white towel."):
        self.summary, self.tasks = summary, []

    async def caption(self, video_id, segments, *, duration_s=None):
        for s in segments:
            s.label, s.caption = "Iron the towel", "The iron moves over the towel."
        return segments

    async def rollup(self, video_id, segments, duration_s, *, context=None):
        self.tasks.append(context)
        return [Segment(0, duration_s, level=2, label="Ironing", caption=self.summary)]


class Resummarize(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.index = SqliteSegmentIndex(os.path.join(self.tmp, "idx.sqlite"))
        await self.index.connect()
        self.addAsyncCleanup(self.index.close)
        await self.index.put_collection({"id": "col_t", "name": "t", "index": {}})
        self.cfg = IndexConfig(segmenter="fixed", segment_seconds=10, transcribe=False, segment_task_fields=FIELDS,
                               embedding_provider="hash", embedding_model="hash", embedding_dimensions=64)

    async def test_only_the_summaries_are_written_again_with_the_task_line(self):
        steps = [Segment(0, 10, label="Iron", caption="The iron moves."), Segment(10, 20, label="Fold", caption="Hands fold.")]
        old = steps + [Segment(0, 20, level=2, label="Ironing", caption="Using an Apple iPhone 12 in landscape, a person irons.")]
        ids = await self.index.replace_segments("vid_a", "col_t", old, WAKE)
        await self.index.put_embeddings(ids, "joint", "hash", [[1.0] * 64] * len(ids))
        files, cap = MemFiles(), RecordingCaptioner()
        with mock.patch.object(pl, "build_captioner", lambda: cap):
            summary = await pl.IndexPipeline(self.index, files).resummarize(
                "vid_a", self.cfg, collection_id="col_t", meta=WAKE, duration_s=20.0)
        self.assertEqual(summary, "A person irons a white towel.")
        self.assertEqual(cap.tasks, [LINE])
        level0 = await self.index.list_segments("vid_a", level=0)
        self.assertEqual([s.id for s in level0], ids[:2])                      # the steps are untouched
        self.assertEqual([s.caption for s in await self.index.list_segments("vid_a", level=2)],
                         ["A person irons a white towel."])
        self.assertEqual(await self.index.embedding_models("col_t"), ["hash"])
        self.assertEqual(files.rows["vid_a"]["description"], "A person irons a white towel.")
        self.assertEqual(files.rows["vid_a"]["index_stages"]["rollup"], "ready")

    async def test_a_task_written_for_the_segmenter_is_reused(self):
        await self.index.replace_segments("vid_b", "col_t", [Segment(0, 10, caption="A towel is ironed.")], {})
        cap = RecordingCaptioner()
        cfg = IndexConfig(segmenter="tempora_glm", embedding_provider="hash", embedding_model="hash", embedding_dimensions=64)
        with mock.patch.object(pl, "build_captioner", lambda: cap):
            await pl.IndexPipeline(self.index, MemFiles()).resummarize(
                "vid_b", cfg, collection_id="col_t", meta={"device_model": "x"}, written_task="Iron a towel")
        self.assertEqual(cap.tasks, ["Iron a towel"])

    async def test_a_video_with_no_steps_is_left_alone(self):
        self.assertIsNone(await pl.IndexPipeline(self.index, MemFiles()).resummarize("vid_none", self.cfg, collection_id="col_t"))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class IndexingGivesTheTaskLine(unittest.IsolatedAsyncioTestCase):
    async def test_a_full_index_gives_the_summary_the_task_line_not_the_metadata(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        _make_video(os.path.join(tmp, "vid_a.mp4"), 20)
        index = SqliteSegmentIndex(os.path.join(tmp, "idx.sqlite"))
        await index.connect()
        self.addAsyncCleanup(index.close)
        cap = RecordingCaptioner()
        cfg = IndexConfig(segmenter="fixed", segment_seconds=10, transcribe=False, segment_task_fields=FIELDS,
                          embedding_provider="hash", embedding_model="hash", embedding_dimensions=64)
        with mock.patch.object(settings, "video_folder", tmp), mock.patch.object(pl, "build_captioner", lambda: cap):
            await pl.IndexPipeline(index, MemFiles()).run("vid_a", cfg, collection_id=None, meta=WAKE)
        self.assertEqual(cap.tasks, [LINE])


class Files:
    def __init__(self, rows):
        self.rows = {r["video_id"]: dict(r) for r in rows}

    async def find_files(self, collection_id=None, index_status=None, limit=100):
        return list(self.rows.values())

    async def update_file(self, file_id, fn):
        self.rows[file_id] = fn(self.rows[file_id])


class Ingest:
    def __init__(self):
        self.queued = []

    async def enqueue(self, video_id, job="describe"):
        self.queued.append((video_id, job))


class ReindexSummariesOnly(unittest.IsolatedAsyncioTestCase):
    def request(self, files, ingest):
        return SimpleNamespace(headers={}, state=SimpleNamespace(read_only=False),
                               app=SimpleNamespace(state=SimpleNamespace(store=files, ingest=ingest, broker=None)))

    async def test_only_ready_videos_are_queued_and_their_status_is_kept(self):
        files = Files([{"video_id": "vid_a", "index_status": "ready"}, {"video_id": "vid_b", "index_status": "failed"}])
        ingest = Ingest()
        with mock.patch.object(index_routes.spend, "require_imports_allowed", mock.AsyncMock()):
            out = await index_routes._reindex(self.request(files, ingest), {"id": "col_t"}, None, "summaries")
        self.assertEqual(out, {"type": "summaries", "collection_id": "col_t", "queued": 1})
        self.assertEqual(ingest.queued, [("vid_a", "summaries")])
        self.assertEqual(files.rows["vid_a"]["index_status"], "ready")

    async def test_another_value_is_refused(self):
        from ambient.server.errors import APIError
        with mock.patch.object(index_routes.spend, "require_imports_allowed", mock.AsyncMock()), \
                self.assertRaises(APIError):
            await index_routes._reindex(self.request(Files([]), Ingest()), {"id": "col_t"}, None, "captions")


if __name__ == "__main__":
    unittest.main()
