"""Unit tests for ambient.index (no network: fixed segmenter, a fake captioner,
the hash embedder, SQLite). Postgres tests run when INDEX_TEST_PG_DSN is set."""
import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from ambient.config import settings
from ambient.index.segmenters import FixedSegmenter, normalize_segments
from ambient.index.segmenters.vlm import VLMSegmenter, stitch
from ambient.index.search import SearchService, merge_moments, rrf
from ambient.index.store.base import query_terms
from ambient.index.store.sqlite import SqliteSegmentIndex
from ambient.index.transcriber import slice_transcript
from ambient.index.types import (IndexConfig, Moment, SearchQuery, Segment, Word, format_moment_id,
                                 parse_moment_id)

HAVE_FFMPEG = shutil.which("ffmpeg") is not None


def _make_video(path: str, seconds: int = 20) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"testsrc=size=160x120:rate=10:duration={seconds}", "-pix_fmt", "yuv420p", path],
                   check=True)


class TestSegments(unittest.IsolatedAsyncioTestCase):
    def test_normalize_overlaps_gaps_slivers(self):
        segs = [Segment(5, 12, label="b"), Segment(0, 6, label="a"), Segment(12, 12.2, label="sliver"),
                Segment(15, 40, label="c")]
        out = normalize_segments(segs, 30)
        self.assertEqual(out[0].start, 0)
        self.assertEqual(out[-1].end, 30)
        for a, b in zip(out, out[1:]):
            self.assertAlmostEqual(a.end, b.start)
        self.assertTrue(all(s.duration >= 0.5 for s in out))
        self.assertEqual([s.label for s in out if s.label], ["a", "b", "c"])

    def test_normalize_empty_and_zero_duration(self):
        self.assertEqual(normalize_segments([], 0), [])
        out = normalize_segments([], 10)
        self.assertEqual([(s.start, s.end) for s in out], [(0, 10)])

    async def test_fixed(self):
        out = await FixedSegmenter(45).segment("v", duration_s=100)
        self.assertEqual([(s.start, s.end) for s in out], [(0, 45), (45, 100)])  # 10 s tail folded
        out = await FixedSegmenter(45).segment("v", duration_s=120)
        self.assertEqual(len(out), 3)

    def test_vlm_windows_and_stitch(self):
        seg = VLMSegmenter(window_s=180, overlap_s=20)
        self.assertEqual(seg.windows(100), [(0.0, 100)])
        wins = seg.windows(400)
        self.assertEqual(wins[0], (0.0, 180.0))
        self.assertEqual(wins[-1][1], 400)
        per = [[Segment(0, 100, label="pour"), Segment(100, 175, label="stir")],
               [Segment(160, 200, label="stir"), Segment(200, 340, label="serve")],
               [Segment(320, 400, label="serve")]]
        out = stitch(wins[:3], per[:len(wins)])
        labels = [s.label for s in out]
        self.assertEqual(labels.count("stir"), 1)
        self.assertEqual(labels.count("serve"), 1)

    def test_slice_transcript(self):
        segs = [Segment(0, 10), Segment(10, 20)]
        words = [Word(1, 2, "hello"), Word(9.5, 10.8, "there"), Word(15, 16, "world")]
        slice_transcript(words, segs)
        self.assertEqual(segs[0].transcript, "hello")
        self.assertEqual(segs[1].transcript, "there world")


class TestTemporaModal(unittest.IsolatedAsyncioTestCase):
    async def test_windows_offsets_and_captions(self):
        from ambient.index.segmenters.tempora import TemporaModalSegmenter
        seg = TemporaModalSegmenter(base_url="https://x.example", api_key="t")
        calls = []

        async def fake_chunk(path, instruction, task, fields):
            calls.append((path, task, fields))
            return [{"start": 0, "end": 100, "label": "Pick cup", "metadata": {"caption": "Left arm picks a cup."}},
                    {"start": 100, "end": 180, "label": "Place cup", "metadata": {"caption": "It places it."}}]

        with mock.patch.object(seg, "_chunk", fake_chunk), \
             mock.patch("ambient.index.media.local_source", lambda vid: "/fake.mp4"), \
             mock.patch.object(TemporaModalSegmenter, "_cut", staticmethod(lambda src, a, b, tmp: f"/cut{int(a)}.mp4")):
            short = await seg.segment("v", duration_s=150, instruction="steps", fields=["caption"], task="Cups")
            self.assertEqual(calls[0], ("/fake.mp4", "Cups", ["caption"]))
            self.assertEqual(short[0].caption, "Left arm picks a cup.")
            calls.clear()
            long = await seg.segment("v", duration_s=340, instruction="steps", fields=["caption"])
            self.assertEqual([c[0] for c in calls], ["/cut0.mp4", "/cut160.mp4"])
            self.assertEqual(long[-1].end, 340.0)  # second window offset by its start (160 s)
            self.assertEqual(seg.timings["calls"], 0)  # _chunk was mocked, so no remote calls counted


