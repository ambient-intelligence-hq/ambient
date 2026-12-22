"""Annotations on videos: validation, storage, search and the REST routes.
No network: SQLite, the hash embedder, no media."""
import os
import shutil
import tempfile
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ambient.config import settings
from ambient.index.search import SearchService
from ambient.index.store.base import annotation_view, clean_annotations
from ambient.index.store.sqlite import SqliteSegmentIndex
from ambient.index.types import SearchQuery, Segment
from ambient.server.routes import index as index_routes

HASH = {"embedding_provider": "hash", "embedding_model": "hash", "embedding_dimensions": 64}
PUBLIC = {"x-ambient-scope": "public"}


class TestClean(unittest.TestCase):
    def test_kinds(self):
        rows = clean_annotations([{"text": " whole "}, {"start": 3, "text": "at"},
                                  {"start": 2, "end": 5, "data": {"ok": True}}])
        views = [annotation_view({"id": i, "video_id": "v", "layer": "l", **r}) for i, r in enumerate(rows)]
        self.assertEqual([v["kind"] for v in views], ["video", "point", "span"])
        self.assertEqual(views[0]["text"], "whole")
        self.assertIsNone(views[1]["end"])
        self.assertEqual(views[2]["end"], 5.0)

    def test_bad_rows_are_refused(self):
        for bad in ("x", [1], [{}], [{"end": 2, "text": "t"}], [{"start": 5, "end": 2, "text": "t"}],
                    [{"start": -1, "text": "t"}], [{"start": "soon", "text": "t"}], [{"text": 3}],
                    [{"text": "t", "data": [1]}], [{"text": "x" * 5000}], [{"data": {"k": "x" * 5000}}]):
            with self.assertRaises(ValueError, msg=repr(bad)[:60]):
                clean_annotations(bad)


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.index = SqliteSegmentIndex(os.path.join(self.tmp, "idx.sqlite"))
        await self.index.connect()
        await self.index.put_collection({"id": "col_t", "name": "t", "index": {}})
        for vid in ("vid_a", "vid_b"):
            segs = [Segment(i * 10.0, i * 10.0 + 10, caption="a person stands in a kitchen") for i in range(3)]
            await self.index.replace_segments(vid, "col_t", segs, {"dataset": "demo"})

    async def asyncTearDown(self):
        await self.index.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    async def put(self, vid, layer, rows, source=None):
        return await self.index.replace_annotations(vid, "col_t", layer, clean_annotations(rows), source)


class TestStore(Base):
    async def test_replace_is_per_layer_and_survives_a_reindex(self):
        await self.put("vid_a", "narration", [{"start": 12, "text": "cuts the onion"}], {"origin": "dataset"})
        await self.put("vid_a", "review", [{"start": 0, "end": 10, "data": {"ok": False}}])
        await self.put("vid_a", "narration", [{"start": 14, "text": "peels the garlic"}])
        rows = await self.index.list_annotations("vid_a")
        self.assertEqual(sorted((r["layer"], r["text"]) for r in rows),
                         [("narration", "peels the garlic"), ("review", "")])
        await self.index.replace_segments("vid_a", "col_t", [Segment(0, 30, caption="x")], {})
        self.assertEqual(len(await self.index.list_annotations("vid_a")), 2)
        self.assertEqual(await self.index.annotation_layers(collection_id="col_t"),
                         [{"layer": "narration", "annotations": 1, "videos": 1, "stale_videos": 0},
                          {"layer": "review", "annotations": 1, "videos": 1, "stale_videos": 0}])
        self.assertEqual(await self.index.delete_annotations("vid_a", "review"), 1)
        self.assertEqual(await self.index.delete_annotations("vid_a"), 1)
        self.assertEqual(await self.index.list_annotations("vid_a"), [])

    async def test_stale_rows_are_marked_until_the_next_replace(self):
        await self.put("vid_a", "labels", [{"start": 1, "text": "v6 row"}], {"origin": "job", "version": 6})
        await self.put("vid_b", "labels", [{"start": 1, "text": "b row"}], {"origin": "job", "version": 6})
        note = {"run_id": "run_x", "version": 7, "error_kinds": ["key_rejected"]}
        self.assertEqual(await self.index.mark_stale("vid_a", "labels", note), 1)
        row = (await self.index.list_annotations("vid_a", layer="labels"))[0]
        self.assertEqual(row["source"], {"origin": "job", "version": 6, "stale": note})
        layers = await self.index.annotation_layers(collection_id="col_t")
        self.assertEqual(layers[0]["stale_videos"], 1)
        # A later run that does replace the rows clears it.
        await self.put("vid_a", "labels", [{"start": 1, "text": "v7 row"}], {"origin": "job", "version": 7})
        self.assertEqual((await self.index.annotation_layers(collection_id="col_t"))[0]["stale_videos"], 0)
        # Nothing published on a video: nothing to mark.
        self.assertEqual(await self.index.mark_stale("vid_c", "labels", note), 0)

    async def test_window_picks_spans_points_and_whole_video_rows(self):
        await self.put("vid_a", "l", [{"text": "whole"}, {"start": 5, "text": "p5"}, {"start": 10, "text": "p10"},
                                      {"start": 8, "end": 12, "text": "span"}, {"start": 25, "text": "p25"}])
        got = [r["text"] for r in await self.index.list_annotations("vid_a", start=10, end=20)]
        self.assertEqual(got, ["whole", "span", "p10"])

    async def test_a_deleted_collection_keeps_annotations_with_moved_videos(self):
        await self.index.put_collection({"id": "col_d", "name": "d", "index": {}})
        await self.put("vid_a", "l", [{"text": "kept"}])
        await self.index.delete_collection("col_t", move_segments_to="col_d")
        self.assertEqual((await self.index.annotation_layers(collection_id="col_d"))[0]["annotations"], 1)


