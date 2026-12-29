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
                  mock.patch.object(settings, "video_cache_max_gb", 0.0),
                  mock.patch.object(settings, "video_cache_min_free_gb", 0.0)):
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


class MakeRoom(Case):
    """Room is made before a download, against what the disk really has free."""

    def disk(self, free: int):
        """Pretend the volume has `free` bytes free; removing a file frees its size."""
        state = {"free": free}
        real_remove = os.remove

        def remove(path):
            state["free"] += os.path.getsize(path)
            real_remove(path)
        for p in (mock.patch.object(sources, "_free_bytes", lambda: state["free"]),
                  mock.patch.object(sources.os, "remove", remove)):
            p.start()
            self.addCleanup(p.stop)
        return state

    def store(self):
        self.bucket({"videos/vid_new.mp4": b"n" * 3_000_000})
        mb = b"x" * 1_000_000
        self.put("vid_a", mb, age=300)         # oldest, in object storage
        self.put("vid_b", mb, age=200)         # an upload with no other copy
        self.put("vid_c", mb, age=100)         # newest, from the Hub
        return Store({"video_id": "vid_a", "r2_key": "videos/vid_a.mp4"},
                     {"video_id": "vid_b", "source_type": "upload"},
                     {"video_id": "vid_c", "source_type": "hf", "source_uri": "hf://datasets/o/s/c.mp4"},
                     {"video_id": "vid_new", "r2_key": "videos/vid_new.mp4", "size_bytes": 3_000_000})

    async def test_the_oldest_refetchable_files_go_until_the_download_fits(self):
        store = self.store()
        self.disk(1_500_000)
        self.assertEqual(await sources.make_room(store, 2_000_000), 1)      # vid_a alone frees enough
        self.assertEqual(sorted(os.listdir(self.videos)), ["vid_b.mp4", "vid_c.mp4"])

    async def test_the_free_floor_is_kept_too(self):
        store = self.store()
        self.disk(2_100_000)
        with mock.patch.object(settings, "video_cache_min_free_gb", 0.001):  # keep 1 MB spare
            self.assertEqual(await sources.make_room(store, 2_000_000), 1)

    async def test_it_says_so_when_only_files_with_no_other_copy_are_left(self):
        store = self.store()
        self.disk(100_000)
        with self.assertRaisesRegex(sources.DiskFull, "not enough disk for a 5.00 GB video"):
            await sources.make_room(store, 5_000_000_000)
        self.assertEqual(os.listdir(self.videos), ["vid_b.mp4"])            # the upload is never removed

    async def test_a_fetch_makes_room_before_it_downloads(self):
        store = self.store()
        self.disk(1_000_000)
        seen = []
        real = sources._from_bucket
        def fetch(rec):
            seen.append(sorted(os.listdir(self.videos)))                    # what is left when it starts
            return real(rec)
        with mock.patch.object(sources, "_from_bucket", fetch):
            path = await sources.ensure_local(store, "vid_new")
        self.assertEqual(seen, [["vid_b.mp4"]])                             # vid_a and vid_c went first
        self.assertEqual(os.path.getsize(path), 3_000_000)

    async def test_with_room_to_spare_nothing_is_removed(self):
        store = self.store()
        self.disk(10_000_000_000)
        self.assertEqual(await sources.make_room(store, 2_000_000), 0)
        self.assertEqual(len(os.listdir(self.videos)), 3)


class HubCache(unittest.TestCase):
    def test_the_repo_is_read_from_a_hub_uri(self):
        self.assertEqual(sources._hub_repo("hf://datasets/PerceptronAI/EgoHome/data/test/a.mp4"), "PerceptronAI/EgoHome")
        self.assertEqual(sources._hub_repo("hf://datasets/org/name@main/x.mp4"), "org/name")
        self.assertIsNone(sources._hub_repo("s3://bucket/a.mp4"))
        self.assertEqual(sources.drop_hub_cache("s3://bucket/a.mp4"), 0)

    def test_only_that_datasets_revisions_are_deleted(self):
        rev = lambda h: SimpleNamespace(commit_hash=h)
        info = mock.Mock(repos=[SimpleNamespace(repo_type="dataset", repo_id="o/n", revisions=[rev("a"), rev("b")]),
                                SimpleNamespace(repo_type="dataset", repo_id="o/other", revisions=[rev("c")]),
                                SimpleNamespace(repo_type="model", repo_id="o/n", revisions=[rev("d")])])
        info.delete_revisions.return_value = mock.Mock(expected_freed_size=5)
        with mock.patch("huggingface_hub.scan_cache_dir", return_value=info):
            self.assertEqual(sources.drop_hub_cache("hf://datasets/o/n/v.mp4"), 5)
        info.delete_revisions.assert_called_once_with("a", "b")


class Materialize(Case):
    async def test_a_bucket_download_is_moved_into_the_cache_not_linked(self):
        conn = connectors.ObjectStoreConnector.__new__(connectors.ObjectStoreConnector)
        def download_file(bucket, key, dest):
            with open(dest, "wb") as f:
                f.write(b"clip")
        conn._client = lambda scheme: SimpleNamespace(download_file=download_file)
        from ambient.index.types import SourceRef
        handle = await conn.open(SourceRef(uri="s3://b/a.mp4", source_type="s3"))
        self.assertTrue(handle.owned)
        dest = await connectors.materialize(handle, "vid_s")
        self.assertFalse(os.path.islink(dest))
        self.assertFalse(os.path.exists(handle.local_path))                # nothing left behind in _imports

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
