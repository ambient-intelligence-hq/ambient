"""Media URLs: where a browser fetches a video's bytes, and what imports store."""
from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ambient.config import settings
from ambient.server import media_urls, video_store
from ambient.server.routes import managed_agents


class S3:
    bucket = "bkt"

    def __init__(self):
        self.uploads, self.signed = [], []

    def upload_file(self, local_path, key, extra_args=None):
        self.uploads.append((local_path, key, extra_args))

    def get_presigned_url(self, key, expires_in=300):
        self.signed.append((key, expires_in))
        return f"https://store.example/{key}?sig=1&ttl={expires_in}"


class UrlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.s3 = S3()
        p = mock.patch.object(media_urls, "_client", self.s3)
        p.start()
        self.addCleanup(p.stop)

    async def test_a_video_only_on_this_host_has_no_url(self):
        self.assertEqual(await media_urls.url_for({"r2_key": None}, collection_public=True),
                         {"url": None, "kind": "content", "expires_at": None})

    async def test_a_public_collections_video_uses_the_public_base(self):
        with mock.patch.object(settings, "media_public_base", "https://cdn.example/"):
            out = await media_urls.url_for({"r2_key": "videos/a b.mp4"}, collection_public=True)
        self.assertEqual(out, {"url": "https://cdn.example/videos/a%20b.mp4", "kind": "public", "expires_at": None})
        self.assertEqual(self.s3.signed, [])

    async def test_a_private_video_is_signed_even_with_a_public_base(self):
        with mock.patch.multiple(settings, media_public_base="https://cdn.example", media_url_ttl_seconds=900):
            out = await media_urls.url_for({"r2_key": "videos/v.mp4"}, collection_public=False)
        self.assertEqual(out["kind"], "signed")
        self.assertEqual(self.s3.signed, [("videos/v.mp4", 900)])
        self.assertRegex(out["expires_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    async def test_without_a_public_base_public_videos_are_signed_too(self):
        with mock.patch.object(settings, "media_public_base", None):
            out = await media_urls.url_for({"r2_key": "videos/v.mp4"}, collection_public=True)
        self.assertEqual(out["kind"], "signed")


class Files:
    def __init__(self, recs):
        self.recs = {r["video_id"]: r for r in recs}

    async def get_file(self, vid):
        return self.recs.get(vid)


class Index:
    def __init__(self, cols):
        self.cols = cols

    async def get_collection(self, cid):
        return self.cols.get(cid)

    async def list_collections(self):
        return list(self.cols.values())


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.s3 = S3()
        for p in (mock.patch.object(media_urls, "_client", self.s3),
                  mock.patch.multiple(settings, api_key="full-key", api_key_read="read-key",
                                      media_public_base="https://cdn.example")):
            p.start()
            self.addCleanup(p.stop)
        app = FastAPI()
        app.include_router(managed_agents.router)
        app.state.store = Files([
            {"video_id": "pub", "r2_key": "videos/pub.mp4", "collection_id": "col_pub", "mime_type": "video/mp4"},
            {"video_id": "priv", "r2_key": "videos/priv.mp4", "collection_id": "col_priv"},
            {"video_id": "local", "r2_key": None, "collection_id": "col_pub", "local_path": "/nope/local.mp4"},
            {"video_id": "remote", "r2_key": "videos/remote.mp4", "collection_id": "col_pub",
             "local_path": "/nope/remote.mp4"},
        ])
        app.state.index = Index({"col_pub": {"id": "col_pub", "visibility": "public"},
                                 "col_priv": {"id": "col_priv", "visibility": "private"}})
        self.c = TestClient(app)
        self.full, self.read = {"x-api-key": "full-key"}, {"x-api-key": "read-key"}

    def test_public_private_and_local_videos(self):
        r = self.c.get("/v1/files/pub/url", headers=self.full).json()
        self.assertEqual((r["url"], r["kind"]), ("https://cdn.example/videos/pub.mp4", "public"))
        r = self.c.get("/v1/files/priv/url", headers=self.full).json()
        self.assertEqual(r["kind"], "signed")
        self.assertIn("sig=1", r["url"])
        r = self.c.get("/v1/files/local/url", headers=self.full).json()
        self.assertEqual((r["url"], r["kind"]), (None, "content"))

    def test_the_public_scope_cannot_get_a_private_videos_url(self):
        self.assertEqual(self.c.get("/v1/files/priv/url", headers=self.read).status_code, 404)
        self.assertEqual(self.c.get("/v1/files/pub/url", headers=self.read).status_code, 200)
        self.assertEqual(self.c.get("/v1/files/none/url", headers=self.full).status_code, 404)

    def test_storage_trouble_falls_back_to_content(self):
        with mock.patch.object(self.s3, "get_presigned_url", side_effect=RuntimeError("no creds")):
            r = self.c.get("/v1/files/priv/url", headers=self.full)
        self.assertEqual((r.status_code, r.json()["url"]), (200, None))

    def test_the_key_is_not_accepted_in_the_url(self):
        self.assertEqual(self.c.get("/v1/files/pub/url?api_key=full-key").status_code, 401)
        self.assertEqual(self.c.get("/v1/files/pub/url", headers={"authorization": "Bearer full-key"}).status_code, 200)

    def test_content_points_at_the_url_route_when_the_bytes_are_elsewhere(self):
        with mock.patch.object(settings, "video_folder", "/nope"):
            r = self.c.get("/v1/files/remote/content", headers=self.full)
        self.assertEqual(r.status_code, 404)
        self.assertIn("/v1/files/remote/url", str(r.json()))


class UploadSourceTests(unittest.TestCase):
    def test_key_matches_what_the_media_tools_read_and_failures_are_soft(self):
        s3 = S3()
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.mp4")
            with open(path, "wb") as f:
                f.write(b"0")
            with mock.patch.object(video_store, "get_s3_client", lambda: s3), \
                    mock.patch.object(settings, "s3_video_base_key", "videos"):
                self.assertEqual(video_store.upload_source(path, "vid_1", "video/mp4"), "videos/vid_1.mp4")
            self.assertEqual(s3.uploads, [(path, "videos/vid_1.mp4", {"ContentType": "video/mp4"})])
            with mock.patch.object(video_store, "get_s3_client", lambda: SimpleNamespace(bucket=None)):
                self.assertIsNone(video_store.upload_source(path, "vid_1"))
            with mock.patch.object(s3, "upload_file", side_effect=RuntimeError("denied")), \
                    mock.patch.object(video_store, "get_s3_client", lambda: s3):
                self.assertIsNone(video_store.upload_source(path, "vid_1"))


if __name__ == "__main__":
    unittest.main()
