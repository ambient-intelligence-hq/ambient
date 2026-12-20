"""Imports carry on after a restart and leave files in flight alone."""
from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from ambient.index.connectors import video_id_for
from ambient.server import indexing
from ambient.server.indexing import ImportRunner

COL = {"id": "col_1", "index": {}}


class Ref:
    def __init__(self, n, etag="e1"):
        self.uri, self.filename, self.etag = f"file:///src/{n}.mp4", f"{n}.mp4", etag
        self.duration_s, self.meta, self.source_type = 10.0, {}, "file"
        self.span = None


class Connector:
    def __init__(self, refs):
        self.refs, self.opened = refs, []

    async def list(self, uri, glob=None, limit=None, options=None):
        for r in self.refs:
            yield r

    async def open(self, ref):
        self.opened.append(ref.uri)
        return ref


class Files:
    def __init__(self):
        self.rows: dict[str, dict] = {}

    async def get_file(self, vid):
        return self.rows.get(vid)

    async def put_file(self, rec):
        self.rows[rec["video_id"]] = rec

    async def count_files_by_status(self, key, value):
        out: dict[str, int] = {}
        for r in self.rows.values():
            if r.get(key) == value:
                out[r["index_status"]] = out.get(r["index_status"], 0) + 1
        return out


class Index:
    def __init__(self):
        self.imports: dict[str, dict] = {}
        self.deleted: list[str] = []

    async def get_collection(self, cid):
        return COL if cid == "col_1" else None

    async def put_import(self, rec):
        self.imports[rec["id"]] = dict(rec)
        return rec

    async def get_import(self, iid):
        rec = self.imports.get(iid)
        return dict(rec) if rec else None

    async def list_imports(self, limit=100):
        return [dict(r) for r in self.imports.values()]

    async def delete_video(self, vid):
        self.deleted.append(vid)


class Redis:
    """Just enough of Redis for the import lock."""

    def __init__(self):
        self.kv: dict[str, str] = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.kv:
            return None
        self.kv[key] = value
        return True

    async def get(self, key):
        return self.kv.get(key)

    async def expire(self, key, seconds):
        return key in self.kv

    async def delete(self, key):
        self.kv.pop(key, None)


class Ingest:
    def __init__(self, redis=None):
        self.redis, self.queued = redis, []

    async def enqueue(self, vid, job="index"):
        self.queued.append(vid)


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.files, self.index, self.redis = Files(), Index(), Redis()
        self.refs = [Ref(n) for n in range(5)]
        self.connector = Connector(self.refs)

        async def materialize(handle, vid):
            return f"/videos/{vid}.mp4"

        async def no_thumbs(_vid):
            return False

        for p in (mock.patch.object(indexing, "build_connector", lambda uri, hf_token=None: self.connector),
                  mock.patch.object(indexing, "materialize", materialize),
                  mock.patch.object(indexing, "upload_source", lambda *a: None),
                  mock.patch.object(indexing.thumbnails, "remove_all", no_thumbs),
                  mock.patch.object(indexing, "resolve_collection", self._collection)):
            p.start()
            self.addCleanup(p.stop)

    async def _collection(self, index, cid):
        return await index.get_collection(cid or "col_1")

    def runner(self, redis=True):
        r = ImportRunner(self.files, self.index, Ingest(self.redis if redis else None))
        self.addAsyncCleanup(r.stop)
        return r

    def vid(self, n):
        return video_id_for(self.refs[n], "col_1")

    async def start(self, runner, **body):
        rec = await runner.start({"uri": "file:///src", "collection_id": "col_1", **body})
        await runner.tasks[rec["id"]]
        return rec["id"]


