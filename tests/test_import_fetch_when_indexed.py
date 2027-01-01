"""An import from the Hub queues each video without downloading it: the index job
fetches it, so the disk holds the videos being indexed, not the whole import."""
import asyncio
import copy
import os
import tempfile
import unittest
from unittest import mock

from ambient.config import settings
from ambient.index.types import SourceRef
from ambient.server import indexing, sources


class Store:
    def __init__(self):
        self.files = {}

    async def get_file(self, vid):
        return copy.deepcopy(self.files.get(vid))

    async def put_file(self, rec):
        self.files[rec["video_id"]] = copy.deepcopy(rec)

    async def update_file(self, vid, mutator):
        if vid not in self.files:
            raise KeyError(vid)
        self.files[vid] = mutator(copy.deepcopy(self.files[vid]))
        return copy.deepcopy(self.files[vid])


class Index:
    def __init__(self):
        self.imports = {"imp_1": {"id": "imp_1", "status": "running", "counts": {}, "errors": []}}

    async def get_import(self, iid):
        return copy.deepcopy(self.imports.get(iid))

    async def put_import(self, rec):
        self.imports[rec["id"]] = copy.deepcopy(rec)

    async def replace_annotations(self, *a, **k):
        pass

    async def delete_video(self, vid):
        pass


class Ingest:
    def __init__(self):
        self.queued = []

    async def enqueue(self, vid, job="describe"):
        self.queued.append((vid, job))


def ref(n, **kw):
    return SourceRef(uri=f"hf://datasets/org/ego/videos/cam/chunk-000/file-{n:03d}.mp4", source_type="hf",
                     duration_s=kw.pop("duration_s", 60.0 + n), filename=f"episode_{n:06d}_cam.mp4",
                     meta={"dataset": "org/ego", "episode_index": n}, **kw)


class Queueing(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.patches = [mock.patch.object(settings, "video_folder", self.tmp),
                        mock.patch.object(sources, "drop_hub_cache", lambda uri: None)]
        for p in self.patches:
            p.start()
        self.store, self.index, self.ingest = Store(), Index(), Ingest()
        self.runner = indexing.ImportRunner(self.store, self.index, self.ingest)
        self.opened = []

    def tearDown(self):
        for p in self.patches:
            p.stop()

    async def _queue(self, refs, *, fetch_later):
        runner = self.runner

        class Connector:
            async def open(_self, r):
                self.opened.append(r.uri)
                raise AssertionError("downloaded at queue time")

        with mock.patch.object(indexing, "materialize", mock.AsyncMock(side_effect=AssertionError("downloaded"))):
            await runner._queue_refs("imp_1", Connector(), refs, {"id": "col_1"}, {}, {}, "abc123",
                                     fetch_later=fetch_later)

    async def test_hub_videos_are_queued_without_a_download(self):
        with mock.patch.object(sources, "make_room", mock.AsyncMock(side_effect=AssertionError("room asked"))):
            await self._queue([ref(1), ref(2)], fetch_later=True)
        self.assertEqual(self.opened, [])
        self.assertEqual(len(self.ingest.queued), 2)
        rec = next(iter(self.store.files.values()))
        self.assertIsNone(rec["local_path"])
        self.assertEqual(rec["index_status"], "pending")
        self.assertEqual(rec["source_uri"], ref(1).uri if rec["filename"].endswith("1_cam.mp4") else ref(2).uri)
        self.assertEqual(sources.origin(rec), "source")                     # the index job can fetch it
        self.assertIn(rec["duration"], (61.0, 62.0))
        self.assertEqual(self.index.imports["imp_1"]["counts"]["queued"], 2)
        self.assertEqual(os.listdir(self.tmp), [])                          # nothing on disk

    async def test_what_cannot_wait_is_downloaded_as_before(self):
        cases = {"unknown length": ref(3, duration_s=None),
                 "an episode cut from a shared file": ref(4, span=(10.0, 20.0)),
                 "a local file": SourceRef(uri="file:///data/a.mp4", source_type="file", duration_s=5.0)}
        for name, r in cases.items():
            with self.subTest(name):
                self.assertFalse(indexing._fetch_when_indexed(r))
        self.assertTrue(indexing._fetch_when_indexed(ref(5)))
        # An import with its own token (forgotten once queued) downloads now.
        with mock.patch.object(sources, "make_room", mock.AsyncMock()):
            await self._queue([ref(6)], fetch_later=False)
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(self.ingest.queued, [])                              # the download was attempted, and failed here

    async def test_the_index_job_fetches_it_and_keeps_the_bucket_copy(self):
        vid = "vid_lazy"
        self.store.files[vid] = {"video_id": vid, "index_status": "pending", "index_attempts": 0,
                                 "collection_id": "col_1", "import_id": "imp_1", "source_type": "hf",
                                 "source_uri": ref(1).uri, "local_path": None, "r2_key": None,
                                 "mime_type": "video/mp4", "duration": 61.0}
        path = os.path.join(self.tmp, f"{vid}.mp4")
        fetched = []

        async def ensure_local(store, video_id, whole=True):
            fetched.append(video_id)
            open(path, "wb").write(b"x")
            return path

        class Pipeline:
            def __init__(self, *a, **k):
                pass

            async def run(self, *a, **k):
                pass

        with mock.patch.object(sources, "ensure_local", ensure_local), \
             mock.patch.object(indexing, "upload_source", lambda p, v, m: f"videos/{v}.mp4"), \
             mock.patch.object(indexing, "resolve_collection", mock.AsyncMock(return_value={"id": "col_1"})), \
             mock.patch.object(indexing, "resolve_index_config", lambda c, o: None), \
             mock.patch.object(indexing, "IndexPipeline", Pipeline), \
             mock.patch.object(indexing.settings, "index_thumbnails", False):
            out = await indexing.run_index_job(self.store, None, vid, max_attempts=3, stale_seconds=300,
                                               is_stale=lambda *a: False)
        self.assertIsNone(out)
        self.assertEqual(fetched, [vid])
        self.assertEqual(self.store.files[vid]["r2_key"], f"videos/{vid}.mp4")


class Cleanup(unittest.IsolatedAsyncioTestCase):
    async def test_a_deleted_video_fetched_later_leaves_no_file(self):
        from ambient.server import file_cleanup
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(settings, "video_folder", tmp):
            path = os.path.join(tmp, "vid_lazy.mp4")
            open(path, "wb").write(b"x")
            out = await file_cleanup.purge_file(None, {"video_id": "vid_lazy", "local_path": None, "r2_key": None})
            self.assertTrue(out["local"])
            self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
