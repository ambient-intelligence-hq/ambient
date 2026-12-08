"""Posters and thumbnails: written once, served without ffmpeg afterwards."""
from __future__ import annotations

import base64
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ambient.config import settings
from ambient.server import media_urls, thumbnails
from ambient.server.routes import index as index_routes

JPEG = b"\xff\xd8fakejpeg\xff\xd9"
DATA_URL = "data:image/jpeg;base64," + base64.b64encode(JPEG).decode()


class Renders:
    """Counts ffmpeg calls (media.sample_frames)."""

    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    async def __call__(self, video_id, start, end, n, *, max_dim=512, duration=None):
        self.calls.append((video_id, round(start, 1), max_dim))
        if self.fail:
            raise RuntimeError("no source")
        return [SimpleNamespace(frame_url=DATA_URL, timestamp=start)]


class S3:
    bucket = "bkt"

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.heads = 0
        self.s3 = self

    def object_exists(self, key):
        self.heads += 1
        return key in self.objects

    def put_object(self, Bucket, Key, Body, **_kw):
        self.objects[Key] = Body

    def list_objects_v2(self, Bucket, Prefix, **_kw):
        return {"Contents": [{"Key": k} for k in self.objects if k.startswith(Prefix)]}

    def delete_objects(self, Bucket, Delete):
        for o in Delete["Objects"]:
            self.objects.pop(o["Key"], None)

    def get_presigned_url(self, key, expires_in=300):
        return f"https://store.example/{key}?sig=1"


class Base(unittest.IsolatedAsyncioTestCase):
    bucket: str | None = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.renders, self.s3 = Renders(), S3()
        thumbnails._known.clear()
        for p in (mock.patch.multiple(settings, video_folder=self.tmp.name, s3_bucket=self.bucket,
                                      thumbnail_max_dim=480, thumbnail_max_per_video=400),
                  mock.patch.object(thumbnails.media, "sample_frames", self.renders),
                  mock.patch.object(media_urls, "_client", self.s3)):
            p.start()
            self.addCleanup(p.stop)


class TimesTests(unittest.TestCase):
    def test_times(self):
        self.assertEqual(thumbnails.thumb_time(10, 20), 10.5)
        self.assertEqual(thumbnails.thumb_time(10, 10.4), 10.2)
        self.assertEqual(thumbnails.poster_time(3), 0.3)
        self.assertEqual(thumbnails.poster_time(600), 1.0)
        self.assertEqual(thumbnails.object_key("vid", 10.5), "thumbs/vid/00000105.jpg")


class LocalTests(Base):
    async def test_indexing_writes_a_poster_and_one_per_segment_once(self):
        made = await thumbnails.prewarm("vid", [(0, 10), (10, 20), (20, 30)], 30)
        self.assertEqual(made, 4)
        self.assertEqual(sorted(os.listdir(os.path.join(self.tmp.name, ".thumbs", "vid"))),
                         ["00000005.jpg", "00000010.jpg", "00000105.jpg", "00000205.jpg"])
        self.assertEqual({c[2] for c in self.renders.calls}, {480})
        self.assertEqual(await thumbnails.prewarm("vid", [(0, 10), (10, 20), (20, 30)], 30), 0)
        self.assertEqual(len(self.renders.calls), 4)

    async def test_a_stored_thumbnail_is_served_without_rendering(self):
        await thumbnails.prewarm("vid", [(0, 10)], 30)
        n = len(self.renders.calls)
        got = await thumbnails.get("vid", 0.5, 30)
        with open(got["path"], "rb") as f:
            self.assertEqual(f.read(), JPEG)
        self.assertEqual(len(self.renders.calls), n)

    async def test_a_failed_render_does_not_fail_indexing_and_the_cap_holds(self):
        self.renders.fail = True
        self.assertEqual(await thumbnails.prewarm("vid", [(0, 10)], 30), 0)
        self.renders.fail = False
        with mock.patch.object(settings, "thumbnail_max_per_video", 3):
            self.assertEqual(await thumbnails.prewarm("v2", [(i * 10, i * 10 + 10) for i in range(50)], 500), 3)

    async def test_deleting_a_video_removes_its_thumbnails_only(self):
        await thumbnails.prewarm("vid", [(0, 10)], 30)
        await thumbnails.prewarm("other", [(0, 10)], 30)
        self.assertTrue(await thumbnails.remove_all("vid"))
        self.assertEqual(os.listdir(os.path.join(self.tmp.name, ".thumbs")), ["other"])
        self.assertFalse(await thumbnails.remove_all("vid"))


class BucketTests(Base):
    bucket = "bkt"

    async def test_thumbnails_go_to_the_bucket_and_existence_is_remembered(self):
        await thumbnails.prewarm("vid", [(0, 10)], 30)
        self.assertEqual(sorted(self.s3.objects), ["thumbs/vid/00000005.jpg", "thumbs/vid/00000010.jpg"])
        heads = self.s3.heads
        self.assertEqual(await thumbnails.get("vid", 0.5), {"key": "thumbs/vid/00000005.jpg"})
        self.assertEqual(self.s3.heads, heads)              # no HEAD for one we wrote
        thumbnails._known.clear()                           # another worker: one HEAD, then remembered
        await thumbnails.get("vid", 0.5)
        await thumbnails.get("vid", 0.5)
        self.assertEqual(self.s3.heads, heads + 1)
        self.assertEqual(len(self.renders.calls), 2)

    async def test_remove_all_clears_the_prefix(self):
        await thumbnails.prewarm("vid", [(0, 10)], 30)
        await thumbnails.prewarm("vid2", [(0, 10)], 30)
        self.assertTrue(await thumbnails.remove_all("vid"))
        self.assertTrue(all(k.startswith("thumbs/vid2/") for k in self.s3.objects))


