"""Deleting a video or a collection: what goes, and what stays searchable.

A real SQLite index and temp files; the file table is an in-memory stand-in.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ambient.config import settings
from ambient.index.registry import DEFAULT_COLLECTION, ensure_default_collection
from ambient.index.store.sqlite import SqliteSegmentIndex
from ambient.index.types import SearchQuery, Segment
from ambient.server import file_cleanup
from ambient.server.routes import index as index_routes
from ambient.server.routes import managed_agents as ma


class MemFiles:
    def __init__(self, rows):
        self.rows = {r["video_id"]: dict(r) for r in rows}

    async def get_file(self, file_id):
        return self.rows.get(file_id)

    async def delete_file(self, file_id):
        return self.rows.pop(file_id, None)

    async def find_files(self, collection_id=None, index_status=None, limit=100):
        return [r for r in self.rows.values() if collection_id is None or r.get("collection_id") == collection_id]

    async def update_file(self, file_id, fn):
        self.rows[file_id] = fn(self.rows[file_id])
        return self.rows[file_id]


class Ingest:
    def __init__(self):
        self.queued = []

    async def enqueue(self, video_id, job="describe"):
        self.queued.append((video_id, job))


class DeleteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.videos = os.path.join(self.tmp, "videos")
        os.makedirs(self.videos)
        p = mock.patch.multiple(settings, video_folder=self.videos, s3_bucket=None)
        p.start()
        self.addCleanup(p.stop)
        self.index = SqliteSegmentIndex(os.path.join(self.tmp, "idx.sqlite"))
        await self.index.connect()
        self.addAsyncCleanup(self.index.close)
        await ensure_default_collection(self.index)
        await self.index.put_collection({"id": "col_a", "name": "a", "index": {}})
        self.files = MemFiles([])
        self.ingest = Ingest()
        self.request = SimpleNamespace(
            headers={}, state=SimpleNamespace(read_only=False),
            app=SimpleNamespace(state=SimpleNamespace(store=self.files, index=self.index, ingest=self.ingest,
                                                      broker=None)))

    async def _add(self, video_id, collection_id="col_a", link_to=None):
        path = os.path.join(self.videos, f"{video_id}.mp4")
        if link_to:
            os.symlink(link_to, path)
        else:
            with open(path, "wb") as f:
                f.write(b"video")
        self.files.rows[video_id] = {"video_id": video_id, "collection_id": collection_id, "local_path": path,
                                     "r2_key": None, "index_status": "ready"}
        await self.index.replace_segments(video_id, collection_id,
                                          [Segment(start=0, end=5, caption=f"a red forklift in {video_id}")], {})
        return path

    async def _hits(self, collection_id):
        # What a search of this collection can return: one segment per video here.
        hits = await self.index.search_bm25(SearchQuery(text="forklift", collection_id=collection_id), 10)
        videos = sorted(v["video_id"] for v in await self.index.list_videos(collection_id))
        self.assertEqual(len(hits), len(videos))
        return videos

    async def test_deleting_a_file_removes_it_from_search_and_disk(self):
        path = await self._add("vid_1")
        await self._add("vid_2")
        self.assertEqual(await self._hits("col_a"), ["vid_1", "vid_2"])
        out = await ma.delete_file("vid_1", self.request)
        self.assertEqual(out, {"type": "file_deleted", "id": "vid_1"})
        self.assertEqual(await self._hits("col_a"), ["vid_2"])
        self.assertFalse(os.path.exists(path))
        self.assertNotIn("vid_1", self.files.rows)

    async def test_an_imports_link_is_removed_but_not_its_source(self):
        source = os.path.join(self.tmp, "dataset.mp4")
        with open(source, "wb") as f:
            f.write(b"original")
        link = await self._add("vid_1", link_to=source)
        await ma.delete_file("vid_1", self.request)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(os.path.exists(source))

    async def test_a_file_outside_the_video_folder_is_left_alone(self):
        await self._add("vid_1")
        outside = os.path.join(self.tmp, "elsewhere.mp4")
        with open(outside, "wb") as f:
            f.write(b"not ours")
        self.files.rows["vid_1"]["local_path"] = outside
        await ma.delete_file("vid_1", self.request)
        self.assertTrue(os.path.exists(outside))
        self.assertEqual(await self._hits("col_a"), [])

    async def test_the_object_storage_copy_goes_too_but_only_under_our_prefix(self):
        deleted = []
        client = SimpleNamespace(bucket="bkt", s3=SimpleNamespace(
            delete_object=lambda Bucket, Key: deleted.append((Bucket, Key))))
        with mock.patch.multiple(settings, s3_bucket="bkt", s3_video_base_key="videos"), \
                mock.patch("ambient.utils.s3.get_s3_client", lambda: client):
            self.assertTrue(file_cleanup._remove_object("videos/vid_1.mp4"))
            self.assertFalse(file_cleanup._remove_object("datasets/shared/clip.mp4"))
            self.assertFalse(file_cleanup._remove_object(None))
        self.assertEqual(deleted, [("bkt", "videos/vid_1.mp4")])

    async def test_a_missing_file_is_404(self):
        from ambient.server.errors import APIError
        with self.assertRaises(APIError) as ctx:
            await ma.delete_file("vid_none", self.request)
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_deleting_a_collection_keeps_its_videos_searchable_without_reindexing(self):
        await self._add("vid_1")
        await self._add("vid_2")
        out = await index_routes.delete_collection("col_a", self.request, delete_files=False)
        self.assertEqual(out["files"], 2)
        self.assertFalse(out["files_deleted"])
        self.assertFalse(out["reindexed"])
        self.assertEqual(self.ingest.queued, [])
        self.assertEqual(await self._hits(DEFAULT_COLLECTION), ["vid_1", "vid_2"])
        self.assertEqual(await self._hits("col_a"), [])
        self.assertIsNone(await self.index.get_collection("col_a"))
        for row in self.files.rows.values():
            self.assertEqual(row["collection_id"], DEFAULT_COLLECTION)
            self.assertEqual(row["index_status"], "ready")

    async def test_a_collection_with_another_embedding_model_is_reindexed_on_delete(self):
        await self.index.put_collection({"id": "col_a", "name": "a", "index": {"embedding_model": "other-model"}})
        await self._add("vid_1")
        out = await index_routes.delete_collection("col_a", self.request, delete_files=False)
        self.assertTrue(out["reindexed"])
        self.assertEqual(self.ingest.queued, [("vid_1", "index")])
        self.assertEqual(self.files.rows["vid_1"]["index_status"], "pending")
        self.assertEqual(await self._hits(DEFAULT_COLLECTION), [])

    async def test_deleting_a_collection_with_its_files_removes_everything(self):
        path = await self._add("vid_1")
        await self._add("vid_keep", collection_id=DEFAULT_COLLECTION)
        out = await index_routes.delete_collection("col_a", self.request, delete_files=True)
        self.assertTrue(out["files_deleted"])
        self.assertEqual(list(self.files.rows), ["vid_keep"])
        self.assertFalse(os.path.exists(path))
        self.assertEqual(await self._hits(DEFAULT_COLLECTION), ["vid_keep"])
        self.assertEqual(self.ingest.queued, [])


if __name__ == "__main__":
    unittest.main()