class TestSearch(Base):
    async def search(self, **kw):
        with mock.patch("ambient.index.search.collection_index", lambda c: HASH):
            return await SearchService(self.index).search(SearchQuery(collection_id="col_t", k=5, **kw))

    async def test_annotation_text_finds_the_moment_and_comes_back_on_it(self):
        await self.put("vid_b", "narration", [{"start": 14, "text": "C whisks the eggs"},
                                              {"start": 27, "text": "C wipes the counter"}])
        ms = await self.search(text="whisks eggs")
        self.assertEqual(ms[0].moment_id, "vid_b@10.0-20.0")
        self.assertEqual(ms[0].why.get("annotations_rank"), 1)
        self.assertEqual([a["text"] for a in ms[0].annotations], ["C whisks the eggs"])
        self.assertEqual(ms[0].to_dict()["annotations"][0]["kind"], "point")

    async def test_layers_can_be_limited(self):
        await self.put("vid_a", "draft", [{"start": 3, "text": "whisks the eggs"}])
        await self.put("vid_b", "narration", [{"start": 14, "text": "whisks the eggs"}])
        ms = await self.search(text="whisks eggs", annotation_layers=("narration",))
        self.assertEqual(ms[0].video_id, "vid_b")
        self.assertTrue(all(a["layer"] == "narration" for m in ms for a in m.annotations))
        self.assertTrue(all("annotations_rank" not in m.why for m in ms if m.video_id == "vid_a"))

    async def test_a_whole_video_annotation_lifts_that_video(self):
        await self.put("vid_b", "dataset", [{"text": "stack the red cube"}])
        ms = await self.search(text="red cube")
        self.assertEqual({m.video_id for m in ms[:3]}, {"vid_b"})

    async def test_search_without_annotations_is_unchanged(self):
        ms = await self.search(text="kitchen")
        self.assertTrue(ms and all(m.annotations == [] and "annotations_rank" not in m.why for m in ms))


class MemStore:
    def __init__(self, rows):
        self.rows = rows

    async def get_file(self, file_id):
        return self.rows.get(file_id)

    async def count_files_by_status(self, key, value):
        return {}


