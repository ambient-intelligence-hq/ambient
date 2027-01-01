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


if __name__ == "__main__":
    unittest.main()
