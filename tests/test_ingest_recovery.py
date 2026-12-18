"""Recovering an ingest job whose worker died, and reading a video's length
while an E2B box is active. No network: a fake store and fake tools, plus the
real Store against Postgres when one is reachable."""
from __future__ import annotations

import asyncio
import copy
import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

from ambient.config import settings
from ambient.server.ingest import IngestWorker


def _ago(seconds: float) -> str:
    t = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return t.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class _Store:
    """update_file as the real Store does it: None from the mutator writes nothing."""

    def __init__(self, rec: dict) -> None:
        self.rec = rec
        self.writes = 0

    async def update_file(self, file_id, mutator):
        rec = copy.deepcopy(self.rec)
        changed = mutator(rec)
        if changed is None:
            return rec
        changed["updated_at"] = _ago(0)
        self.rec = changed
        self.writes += 1
        return changed


class ClaimTest(unittest.IsolatedAsyncioTestCase):
    def worker(self, rec: dict) -> tuple[IngestWorker, _Store]:
        store = _Store(rec)
        return IngestWorker(store), store

    async def test_a_row_someone_may_be_working_is_left_untouched(self):
        # The case that left a YouTube import queued: a worker died mid-download,
        # its job was reclaimed a little before the row counted as stale, and the
        # skipped claim reset updated_at, so the sweeper waited another stale period.
        touched = _ago(settings.ingest_stale_seconds - 5)
        worker, store = self.worker({"description_status": "processing", "updated_at": touched})
        self.assertFalse(await worker._claim("vid_1"))
        self.assertEqual((store.writes, store.rec["updated_at"]), (0, touched))

    async def test_a_ready_row_is_left_untouched(self):
        touched = _ago(60)
        worker, store = self.worker({"description_status": "ready", "updated_at": touched})
        self.assertFalse(await worker._claim("vid_1"))
        self.assertEqual((store.writes, store.rec["updated_at"]), (0, touched))

    async def test_a_stale_or_pending_row_is_claimed(self):
        for status, age in (("processing", settings.ingest_stale_seconds + 5), ("pending", 1)):
            worker, store = self.worker({"description_status": status, "updated_at": _ago(age)})
            self.assertTrue(await worker._claim("vid_1"), status)
            self.assertEqual((store.writes, store.rec["description_status"]), (1, "processing"))

    async def test_a_row_out_of_attempts_is_marked_failed(self):
        worker, store = self.worker({"description_status": "pending", "updated_at": _ago(1),
                                     "description_attempts": settings.ingest_max_attempts})
        self.assertFalse(await worker._claim("vid_1"))
        self.assertEqual((store.writes, store.rec["description_status"]), (1, "failed"))


class LengthTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_length_is_read_on_the_host_while_a_box_is_active(self):
        # An index job publishes its E2B box; the sandbox tools have no length probe.
        from ambient.index import media
        from ambient.tools import rangeproxy_video_tools as rp
        from ambient.tools.video_backend import current_media_box

        token = current_media_box.set(object())
        try:
            with mock.patch.object(media, "local_source", return_value=None), \
                    mock.patch.object(rp.RangeProxyVideoFrameTools, "probe_duration", return_value=150.0) as probe:
                self.assertEqual(await media.probe_duration("vid_1"), 150.0)
            probe.assert_called_once()
        finally:
            current_media_box.reset(token)


PG = os.environ.get("TEST_DATABASE_URL") or settings.database_url


class StoreTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        from ambient.server.store import Store
        self.store = Store(PG)
        try:
            await asyncio.wait_for(self.store.connect(), 5)
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"no Postgres at the test database: {exc}")
        # A row no ingest worker or sweeper picks up: it has no description or index status.
        self.file_id = f"vid_test_{uuid.uuid4().hex[:12]}"
        await self.store.put_file({"id": self.file_id, "video_id": self.file_id, "filename": "t.mp4"})

    async def asyncTearDown(self) -> None:
        if hasattr(self, "file_id"):
            await self.store.delete_file(self.file_id)
            await self.store.close()

    async def test_a_mutator_returning_none_writes_nothing(self):
        before = await self.store.get_file(self.file_id)
        out = await self.store.update_file(self.file_id, lambda rec: None)
        after = await self.store.get_file(self.file_id)
        self.assertEqual((out["updated_at"], after["updated_at"]), (before["updated_at"], before["updated_at"]))
        await asyncio.sleep(0.01)
        changed = await self.store.update_file(self.file_id, lambda rec: {**rec, "filename": "u.mp4"})
        self.assertEqual((await self.store.get_file(self.file_id))["filename"], "u.mp4")
        self.assertGreater(changed["updated_at"], before["updated_at"])


if __name__ == "__main__":
    unittest.main()