class TestRoutes(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.index.put_collection({"id": "col_open", "name": "open", "index": {}, "visibility": "public"})
        app = FastAPI()
        app.include_router(index_routes.router)
        app.state.index, app.state.search = self.index, None
        app.state.store = MemStore({"vid_a": {"video_id": "vid_a", "collection_id": "col_t"},
                                    "vid_o": {"video_id": "vid_o", "collection_id": "col_open"}})
        self.client = TestClient(app, headers={"x-api-key": settings.api_key})

    def test_write_read_delete(self):
        c = self.client
        body = {"annotations": [{"start": 4, "text": "opens the drawer"}, {"text": "kitchen", "data": {"room": 1}}],
                "source": {"model": "m"}}
        self.assertEqual(c.put("/v1/files/vid_a/annotations/notes", json=body).json()["annotations"], 2)
        got = c.get("/v1/files/vid_a/annotations?start=0&end=10").json()
        self.assertEqual([a["kind"] for a in got["data"]], ["video", "point"])
        self.assertEqual(got["data"][1]["source"], {"model": "m"})
        self.assertEqual(got["layers"], [{"layer": "notes", "annotations": 2, "videos": 1, "stale_videos": 0}])
        self.assertEqual(c.get("/v1/collections/col_t/annotation_layers").json()["data"][0]["layer"], "notes")
        self.assertEqual(c.delete("/v1/files/vid_a/annotations/notes").json()["annotations"], 2)
        self.assertEqual(c.get("/v1/files/vid_a/annotations").json()["data"], [])

    def test_details_say_what_each_layer_holds(self):
        c = self.client
        store = c.app.state.store

        async def find_files(collection_id=None, limit=100):
            return [r for r in store.rows.values() if r.get("collection_id") == collection_id]
        store.find_files = find_files
        store.rows["vid_o"].update(duration=40.0, filename="o.mp4", metadata={"camera": "top"})
        c.put("/v1/files/vid_o/annotations/steps", json={"source": {"origin": "dataset"}, "annotations": [
            {"start": 2, "end": 9, "text": "opens the drawer", "data": {"tool": "hand", "score": 0.9}},
            {"start": 12, "end": 20, "text": "x" * 500, "data": {"tool": None}}]})
        c.put("/v1/files/vid_o/annotations/tags", json={"annotations": [{"data": {"room": "kitchen"}}]})

        got = c.get("/v1/collections/col_open/details", headers=PUBLIC).json()
        self.assertEqual((got["type"], got["collection"]["name"]), ("dataset_details", "open"))
        self.assertEqual(got["video_lengths_s"], {"known": 1, "shortest": 40.0, "median": 40.0, "longest": 40.0})
        self.assertEqual(got["metadata"]["camera"]["values"], [{"value": "top", "count": 1}])
        steps, tags = got["layers"]
        self.assertEqual((steps["layer"], steps["annotations"], steps["videos"], steps["kinds"], steps["with_text"]),
                         ("steps", 2, 1, {"span": 2}, 2))
        self.assertEqual(steps["fields"], [
            {"name": "score", "types": ["number"], "rows": 1, "example": 0.9},
            {"name": "tool", "types": ["string", "null"], "rows": 2, "example": "hand"}])
        self.assertEqual(steps["written_by"], {"origin": "dataset"})
        self.assertEqual((steps["sample"]["start"], steps["sample"]["end"], steps["sample"]["text"]),
                         (2.0, 9.0, "opens the drawer"))
        self.assertEqual((tags["kinds"], tags["with_text"], tags["sample"]["data"]),
                         ({"video": 1}, 0, {"room": "kitchen"}))

        one = c.get("/v1/files/vid_o/details", headers=PUBLIC).json()
        self.assertEqual((one["video"]["filename"], one["video"]["duration_s"]), ("o.mp4", 40.0))
        self.assertEqual([la["layer"] for la in one["layers"]], ["steps", "tags"])
        # A private collection and its videos are not there for the public scope.
        self.assertEqual(c.get("/v1/collections/col_t/details", headers=PUBLIC).status_code, 404)
        self.assertEqual(c.get("/v1/files/vid_a/details", headers=PUBLIC).status_code, 404)
        # vid_a has no annotation layers, but the index's own segments read as one.
        index_layer, = c.get("/v1/files/vid_a/details").json()["layers"]
        self.assertEqual((index_layer["layer"], index_layer["read_only"], index_layer["annotations"],
                          index_layer["sample"]["text"]), ("index/segments", True, 3, "a person stands in a kitchen"))

    def test_bad_requests(self):
        c = self.client
        self.assertEqual(c.put("/v1/files/vid_missing/annotations/l", json={"annotations": []}).status_code, 404)
        self.assertEqual(c.put("/v1/files/vid_a/annotations/bad name", json={"annotations": []}).status_code, 400)
        self.assertEqual(c.put("/v1/files/vid_a/annotations/l", json={"annotations": [{}]}).status_code, 400)
        self.assertEqual(c.put("/v1/files/vid_a/annotations/l", json={"annotations": [{"text": "t"}],
                                                                      "source": "me"}).status_code, 400)

    def test_public_scope_reads_public_videos_only_and_never_writes(self):
        c = self.client
        c.put("/v1/files/vid_o/annotations/l", json={"annotations": [{"text": "t"}]})
        self.assertEqual(len(c.get("/v1/files/vid_o/annotations", headers=PUBLIC).json()["data"]), 1)
        self.assertEqual(c.get("/v1/collections/col_open/annotation_layers", headers=PUBLIC).status_code, 200)
        self.assertEqual(c.get("/v1/files/vid_a/annotations", headers=PUBLIC).status_code, 404)
        self.assertEqual(c.get("/v1/collections/col_t/annotation_layers", headers=PUBLIC).status_code, 404)
        for call in (lambda: c.put("/v1/files/vid_o/annotations/l", json={"annotations": []}, headers=PUBLIC),
                     lambda: c.delete("/v1/files/vid_o/annotations/l", headers=PUBLIC)):
            self.assertIn(call().status_code, (403, 404))
        self.assertEqual(len(c.get("/v1/files/vid_o/annotations").json()["data"]), 1)


if __name__ == "__main__":
    unittest.main()
