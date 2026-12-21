"""A video's file is a cache: a host that does not have it fetches it again from
object storage or from where it was imported, and says so when it cannot."""
from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ambient.config import settings
from ambient.index import connectors
from ambient.index.types import SourceHandle
from ambient.server import sources


def read(path):
    with open(path, "rb") as f:
        return f.read()


class Store:
    def __init__(self, *recs):
        self.rows = {r["video_id"]: r for r in recs}

    async def get_file(self, vid):
        return self.rows.get(vid)


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.videos = os.path.join(self.dir.name, "videos")
        os.makedirs(self.videos)
        for p in (mock.patch.object(settings, "video_folder", self.videos),
                  mock.patch.object(settings, "video_cache_max_gb", 0.0)):
            p.start()
            self.addCleanup(p.stop)

    def bucket(self, objects: dict | None):
        """Object storage holding `objects` ({key: bytes}); None = not configured."""
        def download_file(bucket, key, dest):
            with open(dest, "wb") as f:
                f.write(objects[key])
        client = SimpleNamespace(bucket="b" if objects is not None else None, s3=SimpleNamespace(download_file=download_file))
        p = mock.patch.object(sources, "get_s3_client", lambda: client)
        p.start()
        self.addCleanup(p.stop)

    def put(self, vid, data=b"x" * 10, age=0.0):
        path = os.path.join(self.videos, f"{vid}.mp4")
        with open(path, "wb") as f:
            f.write(data)
        if age:
            t = os.stat(path).st_mtime - age
            os.utime(path, (t, t))
        return path


class EnsureLocal(Case):
    async def test_a_file_that_is_here_is_used_as_it_is(self):
        self.bucket(None)
        path = self.put("vid_a")
        self.assertEqual(await sources.ensure_local(Store(), "vid_a"), path)

    async def test_a_missing_file_comes_back_from_object_storage(self):
        self.bucket({"videos/vid_a.mp4": b"from the bucket"})
        store = Store({"video_id": "vid_a", "r2_key": "videos/vid_a.mp4", "source_type": "upload"})
        # The agent's tools read object storage themselves: nothing is fetched for them.
        self.assertIsNone(await sources.ensure_local(store, "vid_a", whole=False))
        self.assertEqual(os.listdir(self.videos), [])
        path = await sources.ensure_local(store, "vid_a")
        self.assertEqual(read(path), b"from the bucket")

    async def test_a_link_to_a_download_cache_that_is_gone_is_replaced(self):
        # What a redeploy left of a Hub import: a link in VIDEO_FOLDER to a file that no longer exists.
        os.symlink(os.path.join(self.dir.name, "cache-that-is-gone", "a.mp4"), os.path.join(self.videos, "vid_a.mp4"))
        self.bucket(None)
        fetched = os.path.join(self.dir.name, "download", "a.mp4")
        os.makedirs(os.path.dirname(fetched))
        seen = {}

        class Hub:
            async def open(self, ref):
                seen["ref"] = ref
                with open(fetched, "wb") as f:
                    f.write(b"from the hub")
                return SourceHandle(local_path=fetched, span=ref.span, owned=True)

        store = Store({"video_id": "vid_a", "source_type": "hf", "source_uri": "hf://datasets/org/set/a.mp4",
                       "source_span": None, "metadata": {"path": "a.mp4"}})
        with mock.patch.object(sources, "build_connector", lambda uri: Hub()):
            path = await sources.ensure_local(store, "vid_a", whole=False)
        self.assertEqual((seen["ref"].uri, seen["ref"].span), ("hf://datasets/org/set/a.mp4", None))
        self.assertFalse(os.path.islink(path))                    # the file itself, not a link into a cache
        self.assertEqual(read(path), b"from the hub")
        self.assertFalse(os.path.exists(fetched))                 # moved, not copied

    async def test_a_packed_episode_is_asked_for_with_its_span(self):
        self.bucket(None)
        seen = {}

        class Hub:
            async def open(self, ref):
                seen["span"] = ref.span
                raise RuntimeError("stop here")

        store = Store({"video_id": "vid_e", "source_type": "hf", "source_uri": "hf://datasets/org/robot/videos/f.mp4",
                       "source_span": [12.5, 30.0], "metadata": {"episode_index": 3}})
        with mock.patch.object(sources, "build_connector", lambda uri: Hub()), \
                self.assertRaisesRegex(sources.SourceMissing, r"could not fetch .* from hf://datasets/org/robot/videos/f.mp4: RuntimeError: stop here"):
            await sources.ensure_local(store, "vid_e")
        self.assertEqual(seen["span"], (12.5, 30.0))

    async def test_a_file_with_nowhere_to_come_from_says_so(self):
        self.bucket(None)
        for rec in ({"video_id": "vid_u", "source_type": "upload"},
                    {"video_id": "vid_u", "source_type": "file", "source_uri": "file:///home/someone/a.mp4"},
                    {"video_id": "vid_u", "source_type": "upload", "r2_key": "videos/vid_u.mp4"}):   # a key, but no bucket here
            with self.assertRaisesRegex(sources.SourceMissing, "not on this server and cannot be fetched again"):
                await sources.ensure_local(Store(rec), "vid_u")
        self.assertIsNone(await sources.ensure_local(Store(), "vid_unknown"))