class ResumeTests(Base):
    async def test_an_import_runs_to_the_end_and_lets_go_of_its_lock(self):
        r = self.runner()
        iid = await self.start(r)
        rec = self.index.imports[iid]
        self.assertEqual((rec["counts"]["queued"], rec["queueing_done"]), (5, True))
        self.assertEqual(len(r.ingest.queued), 5)
        self.assertEqual(self.redis.kv, {})

    async def test_another_worker_carries_on_an_interrupted_import_without_requeueing(self):
        first = self.runner()
        gate = asyncio.Event()
        real_open = self.connector.open

        async def stall_on_third(ref):
            if ref is self.refs[2]:
                await gate.wait()
            return await real_open(ref)

        self.connector.open = stall_on_third
        rec = await first.start({"uri": "file:///src", "collection_id": "col_1", "limit": 5})
        iid = rec["id"]
        for _ in range(50):
            await asyncio.sleep(0)
        self.assertEqual(len(first.ingest.queued), 2)

        second = self.runner()
        self.assertEqual(await second.resume_unfinished(), [])      # first still holds the lock
        await first.stop()                                          # "restart": worker goes away
        self.assertEqual(self.index.imports[iid]["status"], "running")
        self.connector.open = real_open
        self.assertEqual(await second.resume_unfinished(), [iid])
        await second.tasks[iid]

        rec = self.index.imports[iid]
        self.assertEqual((rec["counts"]["queued"], rec["counts"]["failed_to_queue"], rec["queueing_done"]),
                         (5, 0, True))
        self.assertEqual(len(second.ingest.queued), 3)              # only the three not yet queued
        self.assertEqual(self.index.deleted, [])
        self.assertEqual(rec["options"], {"limit": 5})
        self.assertEqual(await second.resume_unfinished(), [])      # finished: nothing to pick up

    async def test_finished_cancelled_and_dry_run_imports_are_not_picked_up(self):
        r = self.runner()
        await self.start(r)
        await self.index.put_import({"id": "imp_c", "status": "cancelled", "uri": "file:///src"})
        await self.index.put_import({"id": "imp_e", "status": "estimated", "uri": "file:///src"})
        self.assertEqual(await self.runner().resume_unfinished(), [])

    async def test_a_source_that_can_no_longer_be_listed_ends_the_import_with_an_error(self):
        await self.index.put_import({"id": "imp_x", "status": "running", "uri": "file:///gone",
                                     "collection_id": "col_1", "counts": {"listed": 3, "queued": 0}, "errors": []})

        def gone(uri, hf_token=None):
            raise FileNotFoundError("no such folder")

        r = self.runner()
        with mock.patch.object(indexing, "build_connector", gone), self.assertLogs("ambient.server.indexing", "ERROR"):
            await r.resume_unfinished()
            await r.tasks["imp_x"]
        rec = self.index.imports["imp_x"]
        self.assertTrue(rec["queueing_done"])
        self.assertIn("no such folder", rec["errors"][-1]["message"])
        self.assertEqual((await r.view(rec))["status"], "failed")

    async def test_without_redis_a_single_process_still_resumes(self):
        await self.index.put_import({"id": "imp_y", "status": "running", "uri": "file:///src",
                                     "collection_id": "col_1", "counts": {"listed": 5, "queued": 0}, "errors": []})
        r = self.runner(redis=False)
        self.assertEqual(await r.resume_unfinished(), ["imp_y"])
        await r.tasks["imp_y"]
        self.assertEqual(self.index.imports["imp_y"]["counts"]["queued"], 5)


class InFlightTests(Base):
    async def test_a_second_import_leaves_files_still_being_indexed_alone(self):
        r = self.runner()
        await self.start(r)                       # all five now "pending"
        self.files.rows[self.vid(0)]["index_status"] = "processing"
        self.files.rows[self.vid(1)]["index_status"] = "ready"
        before = len(r.ingest.queued)
        second = await self.start(r)
        counts = self.index.imports[second]["counts"]
        self.assertEqual((counts["skipped_in_flight"], counts["skipped_duplicate"], counts["queued"]), (4, 1, 0))
        self.assertEqual(len(r.ingest.queued), before)
        self.assertEqual(self.index.deleted, [])
        self.assertEqual((await r.view(self.index.imports[second]))["status"], "completed")

    async def test_changed_content_is_still_reindexed(self):
        r = self.runner()
        await self.start(r)
        for row in self.files.rows.values():
            row["index_status"] = "ready"
        self.refs[0].etag = "e2"
        second = await self.start(r)
        counts = self.index.imports[second]["counts"]
        self.assertEqual((counts["queued"], counts["skipped_duplicate"]), (1, 4))
        self.assertEqual(self.index.deleted, [self.vid(0)])

    async def test_a_new_recipe_reindexes_finished_files_but_not_ones_in_flight(self):
        r = self.runner()
        await self.start(r)
        for n in range(1, 5):
            self.files.rows[self.vid(n)]["index_status"] = "ready"
        second = await self.start(r, index={"segment_seconds": 20})
        counts = self.index.imports[second]["counts"]
        self.assertEqual((counts["queued"], counts["skipped_in_flight"]), (4, 1))


if __name__ == "__main__":
    unittest.main()
