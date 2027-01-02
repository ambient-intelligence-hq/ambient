"""A running index job keeps its row fresh, so it is never taken for a dead worker's
and indexed a second time alongside itself."""
import asyncio
import copy
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from ambient.server import indexing


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _is_stale(updated_at, seconds) -> bool:
    if not updated_at:
        return True
    t = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    return datetime.now(timezone.utc) - t > timedelta(seconds=seconds)


class MemStore:
    def __init__(self, rec):
        self.rec, self.touches = rec, 0

    async def update_file(self, file_id, mutator):
        self.rec = mutator(copy.deepcopy(self.rec))
        self.rec["updated_at"] = _now()
        self.touches += 1
        return self.rec

    async def get_file(self, file_id):
        return copy.deepcopy(self.rec)


class TestIndexJobStaysAlive(unittest.IsolatedAsyncioTestCase):
    async def test_a_long_job_is_not_taken_for_dead(self):
        store = MemStore({"video_id": "v", "index_status": "pending", "index_attempts": 0, "collection_id": "c"})
        runs = []

        class SlowPipeline:
            def __init__(self, *a, **k):
                pass

            async def run(self, video_id, *a, **k):
                runs.append(video_id)
                await asyncio.sleep(3.5)                 # longer than stale_seconds below

        kw = dict(max_attempts=3, stale_seconds=2, is_stale=_is_stale)
        with mock.patch.object(indexing, "resolve_collection", mock.AsyncMock(return_value={"id": "c"})), \
             mock.patch.object(indexing, "resolve_index_config", lambda c, o: None), \
             mock.patch.object(indexing.sources, "ensure_local", mock.AsyncMock()), \
             mock.patch.object(indexing.media, "local_source", lambda v: "/v.mp4"), \
             mock.patch.object(indexing, "IndexPipeline", SlowPipeline), \
             mock.patch.object(indexing.settings, "index_thumbnails", False):
            first = asyncio.create_task(indexing.run_index_job(store, None, "v", **kw))
            await asyncio.sleep(2.8)                     # past stale_seconds since the claim
            second = await indexing.run_index_job(store, None, "v", **kw)   # a second delivery
            self.assertIsNone(second)
            self.assertIsNone(await first)
        self.assertEqual(runs, ["v"])                    # indexed once, not twice
        self.assertGreaterEqual(store.touches, 3)        # the claim, then beats while it ran
        self.assertEqual(store.rec["index_attempts"], 1)


class TestIndexJobWaitsForItsVideo(unittest.IsolatedAsyncioTestCase):
    async def test_a_fetch_that_cannot_happen_yet_waits_without_using_attempts(self):
        store = MemStore({"video_id": "v", "index_status": "pending", "index_attempts": 0, "collection_id": "c"})
        kw = dict(max_attempts=3, stale_seconds=300, is_stale=_is_stale)
        full = mock.AsyncMock(side_effect=indexing.sources.DiskFull("not enough disk for a 1.00 GB video"))
        with mock.patch.object(indexing, "resolve_collection", mock.AsyncMock(return_value={"id": "c"})), \
             mock.patch.object(indexing, "resolve_index_config", lambda c, o: None), \
             mock.patch.object(indexing.sources, "ensure_local", full):
            for n in range(1, indexing.FETCH_WAITS + 1):
                self.assertEqual(await indexing.run_index_job(store, None, "v", **kw), "later")
                self.assertEqual((store.rec["index_status"], store.rec["index_attempts"], store.rec["index_fetch_waits"]),
                                 ("pending", 0, n))
            self.assertIn("not enough disk", store.rec["index_error"])
            # Still no room after every wait: it fails, saying why.
            self.assertIsNone(await indexing.run_index_job(store, None, "v", **kw))
            self.assertEqual(store.rec["index_status"], "failed")

    def test_the_waits_grow_and_stay_under_the_sweepers_stale_time(self):
        self.assertEqual([indexing.fetch_wait_seconds(n) for n in range(1, 6)], [30, 60, 120, 240, 240])


if __name__ == "__main__":
    unittest.main()