class Cache(Case):
    async def test_the_cache_drops_the_oldest_files_that_can_be_fetched_again(self):
        self.bucket({})
        mb = b"x" * 1_000_000
        self.put("vid_old", mb, age=300)       # in object storage
        self.put("vid_mid", mb, age=200)       # an upload with no other copy
        self.put("vid_busy", mb, age=150)      # fetchable, but being indexed
        self.put("vid_new", mb, age=100)       # from the Hub
        self.put("vid_kept", mb, age=400)      # the one just fetched
        store = Store({"video_id": "vid_old", "r2_key": "videos/vid_old.mp4"},
                      {"video_id": "vid_mid", "source_type": "upload"},
                      {"video_id": "vid_busy", "r2_key": "k", "index_status": "processing"},
                      {"video_id": "vid_new", "source_type": "hf", "source_uri": "hf://datasets/o/s/n.mp4"},
                      {"video_id": "vid_kept", "r2_key": "videos/vid_kept.mp4"})
        self.assertEqual(await sources.trim_cache(store), 0)                 # no limit set: nothing is removed
        with mock.patch.object(settings, "video_cache_max_gb", 0.0035):      # room for three and a half
            self.assertEqual(await sources.trim_cache(store, keep={"vid_kept"}), 2)
        self.assertEqual(sorted(os.listdir(self.videos)), ["vid_busy.mp4", "vid_kept.mp4", "vid_mid.mp4"])


class Materialize(Case):
    async def test_a_downloaded_file_is_moved_and_a_users_file_is_linked(self):
        cache = os.path.join(self.dir.name, "hub-cache")
        os.makedirs(os.path.join(cache, "blobs"))
        os.makedirs(os.path.join(cache, "snapshots"))
        blob, pointer = os.path.join(cache, "blobs", "abc"), os.path.join(cache, "snapshots", "a.mp4")
        with open(blob, "wb") as f:
            f.write(b"video")
        os.symlink(blob, pointer)                                  # how the Hub's cache hands out a file
        dest = await connectors.materialize(SourceHandle(local_path=pointer, owned=True), "vid_h")
        self.assertFalse(os.path.islink(dest))
        self.assertEqual(read(dest), b"video")
        mine = os.path.join(self.dir.name, "mine.mp4")
        with open(mine, "wb") as f:
            f.write(b"mine")
        dest = await connectors.materialize(SourceHandle(local_path=mine), "vid_m")
        self.assertTrue(os.path.islink(dest) and os.path.exists(mine))    # a user's file stays where it is


if __name__ == "__main__":
    unittest.main()