class TestOpenAIEmbedderBatch(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_batch_wraps_strings(self):
        """OpenRouter rejects batches mixing strings with multimodal items (400 invalid_union)."""
        from ambient import Frame
        from ambient.index.embedders.openai import OpenAICompatibleEmbedder
        from ambient.index.types import MMDoc
        emb = OpenAICompatibleEmbedder(model="google/gemini-embedding-2", base_url="https://x", api_key="k")
        sent = {}

        class Resp:
            status = 200
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def json(self): return {"data": [{"index": i, "embedding": [1.0, 0.0]} for i in range(len(sent["input"]))]}

        class Session:
            def __init__(self, *a, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            def post(self, url, json=None, headers=None):
                sent.update(json); return Resp()

        frame = Frame(frame_url="data:image/jpeg;base64,AAAA", frame_file_path="", timestamp=1.0, video_id="v", id="f")
        with mock.patch("ambient.index.embedders.openai.aiohttp.ClientSession", Session):
            await emb.embed_documents([MMDoc(text="cup", frames=[frame]), MMDoc(text="only text")])
        self.assertTrue(all(isinstance(x, dict) for x in sent["input"]))
        self.assertEqual(sent["input"][1], {"content": [{"type": "text", "text": "only text"}]})


class TestSearchHelpers(unittest.TestCase):
    def test_moment_ids(self):
        mid = format_moment_id("vid_ab", 1.25, 30)
        self.assertEqual(mid, "vid_ab@1.2-30.0")
        self.assertEqual(parse_moment_id("vid_a@b@3-4.5"), ("vid_a@b", 3.0, 4.5))
        with self.assertRaises(ValueError):
            parse_moment_id("vid_ab")

    def test_rrf(self):
        fused = rrf({"bm25": [1, 2, 3], "joint": [3, 1]})
        self.assertEqual(fused[0][0], 1)
        self.assertEqual(fused[0][2], {"bm25": 1, "joint": 2})

    def test_merge(self):
        ms = [Moment("v@0-10", "v", 0, 10, 0.9, segment_ids=[1]), Moment("v@10-20", "v", 10, 20, 0.8, segment_ids=[2]),
              Moment("v@20-30", "v", 20, 30, 0.1, segment_ids=[5]),
              Moment("w@0-10", "w", 0, 10, 0.7, segment_ids=[3]), Moment("v@50-60", "v", 50, 60, 0.6, segment_ids=[4])]
        out = merge_moments(ms)
        self.assertEqual([m.moment_id for m in out], ["v@0.0-20.0", "v@20-30", "w@0-10", "v@50-60"])

    def test_merge_cap(self):
        ms = [Moment("v@0-20", "v", 0, 20, 0.9, segment_ids=[1]), Moment("v@20-40", "v", 20, 40, 0.85, segment_ids=[2])]
        self.assertEqual(len(merge_moments(ms, max_len=30)), 2)   # would be 40 s: kept apart
        self.assertEqual(len(merge_moments([Moment("v@0-20", "v", 0, 20, 0.9, segment_ids=[1]),
                                            Moment("v@20-28", "v", 20, 28, 0.85, segment_ids=[2])], max_len=30)), 1)

    def test_group_by_episode_folds_cameras(self):
        from ambient.index.search import group_moments
        a = Moment("hi@10-20", "hi", 10, 20, 0.9, metadata={"episode_index": 7, "camera": "high"})
        b = Moment("wr@12-19", "wr", 12, 19, 0.8, metadata={"episode_index": 7, "camera": "wrist"})
        c = Moment("wr@50-60", "wr", 50, 60, 0.7, metadata={"episode_index": 7, "camera": "wrist"})
        d = Moment("x@10-20", "x", 10, 20, 0.6, metadata={"episode_index": 8, "camera": "high"})
        out = group_moments([a, b, c, d], ("episode_index",))
        self.assertEqual([m.moment_id for m in out], ["hi@10-20", "wr@50-60", "x@10-20"])
        self.assertEqual(out[0].why["also"], ["wr@12-19"])

    def test_split_long_segments(self):
        from ambient.index.segmenters import split_long_segments
        segs = [Segment(0, 10, label="a", caption="x"), Segment(10, 110, label="long", caption="y")]
        out = split_long_segments(segs, 45)
        self.assertEqual([(s.start, s.end) for s in out], [(0, 10), (10, 43.333), (43.333, 76.667), (76.667, 110)])
        self.assertIsNone(out[1].caption)
        self.assertEqual(out[1].extra["parent"]["label"], "long")
        self.assertEqual(split_long_segments(segs, None), segs)

    def test_query_terms(self):
        self.assertEqual(query_terms("Putting a strawberry into the black bin"),
                         ["putting", "strawberry", "black", "bin"])


class FakeCaptioner:
    """Captions describe a known script, so search results are predictable."""
    SCRIPT = {0: ("Pick strawberry", "The robot picks a red strawberry from the table."),
              1: ("Drop in bin", "The robot drops the strawberry into a black bin."),
              2: ("Return home", "Both arms return to the home position.")}

    async def caption(self, video_id, segments, *, duration_s=None):
        for i, s in enumerate(segments):
            s.label, s.caption = self.SCRIPT.get(i, ("Idle", "Nothing happens."))
        return segments

    async def rollup(self, video_id, segments, duration_s, *, context=None):
        return [Segment(0, duration_s, level=2, label="Strawberry sorting",
                        caption="A robot sorts a strawberry into a bin.")]


class MemFiles:
    def __init__(self):
        self.rows = {}

    async def get(self, video_id):
        return self.rows.get(video_id)

    async def update(self, video_id, fields):
        self.rows.setdefault(video_id, {}).update(fields)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class TestPipelineAndSearch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_folder = settings.video_folder
        settings.video_folder = self.tmp
        _make_video(os.path.join(self.tmp, "vid_a.mp4"), 30)
        _make_video(os.path.join(self.tmp, "vid_b.mp4"), 30)
        self.index = SqliteSegmentIndex(os.path.join(self.tmp, "idx.sqlite"))
        await self.index.connect()
        await self.index.put_collection({"id": "col_t", "name": "t", "index": {}})

    async def asyncTearDown(self):
        await self.index.close()
        settings.video_folder = self._old_folder
        shutil.rmtree(self.tmp, ignore_errors=True)

    async def _index(self, vid, meta):
        from ambient.index import pipeline as pl
        files = MemFiles()
        cfg = IndexConfig(segmenter="fixed", segment_seconds=10, transcribe=False,
                          embedding_provider="hash", embedding_model="hash", embedding_dimensions=64)
        with mock.patch.object(pl, "build_captioner", lambda: FakeCaptioner()):
            res = await pl.IndexPipeline(self.index, files).run(vid, cfg, collection_id="col_t", meta=meta)
        return res, files

    async def test_end_to_end(self):
        res, files = await self._index("vid_a", {"episode_index": 1, "camera": "cam_high", "task": "sort"})
        await self._index("vid_b", {"episode_index": 2, "camera": "cam_high", "task": "other"})
        self.assertEqual(res["index_status"], "ready")
        self.assertEqual(res["segments_count"], 3)
        self.assertEqual(files.rows["vid_a"]["index_stages"]["embed"], "ready")
        self.assertEqual(res["summary"], "A robot sorts a strawberry into a bin.")
        tm = files.rows["vid_a"]["index_timings"]
        for key in ("probe", "segment", "caption", "rollup", "persist", "embed_frames", "embed_api", "total"):
            self.assertIn(key, tm)
        self.assertIn("index_started_at", files.rows["vid_a"])

        svc = SearchService(self.index)
        with mock.patch("ambient.index.search.collection_index",
                        lambda c: {"embedding_provider": "hash", "embedding_model": "hash",
                                   "embedding_dimensions": 64}):
            ms = await svc.search(SearchQuery(text="strawberry into the black bin", collection_id="col_t", k=5))
            self.assertTrue(ms[0].start <= 10.0 and ms[0].end >= 20.0, ms[0].moment_id)
            self.assertIn("bm25_rank", ms[0].why)
            self.assertIn(ms[0].metadata["episode_index"], (1, 2))
            only_b = await svc.search(SearchQuery(text="black bin", collection_id="col_t",
                                                  meta_filter={"episode_index": 2}))
            self.assertTrue(only_b and all(m.video_id == "vid_b" for m in only_b))
            with self.assertRaises(ValueError):
                await svc.search(SearchQuery(text="x", collection_id="col_t", meta_filter={"bad key;": 1}))

        moment = await svc.get_moment(f"{ms[0].video_id}@10.0-20.0")
        self.assertEqual(moment["label"], "Drop in bin")
        self.assertIsNotNone(moment["prev_moment_id"])
        videos = await self.index.list_videos("col_t")
        self.assertEqual({v["video_id"] for v in videos}, {"vid_a", "vid_b"})
        self.assertEqual(await self.index.embedding_models("col_t"), ["hash"])

        # re-indexing replaces, never duplicates
        await self._index("vid_a", {"episode_index": 1})
        self.assertEqual(len(await self.index.list_segments("vid_a", level=0)), 3)


class FlakyCaptioner(FakeCaptioner):
    """Fails the way a timed-out caption model does: TimeoutError has an empty str()."""
    def __init__(self, fail_caption=False, fail_rollup=False, partial=False):
        self.fail_caption, self.fail_rollup, self.partial = fail_caption, fail_rollup, partial

    async def caption(self, video_id, segments, *, duration_s=None):
        await asyncio.sleep(0)
        if self.fail_caption:
            raise TimeoutError()
        await super().caption(video_id, segments, duration_s=duration_s)
        if self.partial:
            segments[-1].caption = None
            segments[-1].extra["caption_error"] = "TimeoutError"
        return segments

    async def rollup(self, video_id, segments, duration_s, *, context=None):
        if self.fail_rollup:
            raise TimeoutError()
        return await super().rollup(video_id, segments, duration_s, context=context)


class TestErrorText(unittest.TestCase):
    def test_empty_messages_keep_the_type(self):
        from ambient.index.types import error_text
        self.assertEqual(error_text(TimeoutError()), "TimeoutError")
        self.assertEqual(error_text(ValueError("bad")), "ValueError: bad")


class TestCaptionerBatches(unittest.IsolatedAsyncioTestCase):
    async def test_failed_batch_leaves_segments_uncaptioned(self):
        from ambient.index.captioner import LLMCaptioner
        cap = LLMCaptioner(batch_size=2)
        segs = [Segment(i * 10.0, i * 10.0 + 10) for i in range(4)]

        async def batch(video_id, segments, idx, duration_s):
            if 0 in idx:
                raise TimeoutError()
            for i in idx:
                segments[i].caption = f"caption {i}"

        with mock.patch.object(cap, "_caption_batch", batch):
            out = await cap.caption("v", segs)
        self.assertEqual([s.caption for s in out], [None, None, "caption 2", "caption 3"])
        self.assertEqual(out[0].extra["caption_error"], "TimeoutError")
        self.assertNotIn("caption_error", out[2].extra)

    async def test_every_batch_failing_with_nothing_to_fall_back_on_raises(self):
        from ambient.index.captioner import LLMCaptioner
        cap = LLMCaptioner(batch_size=2)

        async def batch(*a):
            raise TimeoutError()

        with mock.patch.object(cap, "_caption_batch", batch):
            with self.assertRaises(TimeoutError):
                await cap.caption("v", [Segment(0, 10), Segment(10, 20)])
            labelled = [Segment(0, 10, label="Open bag"), Segment(10, 20)]
            out = await cap.caption("v", labelled)  # a label is enough to keep the video
            self.assertEqual(out[1].extra["caption_error"], "TimeoutError")


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class TestPipelineFailures(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_folder = settings.video_folder
        settings.video_folder = self.tmp
        _make_video(os.path.join(self.tmp, "vid_f.mp4"), 30)
        self.index = SqliteSegmentIndex(os.path.join(self.tmp, "idx.sqlite"))
        await self.index.connect()

    async def asyncTearDown(self):
        await self.index.close()
        settings.video_folder = self._old_folder
        shutil.rmtree(self.tmp, ignore_errors=True)

    async def _run(self, captioner, transcribe=False, segmenter="fixed", files=None):
        from ambient.index import pipeline as pl
        from ambient.index.transcriber import NoTranscriber
        files = files or MemFiles()
        cfg = IndexConfig(segmenter=segmenter, segment_seconds=10, transcribe=transcribe,
                          embedding_provider="hash", embedding_model="hash", embedding_dimensions=64)

        class Broken:
            async def segment(self, *a, **k):
                raise RuntimeError("tempora job failed: BillingError 402")

        real = pl.build_segmenter
        with mock.patch.object(pl, "build_captioner", lambda: captioner), \
                mock.patch.object(pl, "build_segmenter", lambda c: Broken() if c.segmenter != "fixed" else real(c)), \
                mock.patch.object(pl, "build_transcriber", lambda enabled: NoTranscriber()):
            try:
                res = await pl.IndexPipeline(self.index, files).run("vid_f", cfg, collection_id=None)
            except Exception as exc:  # noqa: BLE001
                return exc, files.rows["vid_f"]
        return res, files.rows["vid_f"]

    async def test_caption_failure_is_named_and_stops_no_stage_mid_run(self):
        res, row = await self._run(FlakyCaptioner(fail_caption=True), transcribe=True)
        self.assertIsInstance(res, TimeoutError)
        self.assertEqual(row["index_status"], "failed")
        self.assertEqual(row["index_error"], "caption: TimeoutError")
        self.assertEqual(row["index_stages"]["caption"], "failed")
        self.assertNotIn("processing", row["index_stages"].values())

    async def test_a_segmenter_that_fails_is_a_warning_and_is_cleared_by_a_good_run(self):
        res, row = await self._run(FlakyCaptioner(), segmenter="tempora_modal")
        self.assertEqual(res["index_status"], "ready")
        self.assertIn("tempora_modal failed: RuntimeError: tempora job failed: BillingError 402",
                      row["index_segmenter_fallback"])
        self.assertTrue(any(w.startswith("segment: tempora_modal failed") and "fixed 10 s windows" in w
                            for w in row["index_warnings"]))
        self.assertEqual(len(await self.index.list_segments("vid_f", level=0)), 3)   # fixed 10 s windows
        files = MemFiles()
        files.rows["vid_f"] = dict(row)
        _, row = await self._run(FlakyCaptioner(), files=files)
        self.assertIsNone(row["index_segmenter_fallback"])
        self.assertFalse(any(w.startswith("segment:") for w in row["index_warnings"]))

    async def test_partial_captions_and_failed_rollup_still_index(self):
        res, row = await self._run(FlakyCaptioner(partial=True, fail_rollup=True))
        self.assertEqual(res["index_status"], "ready")
        self.assertEqual(row["index_stages"]["caption"], "partial")
        self.assertEqual(row["index_stages"]["rollup"], "failed")
        self.assertEqual(row["index_stages"]["embed"], "ready")
        self.assertIsNone(row["index_error"])
        self.assertEqual(len(row["index_warnings"]), 2)
        self.assertIn("1 of 3 segments", row["index_warnings"][0])
        self.assertIsNone(res["summary"])
        self.assertEqual(len(await self.index.list_segments("vid_f", level=0)), 3)


class TestImportPreview(unittest.IsolatedAsyncioTestCase):
    def test_metadata_summary(self):
        from ambient.server.indexing import metadata_summary
        out = metadata_summary([{"camera": "top", "episode_index": 1, "path": "a"},
                                {"camera": "wrist", "episode_index": 1}, {"camera": "top"}])
        self.assertNotIn("path", out)
        self.assertEqual(out["camera"]["count"], 3)
        self.assertEqual(out["camera"]["values"][0], {"value": "top", "count": 2})
        self.assertEqual(out["episode_index"]["distinct"], 1)

    def test_tempora_is_priced_by_the_hour_it_is_sent(self):
        from ambient.server.indexing import estimate
        with mock.patch.object(settings, "estimate_tempora_usd_per_hour", 0.80), \
                mock.patch.object(settings, "segmenter_window_s", 180.0), \
                mock.patch.object(settings, "segmenter_overlap_s", 20.0):
            short = estimate([120.0] * 30, IndexConfig(segmenter="tempora_modal"))     # 1 hour, one window each
            self.assertAlmostEqual(short["breakdown"]["segment"], 0.80, places=3)
            long = estimate([3600.0], IndexConfig(segmenter="tempora_modal"))          # windows overlap: 180/160
            self.assertAlmostEqual(long["breakdown"]["segment"], 0.80 * 180 / 160, places=3)
            self.assertIn("$0.80 per hour of video", long["assumptions"])
            fixed = estimate([3600.0], IndexConfig(segmenter="fixed"))
            self.assertEqual(fixed["breakdown"]["segment"], 0.0)
        with mock.patch.object(settings, "estimate_tempora_usd_per_hour", 0.0):
            off = estimate([3600.0], IndexConfig(segmenter="tempora_modal"))
            self.assertEqual(off["breakdown"]["segment"], 0.0)
            self.assertIn("not included", off["assumptions"])

    def test_an_estimate_with_unknown_lengths_says_it_is_a_floor(self):
        from ambient.server.indexing import estimate
        guess = estimate([None] * 58, IndexConfig(segmenter="tempora_modal"))
        self.assertTrue(guess["duration_guessed"])
        self.assertTrue(guess["assumptions"].startswith("Video lengths are not known before this import (0 of 58"))
        known = estimate([600.0] * 58, IndexConfig(segmenter="tempora_modal"))
        self.assertFalse(known["duration_guessed"])

    def test_text_embedding_costs_less_than_frames(self):
        from ambient.server.indexing import estimate
        frames = estimate([600.0] * 1000, IndexConfig(segmenter="fixed", embedding_input="frames"))
        text = estimate([600.0] * 1000, IndexConfig(segmenter="fixed", embedding_input="text"))
        self.assertLess(text["breakdown"]["embed"], frames["breakdown"]["embed"])
        self.assertGreater(text["breakdown"]["embed"], 0)

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    async def test_preview_saves_nothing_and_prices_a_new_recipe(self):
        from ambient.server.indexing import ImportRunner
        tmp = tempfile.mkdtemp()
        try:
            for name in ("a.mp4", "b.mp4"):
                _make_video(os.path.join(tmp, name), 12)
            index = SqliteSegmentIndex(os.path.join(tmp, "idx.sqlite"))
            await index.connect()
            runner = ImportRunner(store=None, index=index, ingest=None)
            out = await runner.preview({"uri": f"file://{tmp}", "glob": "*.mp4",
                                        "index": {"embedding_input": "text", "segmenter": "fixed"}})
            self.assertEqual(out["counts"]["listed"], 2)
            self.assertEqual(out["index"]["embedding_input"], "text")
            self.assertAlmostEqual(out["estimate"]["duration_s"], 24.0, delta=1.0)
            self.assertEqual(len(out["sample"]), 2)
            self.assertEqual(await index.list_imports(), [])
            await index.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    async def test_collection_videos_filters(self):
        from types import SimpleNamespace
        from ambient.server.routes.index import collection_videos
        files = [{"video_id": f"v{i}", "filename": f"ep{i // 2}_{cam}.mp4", "index_status": st,
                  "metadata": {"camera": cam, "episode_index": i // 2}, "index_timings": {"total": 3.0}}
                 for i, (cam, st) in enumerate([("top", "ready"), ("wrist", "failed"),
                                                ("top", "ready"), ("wrist", "ready")])]

        class Store:
            async def find_files(self, **kw):
                return list(files)

        class Index:
            async def get_collection(self, cid):
                return {"id": cid, "name": cid}

        def req(query):
            return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(store=Store(), index=Index())),
                                   query_params=query, headers={})

        call = lambda query, **kw: collection_videos("c", req(query), **{  # noqa: E731
            "index_status": None, "q": None, "sort": "name", "offset": 0, "limit": 100000, **kw})
        out = await call({"meta.camera": "wrist"})
        self.assertEqual([v["video_id"] for v in out["data"]], ["v1", "v3"])
        self.assertEqual(out["facets"]["camera"]["distinct"], 2)  # facets ignore filters
        out = await call({"meta.camera": "wrist"}, index_status="failed")
        self.assertEqual([v["video_id"] for v in out["data"]], ["v1"])
        out = await call({}, limit=1)
        self.assertEqual((out["total"], out["has_more"], out["data"][0]["index_seconds"]), (4, True, 3.0))

    async def test_preview_from_durations(self):
        from ambient.server.indexing import ImportRunner
        tmp = tempfile.mkdtemp()
        try:
            index = SqliteSegmentIndex(os.path.join(tmp, "idx.sqlite"))
            await index.connect()
            out = await ImportRunner(store=None, index=index, ingest=None).preview(
                {"durations": [60, None, "x"], "index": {"segmenter": "fixed"}})
            self.assertEqual(out["counts"]["listed"], 3)
            self.assertEqual(out["estimate"]["duration_s"], 180.0)  # unknowns take the median
            await index.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_capabilities(self):
        from ambient.index.registry import capabilities
        caps = capabilities()
        ids = {s["id"]: s for s in caps["segmenters"]}
        self.assertTrue(ids["fixed"]["available"])
        self.assertIn("reason", ids["tempora_modal"]) if not ids["tempora_modal"]["available"] else None
        self.assertTrue(caps["default_instruction"])
        self.assertIn("rerank", caps)
        self.assertIn("frames", caps["embedding"]["inputs"])
        self.assertNotIn("api_key", json.dumps(caps))
        self.assertGreater(caps["index_concurrency"], 0)


class TestLeRobotConnector(unittest.IsolatedAsyncioTestCase):
    async def test_v3_local(self):
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError:
            self.skipTest("pyarrow not installed")
        from ambient.index.connectors import build_connector, video_id_for
        root = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(root, "meta", "episodes", "chunk-000"))
            info = {"codebase_version": "v3.0", "chunks_size": 1000,
                    "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
                    "features": {"observation.images.cam_high": {"dtype": "video"},
                                 "observation.images.cam_left_wrist": {"dtype": "video"},
                                 "action": {"dtype": "float32"}}}
            json.dump(info, open(os.path.join(root, "meta", "info.json"), "w"))
            rows = []
            for ep in (0, 1, 2):
                row = {"episode_index": ep, "tasks": [f"task {ep % 2}"]}
                for cam in ("cam_high", "cam_left_wrist"):
                    k = f"observation.images.{cam}"
                    row.update({f"videos/{k}/chunk_index": 0, f"videos/{k}/file_index": ep,
                                f"videos/{k}/from_timestamp": 0.0, f"videos/{k}/to_timestamp": 5.0})
                rows.append(row)
                for cam in ("cam_high", "cam_left_wrist"):
                    d = os.path.join(root, "videos", f"observation.images.{cam}", "chunk-000")
                    os.makedirs(d, exist_ok=True)
                    if ep != 2:  # episode 2 is not on disk: must be skipped
                        open(os.path.join(d, f"file-{ep:03d}.mp4"), "wb").write(b"x")
            pq.write_table(pa.Table.from_pylist(rows), os.path.join(root, "meta", "episodes", "chunk-000",
                                                                    "file-000.parquet"))
            conn = build_connector(f"file://{root}")
            refs = [r async for r in conn.list(f"file://{root}", options={"cameras": ["cam_high"]})]
            self.assertEqual([r.meta["episode_index"] for r in refs], [0, 1])
            self.assertEqual(refs[0].meta["camera"], "cam_high")
            self.assertEqual(conn.detected, "LeRobot v3.0")
            self.assertEqual(refs[1].meta["task"], "task 1")
            self.assertIsNone(refs[0].span)
            self.assertNotEqual(video_id_for(refs[0]), video_id_for(refs[1]))
            refs = [r async for r in conn.list(f"file://{root}", options={"episodes": [1]})]
            self.assertEqual(len(refs), 2)
        finally:
            shutil.rmtree(root, ignore_errors=True)


class TestDispatcherScope(unittest.IsolatedAsyncioTestCase):
    async def test_multi_video_validation(self):
        from ambient.server.sandbox.dispatcher import ToolDispatcher
        seen = {}

        async def fake_tool(video_id: str, start_time: float, end_time: float):
            seen["video_id"] = video_id
            return "ok"

        d = ToolDispatcher(None, allowed_video_ids=["vid_a", "vid_b"])
        with mock.patch.dict("ambient.tools.TOOL_REGISTRY", {"fake": fake_tool}):
            events = [e async for e in d.call_tool("t1", "fake", {"video_id": "vid_b@3.0-9.0",
                                                                  "start_time": 3, "end_time": 9})]
            self.assertEqual(events[-1].type, "result")
            self.assertEqual(seen["video_id"], "vid_b")
            events = [e async for e in d.call_tool("t2", "fake", {"video_id": "vid_zzz", "start_time": 0,
                                                                  "end_time": 1})]
            self.assertEqual(events[-1].type, "failed")
            self.assertIn("not in this session", events[-1].data["message"])


@unittest.skipUnless(os.environ.get("INDEX_TEST_PG_DSN"), "set INDEX_TEST_PG_DSN to a pgvector database")
class TestPostgresIndex(unittest.IsolatedAsyncioTestCase):
    async def test_roundtrip(self):
        from ambient.index.store.postgres import PostgresSegmentIndex
        idx = PostgresSegmentIndex(os.environ["INDEX_TEST_PG_DSN"])
        await idx.connect()
        try:
            await idx.put_collection({"id": "col_pg", "name": "pg-test", "index": {}})
            self.assertEqual((await idx.get_collection("pg-test"))["id"], "col_pg")
            segs = [Segment(0, 10, label="Pick strawberry", caption="robot picks a strawberry"),
                    Segment(10, 20, label="Drop in bin", caption="drops it into a black bin")]
            ids = await idx.replace_segments("vid_pg", "col_pg", segs, {"episode_index": 7})
            await idx.put_embeddings(ids, "joint", "m", [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])
            q = SearchQuery(text="black bin", collection_id="col_pg")
            hits = await idx.search_bm25(q, 10)
            self.assertEqual(hits[0].segment_id, ids[1])
            vh = await idx.search_vector(q, [0.0, 0.9, 0.1], kind="joint", model="m", limit=5)
            self.assertEqual(vh[0].segment_id, ids[1])
            filtered = await idx.search_bm25(SearchQuery(text="bin", collection_id="col_pg",
                                                         meta_filter={"episode_index": 8}), 10)
            self.assertEqual(filtered, [])
            vids = await idx.list_videos("col_pg")
            self.assertEqual(vids[0]["metadata"]["episode_index"], 7)
            ids2 = await idx.replace_segments("vid_pg", "col_pg", segs[:1], {})
            self.assertEqual(len(await idx.list_segments("vid_pg")), 1)
            self.assertNotIn(ids[0], ids2)
        finally:
            await idx.delete_video("vid_pg")
            await idx.delete_collection("col_pg")
            await idx.close()

    async def test_deleting_a_collection_can_hand_its_segments_on(self):
        from ambient.index.store.postgres import PostgresSegmentIndex
        idx = PostgresSegmentIndex(os.environ["INDEX_TEST_PG_DSN"])
        await idx.connect()
        try:
            await idx.put_collection({"id": "col_pg_a", "name": "pg-move-a", "index": {}})
            await idx.put_collection({"id": "col_pg_b", "name": "pg-move-b", "index": {}})
            ids = await idx.replace_segments("vid_pg_move", "col_pg_a", [Segment(0, 10, caption="a blue crane")], {})
            await idx.put_embeddings(ids, "joint", "m", [[1.0, 0.0, 0.0]])
            await idx.delete_collection("col_pg_a", move_segments_to="col_pg_b")
            self.assertIsNone(await idx.get_collection("col_pg_a"))
            q = SearchQuery(text="crane", collection_id="col_pg_b")
            self.assertEqual([h.segment_id for h in await idx.search_bm25(q, 10)], ids)
            vh = await idx.search_vector(q, [1.0, 0.0, 0.0], kind="joint", model="m", limit=5)
            self.assertEqual([h.segment_id for h in vh], ids)
            await idx.delete_collection("col_pg_b")
            self.assertEqual(await idx.list_segments("vid_pg_move"), [])
        finally:
            await idx.delete_video("vid_pg_move")
            await idx.delete_collection("col_pg_a")
            await idx.delete_collection("col_pg_b")
            await idx.close()


if __name__ == "__main__":
    unittest.main()