class Files:
    def __init__(self, recs):
        self.recs = {r["video_id"]: r for r in recs}

    async def get_file(self, vid):
        return self.recs.get(vid)


class Index:
    def __init__(self, cols, segs):
        self.cols, self.segs = cols, segs

    async def get_collection(self, cid):
        return self.cols.get(cid)

    async def list_collections(self):
        return list(self.cols.values())

    async def list_segments(self, video_id, level=None, start=None, end=None):
        return [SimpleNamespace(start=a, end=b) for a, b in self.segs.get(video_id, [])]


class RouteBase(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.multiple(settings, api_key="full-key", api_key_read="read-key",
                                media_public_base="https://cdn.example")
        p.start()
        self.addCleanup(p.stop)
        index_routes._frames_cache.clear()
        app = FastAPI()
        app.include_router(index_routes.router)
        app.state.store = Files([{"video_id": "pub", "collection_id": "col_pub", "duration": 30},
                                 {"video_id": "priv", "collection_id": "col_priv", "duration": 30}])
        app.state.index = Index({"col_pub": {"id": "col_pub", "visibility": "public"},
                                 "col_priv": {"id": "col_priv", "visibility": "private"}},
                                {"pub": [(0, 10), (10, 20)]})
        self.c = TestClient(app, follow_redirects=False)
        self.full, self.read = {"x-api-key": "full-key"}, {"x-api-key": "read-key"}


class LocalRouteTests(RouteBase):
    def test_poster_and_segment_thumbnails_are_images_made_once(self):
        r = self.c.get("/v1/files/pub/thumbnail", headers=self.read)
        self.assertEqual((r.status_code, r.headers["content-type"], r.content), (200, "image/jpeg", JPEG))
        self.assertIn("max-age", r.headers["cache-control"])
        self.assertEqual(self.c.get("/v1/files/pub/thumbnail?t=10.5", headers=self.read).status_code, 200)
        n = len(self.renders.calls)
        self.c.get("/v1/files/pub/thumbnail", headers=self.read)
        self.c.get("/v1/files/pub/thumbnail?t=10.5", headers=self.read)
        self.assertEqual(len(self.renders.calls), n)

    def test_the_public_scope_gets_only_poster_and_segment_times(self):
        self.assertEqual(self.c.get("/v1/files/pub/thumbnail?t=3.3", headers=self.read).status_code, 404)
        self.assertEqual(self.renders.calls, [])
        self.assertEqual(self.c.get("/v1/files/pub/thumbnail?t=3.3", headers=self.full).status_code, 200)
        # once it exists, anyone who may see the video may fetch it
        self.assertEqual(self.c.get("/v1/files/pub/thumbnail?t=3.3", headers=self.read).status_code, 200)
        self.assertEqual(self.c.get("/v1/files/priv/thumbnail", headers=self.read).status_code, 404)

    def test_no_source_is_a_404(self):
        self.renders.fail = True
        self.assertEqual(self.c.get("/v1/files/pub/thumbnail", headers=self.full).status_code, 404)
        self.assertEqual(self.c.get("/v1/files/none/thumbnail", headers=self.full).status_code, 404)

    def test_moment_frames_are_rendered_once_and_cacheable(self):
        a = self.c.get("/v1/moments/frames?id=pub@0.0-10.0&n=4", headers=self.full)
        b = self.c.get("/v1/moments/frames?id=pub@0.0-10.0&n=4", headers=self.full)
        self.assertEqual(a.json(), b.json())
        self.assertEqual(len(a.json()["frames"]), 1)
        self.assertEqual(len(self.renders.calls), 1)
        self.assertEqual(a.headers["cache-control"], "private, max-age=3600")


class BucketRouteTests(RouteBase):
    bucket = "bkt"

    def test_redirects_to_the_public_base_or_a_signed_url(self):
        r = self.c.get("/v1/files/pub/thumbnail", headers=self.full)
        self.assertEqual((r.status_code, r.headers["location"]),
                         (302, "https://cdn.example/thumbs/pub/00000010.jpg"))
        r = self.c.get("/v1/files/priv/thumbnail", headers=self.full)
        self.assertEqual(r.status_code, 302)
        self.assertIn("sig=1", r.headers["location"])


class SearchResultTests(unittest.TestCase):
    def test_a_moment_says_where_its_thumbnail_is(self):
        from ambient.index.types import Moment
        d = index_routes._moment_out(Moment(moment_id="v@10.0-20.0", video_id="v", start=10.0, end=20.0, score=1.0))
        self.assertEqual(d["thumbnail_url"], "/v1/files/v/thumbnail?t=10.5")


if __name__ == "__main__":
    unittest.main()
