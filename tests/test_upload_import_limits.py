"""Upload size cap, streamed uploads, import source rules and CORS."""
from __future__ import annotations

import hashlib
import io
import os
import tempfile
import tracemalloc
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ambient.config import settings
from ambient.server import import_sources, video_store
from ambient.server.errors import APIError
from ambient.server.routes import index as index_routes
from ambient.server.routes import managed_agents


class _Store:
    def __init__(self):
        self.files = {}

    async def get_file(self, file_id):
        return self.files.get(file_id)

    async def put_file(self, rec):
        self.files[rec["video_id"]] = dict(rec)
        return rec


class _Ingest:
    def __init__(self):
        self.enqueued = []

    async def enqueue(self, video_id, job="describe"):
        self.enqueued.append(video_id)


class UploadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        app = FastAPI()
        app.include_router(managed_agents.router)
        app.state.store, app.state.ingest = _Store(), _Ingest()
        self.app = app
        self.client = TestClient(app)
        for p in (mock.patch.object(video_store, "VIDEO_FOLDER", self._tmp.name),
                  mock.patch.object(video_store, "_faststart_in_place", lambda _p: None),
                  mock.patch.object(video_store, "_probe_duration_local", lambda _p: 1.0),
                  mock.patch.object(video_store, "get_s3_client", lambda: mock.Mock(bucket=None)),
                  mock.patch.object(settings, "sandbox_backend", "inprocess")):
            p.start()
            self.addCleanup(p.stop)

    def _post(self, data: bytes, **kw):
        return self.client.post("/v1/files", headers={"x-api-key": settings.api_key},
                                files={"file": ("clip.mp4", data, "video/mp4")}, **kw)

    def test_an_upload_is_stored_under_its_content_id(self):
        data = os.urandom(300_000)
        resp = self._post(data)
        self.assertEqual(resp.status_code, 200, resp.text)
        video_id = "vid_" + hashlib.sha256(data).hexdigest()[:16]
        row = self.app.state.store.files[video_id]
        self.assertEqual(row["size_bytes"], len(data))
        with open(row["local_path"], "rb") as f:
            self.assertEqual(f.read(), data)

    def test_an_upload_over_the_cap_is_refused_and_not_stored(self):
        with mock.patch.object(settings, "max_upload_mb", 1):
            resp = self._post(os.urandom(2 * 1024 * 1024))
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(resp.json()["detail"]["error"]["code"], "upload_too_large")
        self.assertEqual(self.app.state.store.files, {})
        self.assertEqual(os.listdir(self._tmp.name), [])

    def test_the_cap_holds_when_no_length_is_declared(self):
        # A chunked body has no Content-Length: the bytes are counted as they arrive.
        boundary = "xyz"
        head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"c.mp4\"\r\n"
                "Content-Type: video/mp4\r\n\r\n").encode()

        def body():
            yield head
            for _ in range(32):
                yield b"\0" * 65536
            yield f"\r\n--{boundary}--\r\n".encode()

        with mock.patch.object(settings, "max_upload_mb", 1):
            resp = self.client.post("/v1/files", content=body(), headers={
                "x-api-key": settings.api_key, "content-type": f"multipart/form-data; boundary={boundary}"})
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(self.app.state.store.files, {})

    def test_an_upload_under_the_cap_passes_and_zero_means_no_cap(self):
        with mock.patch.object(settings, "max_upload_mb", 1):
            self.assertEqual(self._post(os.urandom(200_000)).status_code, 200)
        with mock.patch.object(settings, "max_upload_mb", 0):
            self.assertEqual(self._post(os.urandom(1_500_000)).status_code, 200)

    def test_an_empty_upload_is_refused(self):
        self.assertEqual(self._post(b"").status_code, 400)

    def test_hashing_and_storing_do_not_hold_the_file_in_memory(self):
        size = 48 * 1024 * 1024
        with tempfile.TemporaryFile() as f:
            f.truncate(size)
            tracemalloc.start()
            video_id, seen = video_store.content_video_id_of(f)
            meta = video_store.store_video_file(f, "big.mp4", "video/mp4", video_id=video_id)
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        self.assertEqual(seen, size)
        self.assertEqual(meta["size_bytes"], size)
        self.assertLess(peak, 8 * 1024 * 1024)       # a few 1 MB chunks, not 48 MB

    def test_file_and_bytes_give_the_same_id(self):
        data = os.urandom(70_000)
        self.assertEqual(video_store.content_video_id_of(io.BytesIO(data)),
                         (video_store.content_video_id(data), len(data)))


def _sources(schemes="file,s3,r2,gs,hf,lerobot", roots=None):
    return mock.patch.multiple(settings, import_allowed_schemes=schemes, import_local_roots=roots)


