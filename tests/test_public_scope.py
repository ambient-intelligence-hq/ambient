"""Collection visibility and details, and the public scope (X-Ambient-Scope)."""
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ambient.config import settings
from ambient.index.store.sqlite import SqliteSegmentIndex
from ambient.server.errors import APIError
from ambient.server.routes import index as index_routes
from ambient.server.routes import managed_agents

PUBLIC = {"x-ambient-scope": "public"}


class MemStore:
    """The file-table calls the routes under test make."""

    def __init__(self, rows):
        self.rows = {r["video_id"]: r for r in rows}
        self.sessions = {"ses_open": {"session_id": "ses_open", "video_id": "vid_open"},
                         "ses_shut": {"session_id": "ses_shut", "collection_id": "col_shut"}}

    async def get_session(self, session_id):
        return self.sessions.get(session_id)

    async def get_file(self, file_id):
        return self.rows.get(file_id)

    async def list_files(self, limit=1000):
        return list(self.rows.values())[:limit]

    async def find_files(self, collection_id=None, index_status=None, limit=100):
        return [r for r in self.rows.values()
                if (collection_id is None or r.get("collection_id") == collection_id)
                and (index_status is None or r.get("index_status") == index_status)][:limit]

    async def count_files_by_status(self, key, value):
        out = {}
        for r in self.rows.values():
            if r.get(key) == value:
                out[r.get("index_status") or "none"] = out.get(r.get("index_status") or "none", 0) + 1
        return out


def _file(video_id, collection_id):
    return {"video_id": video_id, "filename": f"{video_id}.mp4", "mime_type": "video/mp4", "size_bytes": 1,
            "created_at": "2026-01-01T00:00:00Z", "collection_id": collection_id, "index_status": "ready"}