class ImportSourceTests(unittest.TestCase):
    def _refused(self, uri) -> APIError:
        with self.assertRaises(APIError) as ctx:
            import_sources.check_import_source(uri)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.detail["error"]["code"], "source_not_allowed")
        return ctx.exception

    def test_everything_is_allowed_as_shipped(self):
        with _sources():
            for uri in ("file:///data/v", "/data/v", "lerobot:///data/ds", "s3://b/p", "hf://datasets/o/n"):
                import_sources.check_import_source(uri)

    def test_local_sources_can_be_turned_off(self):
        with _sources("s3,r2,gs,hf"):
            for uri in ("file:///etc", "/etc/passwd", "~/videos", "lerobot:///data/ds"):
                self._refused(uri)
            import_sources.check_import_source("s3://bucket/prefix")
            import_sources.check_import_source("hf://datasets/org/name")

    def test_lerobot_is_local_so_it_needs_file_too(self):
        with _sources("lerobot,s3"):
            self._refused("lerobot:///data/ds")

    def test_an_unlisted_remote_scheme_is_refused(self):
        with _sources("file,hf"):
            self.assertIn("s3://", self._refused("s3://bucket/x").detail["error"]["message"])

    def test_local_roots_confine_local_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "datasets")
            os.makedirs(os.path.join(root, "a"))
            other = os.path.join(tmp, "private")
            os.makedirs(other)
            os.symlink(other, os.path.join(root, "escape"))
            with _sources(roots=root):
                import_sources.check_import_source(f"file://{root}/a")
                import_sources.check_import_source(root)
                import_sources.check_import_source(f"lerobot://{root}/a")
                self._refused(f"file://{other}")
                self._refused(f"file://{root}/../private")
                self._refused(f"file://{root}/escape")           # a link out of the root
                self._refused(f"{root}-other")                   # shares the prefix only
                import_sources.check_import_source("s3://bucket/x")   # roots are for local sources


class ImportRouteTests(unittest.TestCase):
    def setUp(self):
        started = self.started = []

        class Runner:
            async def start(self, body):
                started.append(body["uri"])
                return {"id": "imp_1"}

            async def view(self, rec):
                return rec

            async def preview(self, body):
                started.append(("preview", body["uri"]))
                return {"type": "import_preview"}

        app = FastAPI()
        app.include_router(managed_agents.router)
        app.include_router(index_routes.router)
        app.state.imports = Runner()
        app.state.index = object()
        self.client = TestClient(app)
        self.h = {"x-api-key": settings.api_key}

    def test_each_import_route_refuses_a_local_source_when_they_are_off(self):
        with _sources("s3,r2,gs,hf"):
            for path, body in (("/v1/imports", {"uri": "file:///etc"}),
                               ("/v1/imports", {"uri": "/etc", "dry_run": True}),
                               ("/v1/imports/estimate", {"uri": "file:///etc"}),
                               ("/v1/files/import", {"uri": "file:///etc"})):
                resp = self.client.post(path, json=body, headers=self.h)
                self.assertEqual(resp.status_code, 403, (path, resp.text))
        self.assertEqual(self.started, [])

    def test_an_allowed_source_reaches_the_importer(self):
        with _sources("s3,r2,gs,hf"):
            resp = self.client.post("/v1/imports", json={"uri": "s3://bucket/videos"}, headers=self.h)
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertEqual(self.started, ["s3://bucket/videos"])


class CorsTests(unittest.TestCase):
    def _app(self, origins):
        import importlib

        from ambient.server import app as app_module
        with mock.patch.object(settings, "cors_allowed_origins", origins):
            return importlib.reload(app_module).app

    def tearDown(self):
        import importlib

        from ambient.server import app as app_module
        importlib.reload(app_module)

    def _preflight(self, app, origin):
        return TestClient(app).options("/v1/healthz", headers={
            "origin": origin, "access-control-request-method": "GET",
            "access-control-request-headers": "x-api-key"})

    def test_no_cors_headers_unless_origins_are_listed(self):
        resp = TestClient(self._app(None)).get("/v1/healthz", headers={"origin": "https://app.example"})
        self.assertNotIn("access-control-allow-origin", resp.headers)

    def test_a_listed_origin_is_allowed_and_others_are_not(self):
        app = self._app("https://app.example, https://studio.example")
        ok = self._preflight(app, "https://app.example")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.headers["access-control-allow-origin"], "https://app.example")
        self.assertNotIn("access-control-allow-credentials", ok.headers)
        bad = self._preflight(app, "https://other.example")
        self.assertNotIn("access-control-allow-origin", bad.headers)


if __name__ == "__main__":
    unittest.main()