class TestPublicScope(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.index = SqliteSegmentIndex(os.path.join(self.tmp, "idx.sqlite"))
        await self.index.connect()
        await self.index.put_collection({"id": "col_open", "name": "open", "index": {}, "visibility": "public"})
        await self.index.put_collection({"id": "col_shut", "name": "shut", "index": {}})
        self.store = MemStore([_file("vid_open", "col_open"), _file("vid_shut", "col_shut"),
                               _file("vid_loose", None)])
        app = FastAPI()
        app.include_router(index_routes.router)
        app.include_router(managed_agents.router)
        app.state.index, app.state.store, app.state.search = self.index, self.store, None
        self.app = app
        self.client = TestClient(app, headers={"x-api-key": settings.api_key})

    async def asyncTearDown(self):
        await self.index.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _names(self, res):
        return sorted(c["name"] for c in res.json()["data"])

    # ------------------------------------------------------------ details
    def test_a_new_collection_is_private_with_empty_details(self):
        col = self.client.post("/v1/collections", json={"name": "fresh"}).json()
        self.assertEqual(col["visibility"], "private")
        self.assertEqual(col["description"], "")
        self.assertEqual(col["sample_questions"], [])

    def test_details_are_saved_on_create_and_patch(self):
        col = self.client.post("/v1/collections", json={
            "name": "kitchen", "visibility": "public", "description": " Cooking videos ",
            "licence": "CC BY 4.0", "sample_questions": ["Who chops onions?", "  "]}).json()
        self.assertEqual(col["visibility"], "public")
        self.assertEqual(col["description"], "Cooking videos")
        self.assertEqual(col["sample_questions"], ["Who chops onions?"])
        col = self.client.patch(f"/v1/collections/{col['id']}", json={
            "visibility": "private", "source_url": "https://example.org/data"}).json()
        self.assertEqual(col["visibility"], "private")
        self.assertEqual(col["source_url"], "https://example.org/data")
        self.assertEqual(col["licence"], "CC BY 4.0")  # untouched fields stay

    def test_bad_details_are_refused(self):
        for body in ({"visibility": "everyone"}, {"description": "x" * 2001}, {"source_url": "ftp://x"},
                     {"sample_questions": "one"}, {"sample_questions": ["q"] * 11}):
            res = self.client.patch("/v1/collections/col_shut", json=body)
            self.assertEqual(res.status_code, 400, body)

    def test_list_filters_by_visibility(self):
        self.assertEqual(self._names(self.client.get("/v1/collections")), ["open", "shut"])
        self.assertEqual(self._names(self.client.get("/v1/collections?visibility=public")), ["open"])
        self.assertEqual(self._names(self.client.get("/v1/collections?visibility=private")), ["shut"])

    # -------------------------------------------------------------- scope
    def test_public_scope_lists_only_public_collections(self):
        self.assertEqual(self._names(self.client.get("/v1/collections", headers=PUBLIC)), ["open"])
        # The filter can't widen the scope.
        res = self.client.get("/v1/collections?visibility=private", headers=PUBLIC)
        self.assertEqual(self._names(res), ["open"])

    def test_public_scope_hides_private_collections(self):
        self.assertEqual(self.client.get("/v1/collections/col_open", headers=PUBLIC).status_code, 200)
        for path in ("/v1/collections/col_shut", "/v1/collections/shut", "/v1/collections/col_shut/videos"):
            self.assertEqual(self.client.get(path, headers=PUBLIC).status_code, 404, path)

    def test_public_scope_hides_videos_outside_public_collections(self):
        self.assertEqual(self.client.get("/v1/files/vid_open", headers=PUBLIC).status_code, 200)
        for vid in ("vid_shut", "vid_loose", "vid_missing"):
            for path in (f"/v1/files/{vid}", f"/v1/files/{vid}/content", f"/v1/files/{vid}/segments",
                         f"/v1/files/{vid}/transcript", f"/v1/moments?id={vid}@0.0-5.0",
                         f"/v1/moments/frames?id={vid}@0.0-5.0"):
                self.assertEqual(self.client.get(path, headers=PUBLIC).status_code, 404, path)
        listed = self.client.get("/v1/files", headers=PUBLIC).json()["data"]
        self.assertEqual([f["id"] for f in listed], ["vid_open"])
        self.assertEqual(len(self.client.get("/v1/files").json()["data"]), 3)

    def test_public_scope_cannot_search_private_videos(self):
        self.app.state.search = SimpleNamespace()  # reached only if a check lets the request through
        for body in ({"query": "q", "collection_id": "col_shut"}, {"query": "q", "video_ids": ["vid_shut"]},
                     {"query": "q", "video_ids": ["vid_open", "vid_loose"]}):
            res = self.client.post("/v1/search", json=body, headers=PUBLIC)
            self.assertEqual(res.status_code, 404, body)

    def test_public_scope_cannot_change_anything(self):
        calls = [("post", "/v1/collections", {"name": "x"}), ("patch", "/v1/collections/col_open", {"name": "x"}),
                 ("delete", "/v1/collections/col_open", None), ("post", "/v1/collections/col_open/reindex", {}),
                 ("post", "/v1/imports", {}), ("post", "/v1/imports/estimate", {}), ("get", "/v1/imports", None),
                 ("delete", "/v1/files/vid_open", None), ("post", "/v1/files/import", {}),
                 ("post", "/v1/agents", {}), ("get", "/v1/agents", None), ("get", "/v1/sessions", None)]
        for method, path, body in calls:
            kwargs = {"json": body} if body is not None else {}
            res = getattr(self.client, method)(path, headers=PUBLIC, **kwargs)
            self.assertEqual(res.status_code, 403, f"{method} {path}")
        self.assertIsNotNone(self.store.rows.get("vid_open"))

    def test_an_unknown_scope_is_refused_not_ignored(self):
        res = self.client.get("/v1/collections", headers={"x-ambient-scope": "pubic"})
        self.assertEqual(res.status_code, 400)

    async def test_public_scope_sessions_need_public_videos(self):
        from ambient.server.scope import check_session as check
        req = SimpleNamespace(headers=PUBLIC, app=self.app)
        await check(req, {"collection_id": "col_open"})
        await check(req, {"video_id": "vid_open"})
        await check(req, {"video_ids": ["vid_open"]})
        for record in ({"collection_id": "col_shut"}, {"video_id": "vid_shut"}, {"video_id": "vid_loose"},
                       {"video_ids": ["vid_open", "vid_shut"]}):
            with self.assertRaises(APIError) as ctx:
                await check(req, record)
            self.assertEqual(ctx.exception.status_code, 404, record)
        # Without the scope header nothing is checked.
        await check(SimpleNamespace(headers={}, app=self.app), {"video_id": "vid_shut"})


class TestReadKey(TestPublicScope):
    """The read key is the public scope as a credential: no header needed."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self._patch = mock.patch.object(settings, "api_key_read", "read-key-for-tests")
        self._patch.start()
        self.read = TestClient(self.app, headers={"x-api-key": "read-key-for-tests"})

    async def asyncTearDown(self):
        self._patch.stop()
        await super().asyncTearDown()

    def test_read_key_sees_only_public_collections(self):
        self.assertEqual(self._names(self.read.get("/v1/collections")), ["open"])
        self.assertEqual(self.read.get("/v1/collections/col_shut").status_code, 404)
        self.assertEqual(self.read.get("/v1/files/vid_shut").status_code, 404)

    def test_read_key_cannot_write(self):
        self.assertEqual(self.read.patch("/v1/collections/col_open", json={"name": "x"}).status_code, 403)
        self.assertEqual(self.read.delete("/v1/files/vid_open").status_code, 403)
        self.assertEqual(self.read.post("/v1/agents", json={}).status_code, 403)

    def test_read_key_works_as_bearer_but_not_in_the_url(self):
        plain = TestClient(self.app)
        res = plain.get("/v1/collections", headers={"authorization": "Bearer read-key-for-tests"})
        self.assertEqual(self._names(res), ["open"])
        self.assertEqual(plain.get("/v1/collections?api_key=read-key-for-tests").status_code, 401)

    def test_read_key_reaches_only_sessions_over_public_videos(self):
        # 404 from the scope check, before the handler runs.
        self.assertEqual(self.read.get("/v1/sessions/ses_shut/events").status_code, 404)
        self.assertEqual(self.read.get("/v1/sessions/ses_missing/events").status_code, 404)
        self.assertEqual(self.client.get("/v1/sessions/ses_shut/events", headers=PUBLIC).status_code, 404)

    def test_a_wrong_key_is_refused(self):
        self.assertEqual(TestClient(self.app, headers={"x-api-key": "nope"}).get("/v1/collections").status_code, 401)
        with mock.patch.object(settings, "api_key_read", None):
            self.assertEqual(self.read.get("/v1/collections").status_code, 401)

    def test_read_key_equal_to_the_full_key_is_a_config_error(self):
        from ambient.server.auth import api_key_config_error
        with mock.patch.multiple(settings, api_key="same-long-key", api_key_read="same-long-key"):
            self.assertIn("API_KEY_READ", api_key_config_error())


if __name__ == "__main__":
    unittest.main()
