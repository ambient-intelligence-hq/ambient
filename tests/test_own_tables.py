"""Ambient's own output as files: segments.parquet, annotations.parquet and the
dataset card, and writing them again once a collection's data has been quiet.
No network: the bucket and Redis are replaced."""
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ambient.config import settings
from ambient.index import in_place, own_tables, tables
from ambient.index.store.base import clean_annotations
from ambient.index.store.sqlite import SqliteSegmentIndex
from ambient.index.types import Segment
from ambient.server import tables as server_tables
from ambient.server.routes import index as index_routes

REPO = "acme/robots"


class FakeRedis:
    def __init__(self):
        self.hashes, self.keys = {}, {}

    async def hset(self, name, key, value):
        self.hashes.setdefault(name, {})[key] = str(value)

    async def hget(self, name, key):
        return self.hashes.get(name, {}).get(key)

    async def hgetall(self, name):
        return dict(self.hashes.get(name, {}))

    async def hdel(self, name, key):
        self.hashes.get(name, {}).pop(key, None)

    async def hincrby(self, name, key, n):
        value = int(self.hashes.setdefault(name, {}).get(key, 0)) + n
        self.hashes[name][key] = str(value)
        return value

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        return True

    async def delete(self, key):
        self.keys.pop(key, None)


class Holder:
    def __init__(self, redis):
        self.redis = redis


class FakeBucket:
    bucket = "b"

    def upload_file(self, path, key, extra_args=None):
        return key

    def get_presigned_url(self, key, expires_in=300):
        return f"https://r2.example/{key}?sig=1"


class MemStore:
    def __init__(self, rows):
        self.rows = rows

    async def find_files(self, limit=1000, **equals):
        return [r for r in self.rows if all(r.get(k) == v for k, v in equals.items())][:limit]

    async def get_file(self, video_id):
        return next((r for r in self.rows if r["video_id"] == video_id), None)

    async def count_files_by_status(self, key, value):
        return {}


def _read(path):
    import pyarrow.parquet as pq
    return pq.read_table(path).to_pylist()


class TestFiles(unittest.TestCase):
    def test_rows_and_files(self):
        seg = Segment(start=1.0, end=4.5, label="Pick cup", caption="A hand picks a cup.", transcript=None,
                      extra={"on_screen_text": "MENU", "part": "1/2"})
        seg.video_id = "vid_1"
        row = own_tables.segment_row(seg, "index/segments")
        self.assertEqual(row, {"video_id": "vid_1", "layer": "index/segments", "start_s": 1.0, "end_s": 4.5,
                               "label": "Pick cup", "caption": "A hand picks a cup.", "transcript": None,
                               "on_screen_text": "MENU"})
        ann = own_tables.annotation_row({"video_id": "vid_1", "layer": "review", "start": None, "end": None, "text": "",
                                         "data": {"verdict": "keep", "n": 2}, "source": {"job": "r1"},
                                         "created_at": "2026-12-31T10:00:00Z"})
        self.assertEqual((ann["start_s"], ann["end_s"], ann["text"]), (None, None, None))     # about the whole video
        self.assertEqual(ann["data"], '{"n": 2, "verdict": "keep"}')
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(own_tables.write(tmp, "segments", []))                           # no empty file
            self.assertEqual(os.listdir(tmp), [])
            later = {**row, "start_s": 9.0, "end_s": 12.0, "label": "Place cup"}
            entry = own_tables.write(tmp, "segments", [later, row])
            self.assertEqual((entry["table"], entry["file"], entry["rows"]), ("segments", "segments.parquet", 2))
            self.assertEqual([c["name"] for c in entry["columns"]], [n for n, _ in own_tables.SEGMENT_COLUMNS])
            self.assertEqual([r["label"] for r in _read(os.path.join(tmp, "segments.parquet"))], ["Pick cup", "Place cup"])
            point = {**ann, "start_s": 3.0, "end_s": 3.0}
            own_tables.write(tmp, "annotations", [point, ann])
            got = _read(os.path.join(tmp, "annotations.parquet"))
            self.assertEqual([r["start_s"] for r in got], [None, 3.0])                         # whole-video rows first
            self.assertEqual(set(got[0]), {n for n, _ in own_tables.ANNOTATION_COLUMNS})

    def test_card(self):
        files = [{"table": "videos", "file": "videos.parquet", "rows": 2, "note": "One row per video.",
                  "columns": [{"name": "video_id", "type": "VARCHAR"}]},
                 {"table": "segments", "file": "segments.parquet", "rows": 7, "note": own_tables.NOTES["segments"],
                  "columns": [{"name": n, "type": t} for n, t in own_tables.SEGMENT_COLUMNS]},
                 {"table": "frames", "file": "frames.parquet", "rows": 99, "note": "the dataset's own", "columns": []}]
        guide = in_place.lerobot_guide(REPO, "c2", {"codebase_version": "v3.0"})
        col = {"name": "Robots", "description": "Arms\n# not a heading\nsorting cups.", "licence": "CC BY 4.0",
               "attribution": "Acme Lab"}
        text = own_tables.card(col, files, [guide], {"segmenter": "tempora_glm", "embedding_model": "emb-1",
                                                     "embedding_input": "frames"}, built_at="2026-12-31T10:00:00Z")
        self.assertTrue(text.startswith("---\nconfigs:\n- config_name: videos\n  data_files: videos.parquet\n"
                                        "- config_name: segments\n  data_files: segments.parquet\n---\n"))
        self.assertNotIn("frames.parquet", text)                       # a Hub dataset's own table is not ours to list
        self.assertIn("# Robots\n", text)
        self.assertIn("Arms # not a heading sorting cups.", text)      # the description stays one plain line
        self.assertIn(f"[`{REPO}`](https://huggingface.co/datasets/{REPO}) at commit `c2` (lerobot v3.0)", text)
        self.assertIn("- Licence: CC BY 4.0", text)
        self.assertIn("- Attribution: Acme Lab", text)
        self.assertIn("- Segmenter: `tempora_glm`", text)
        self.assertIn("- Captions: written by the segmenter", text)
        self.assertIn("### segments.parquet (7 rows)", text)
        self.assertIn("JOIN 'videos.parquet' v USING (episode_index)", text)      # the guide's example, on the local file
        plain = own_tables.card({"name": "Uploads"}, files[:1], [], {"segmenter": "fixed", "embedding_model": "e"},
                                built_at="t", caption_model="cap-1")
        self.assertIn("not from a Hugging Face dataset", plain)
        self.assertIn("- Captions: model `cap-1`", plain)


@unittest.skipUnless(tables.available(), "duckdb is not installed (the `index` extra)")
class TestBuild(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = settings.tables_folder
        settings.tables_folder = os.path.join(self.tmp, "tables")
        self.index = SqliteSegmentIndex(os.path.join(self.tmp, "idx.sqlite"))
        await self.index.connect()
        await self.index.put_collection({"id": "col_t", "name": "Robots", "index": {}, "visibility": "public",
                                         "licence": "CC BY 4.0"})
        self.store = MemStore([{"video_id": f"vid_{i}", "filename": f"e{i}.mp4", "duration": 30.0, "collection_id": "col_t",
                                "metadata": {"episode_index": i}} for i in range(2)])
        await self.index.replace_segments("vid_0", "col_t", [
            Segment(0, 10, label="Pick cup", caption="A hand picks a cup.", extra={"on_screen_text": "MENU"}),
            Segment(10, 30, label="Place cup", caption="It sets the cup down."),
            Segment(0, 30, level=2, label="Cups", caption="A cup is moved.")], {})
        await self.index.replace_annotations("vid_1", "col_t", "review", clean_annotations([
            {"start": 2, "end": 5, "text": "wrong label", "data": {"verdict": "fix"}}, {"text": "checked"}]), {"job": "r1"})
        self.redis = FakeRedis()
        self.holder = Holder(self.redis)
        app = FastAPI()
        app.include_router(index_routes.router)
        app.state.index, app.state.store, app.state.search, app.state.broker = self.index, self.store, None, self.holder
        self.client = TestClient(app, headers={"x-api-key": settings.api_key})
        self.patch = mock.patch.object(server_tables, "_bucket", lambda: FakeBucket())
        self.patch.start()

    async def asyncTearDown(self):
        self.patch.stop()
        await self.index.close()
        settings.tables_folder = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _dir(self, entry):
        return os.path.join(settings.tables_folder, "col_t", entry["build_id"])

    async def test_a_build_writes_our_own_output_and_a_card(self):
        entry = await server_tables.rebuild(self.index, self.store, "col_t")
        self.assertEqual(sorted(os.listdir(self._dir(entry))),
                         ["README.md", "annotations.parquet", "segments.parquet", "videos.parquet"])
        self.assertEqual([(f["table"], f["rows"], bool(f["key"])) for f in entry["files"]],
                         [("videos", 2, True), ("segments", 3, True), ("annotations", 2, True)])
        self.assertEqual(entry["tables"], ["videos"])          # the engine's own SQL sees no copy of a layer
        segs = _read(os.path.join(self._dir(entry), "segments.parquet"))
        self.assertEqual([(r["video_id"], r["layer"], r["start_s"], r["label"]) for r in segs],
                         [("vid_0", "index/segments", 0.0, "Pick cup"), ("vid_0", "index/segments", 10.0, "Place cup"),
                          ("vid_0", "index/summary", 0.0, "Cups")])
        self.assertEqual(segs[0]["on_screen_text"], "MENU")
        anns = _read(os.path.join(self._dir(entry), "annotations.parquet"))
        self.assertEqual([(r["video_id"], r["layer"], r["start_s"], r["text"]) for r in anns],
                         [("vid_1", "review", None, "checked"), ("vid_1", "review", 2.0, "wrong label")])
        self.assertEqual(anns[1]["data"], '{"verdict": "fix"}')
        self.assertIn('"job": "r1"', anns[1]["source"])
        card = open(os.path.join(self._dir(entry), "README.md")).read()
        self.assertIn("# Robots", card)
        self.assertIn("### annotations.parquet (2 rows)", card)
        self.assertIn("- Licence: CC BY 4.0", card)
        self.assertEqual(entry["card"], {"file": "README.md", "key": f"tables/col_t/{entry['build_id']}/README.md"})
        # The old build's keys, the card's included, are the ones to delete next time.
        self.assertIn(entry["card"]["key"], server_tables._keys(entry))
        # Studio's Tables tab can load the new files like any other.
        listed = self.client.get("/v1/collections/col_t/tables/files").json()["data"]
        self.assertEqual([f["table"] for f in listed], ["videos", "segments", "annotations"])
        self.assertEqual(self.client.get("/v1/collections/col_t/tables/files/segments.parquet").status_code, 200)

    async def test_details_link_our_tables_and_say_when_they_are_behind(self):
        await server_tables.rebuild(self.index, self.store, "col_t")
        got = self.client.get("/v1/collections/col_t/details").json()["tables"]
        self.assertEqual([(f["table"], "url" in f) for f in got["files"]],
                         [("videos", True), ("segments", True), ("annotations", True)])
        self.assertTrue(got["card"]["url"].endswith("/README.md?sig=1"))
        self.assertIsNone(got["newer_data_since"])
        # Writing a layer through the API marks the collection's files as behind.
        res = self.client.put("/v1/files/vid_0/annotations/notes", json={"annotations": [{"text": "hello"}]})
        self.assertEqual(res.status_code, 200)
        self.assertIn("col_t", self.redis.hashes[server_tables.CHANGED_KEY])
        got = self.client.get("/v1/collections/col_t/details").json()["tables"]
        self.assertRegex(got["newer_data_since"], r"^20\d\d-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(self.client.delete("/v1/files/vid_0/annotations/notes").status_code, 200)

    async def test_a_hub_collection_hands_out_our_tables_only(self):
        col = await self.index.get_collection("col_t")
        guide = in_place.lerobot_guide(REPO, "c2", {"codebase_version": "v3.0"})
        files = [{"table": t, "file": f"{t}.parquet", "key": f"k/{t}"} for t in ("videos", "episodes", "frames", "segments", "annotations")]
        await self.index.put_collection({**col, "tables": {"build_id": "b1", "built_at": "t", "sources": [guide], "files": files}})
        got = self.client.get("/v1/collections/col_t/details").json()["tables"]
        self.assertEqual([f["table"] for f in got["files"]], ["videos", "segments", "annotations"])

    async def test_files_are_written_again_once_the_data_is_quiet(self):
        first = await server_tables.rebuild(self.index, self.store, "col_t")
        await server_tables.mark_changed(self.holder, "col_t")
        await server_tables.mark_changed(self.holder, None)                         # nothing to mark
        self.assertAlmostEqual(await server_tables.changed_at(self.holder, "col_t"), time.time(), delta=5)
        # Still changing: not yet.
        self.assertEqual(await server_tables.rebuild_due(self.index, self.store, self.holder, quiet_s=60), [])
        self.assertEqual((await self.index.get_collection("col_t"))["tables"]["build_id"], first["build_id"])
        # Quiet for long enough: one rebuild, and the mark is cleared.
        await self.index.replace_annotations("vid_0", "col_t", "review", clean_annotations([{"text": "new"}]), {})
        self.redis.hashes[server_tables.CHANGED_KEY]["col_t"] = f"{time.time() - 600:.0f}"
        self.assertEqual(await server_tables.rebuild_due(self.index, self.store, self.holder, quiet_s=60), ["col_t"])
        second = (await self.index.get_collection("col_t"))["tables"]
        self.assertNotEqual(second["build_id"], first["build_id"])
        self.assertEqual(next(f["rows"] for f in second["files"] if f["table"] == "annotations"), 3)
        self.assertIsNone(await server_tables.changed_at(self.holder, "col_t"))
        self.assertEqual(self.redis.keys, {})                                       # the rebuild lock is released
        self.assertEqual(await server_tables.rebuild_due(self.index, self.store, self.holder, quiet_s=60), [])

    async def test_a_change_during_a_rebuild_keeps_the_mark(self):
        await server_tables.mark_changed(self.holder, "col_t")
        self.redis.hashes[server_tables.CHANGED_KEY]["col_t"] = "100"
        real = server_tables.rebuild

        async def slow(index, store, cid):
            out = await real(index, store, cid)
            await server_tables.mark_changed(self.holder, cid)                      # more data arrived meanwhile
            return out
        with mock.patch.object(server_tables, "rebuild", slow):
            self.assertEqual(await server_tables.rebuild_due(self.index, self.store, self.holder, quiet_s=60), ["col_t"])
        self.assertIsNotNone(await server_tables.changed_at(self.holder, "col_t"))  # so it is written again later

    async def test_a_rebuild_that_keeps_failing_is_given_up_until_the_data_changes(self):
        calls = []

        async def broken(index, store, cid):
            calls.append(cid)
            raise RuntimeError("the dataset is gone")
        marks = self.redis.hashes.setdefault(server_tables.CHANGED_KEY, {})
        marks["col_t"] = "100"
        with mock.patch.object(server_tables, "rebuild", broken), self.assertLogs(server_tables.log, "ERROR"):
            for _ in range(5):
                self.assertEqual(await server_tables.rebuild_due(self.index, self.store, self.holder, quiet_s=60), [])
        self.assertEqual(len(calls), server_tables.MAX_REBUILD_TRIES)          # then no more sweeps try it
        self.assertNotIn("col_t", marks)
        self.assertEqual(self.redis.hashes.get(server_tables.FAILED_KEY), {})
        self.assertEqual(self.redis.keys, {})
        # New data marks it again, with a fresh count; a rebuild that works clears both.
        marks["col_t"] = "100"
        with mock.patch.object(server_tables, "rebuild", broken), self.assertLogs(server_tables.log, "ERROR"):
            await server_tables.rebuild_due(self.index, self.store, self.holder, quiet_s=60)
        self.assertEqual(self.redis.hashes[server_tables.FAILED_KEY], {"col_t": "1"})
        await server_tables.mark_changed(self.holder, "col_t")
        self.assertEqual(self.redis.hashes[server_tables.FAILED_KEY], {})
        marks["col_t"] = "100"
        self.assertEqual(await server_tables.rebuild_due(self.index, self.store, self.holder, quiet_s=60), ["col_t"])
        self.assertNotIn("col_t", marks)

    async def test_a_datasets_table_with_one_of_our_names_keeps_its_own_file(self):
        csv = os.path.join(self.tmp, "annotations.csv")
        with open(csv, "w") as fh:
            fh.write("clip,grade\na.mp4,good\nb.mp4,bad\n")
        db = os.path.join(self.tmp, "one.duckdb")
        names = tables.build(db, [{"video_id": "vid_0", "filename": "a.mp4"}], [], [
            tables.MappedTable(name="annotations", reader=f"read_csv('{csv}')", source="annotations.csv"),
            tables.MappedTable(name="grades", reader=f"read_csv('{csv}')", source="annotations.csv")])
        self.assertEqual(names, ["videos", "dataset_annotations", "grades"])
        out = os.path.join(self.tmp, "out")
        files = tables.export_parquet(db, out)
        ours = own_tables.write(out, "annotations", [own_tables.annotation_row(
            {"video_id": "vid_0", "layer": "review", "text": "ok"})])
        self.assertEqual(sorted(f["table"] for f in [*files, ours]), ["annotations", "dataset_annotations", "grades", "videos"])
        self.assertEqual([r["grade"] for r in _read(os.path.join(out, "dataset_annotations.parquet"))], ["good", "bad"])
        self.assertEqual([r["layer"] for r in _read(os.path.join(out, "annotations.parquet"))], ["review"])

    async def test_another_worker_rebuilding_is_left_alone_and_no_redis_is_no_op(self):
        self.redis.hashes[server_tables.CHANGED_KEY] = {"col_t": "100", "col_gone": "100"}
        self.redis.keys[server_tables._REBUILD_LOCK.format("col_t")] = "1"
        self.assertEqual(await server_tables.rebuild_due(self.index, self.store, self.holder, quiet_s=60), [])
        self.assertNotIn("col_gone", self.redis.hashes[server_tables.CHANGED_KEY])  # a deleted collection's mark goes
        nothing = Holder(None)
        await server_tables.mark_changed(nothing, "col_t")
        self.assertIsNone(await server_tables.changed_at(nothing, "col_t"))
        self.assertEqual(await server_tables.rebuild_due(self.index, self.store, nothing), [])


class TestMarks(unittest.IsolatedAsyncioTestCase):
    async def test_a_published_layer_marks_its_collection(self):
        from ambient.jobs.manifest_services import build_services
        redis = FakeRedis()
        index = mock.Mock()
        index.replace_annotations = mock.AsyncMock(return_value=1)
        store = MemStore([{"video_id": "vid_0", "collection_id": "col_t"}])
        services = build_services(store, index, Holder(redis), rows=None)
        await services.publish("vid_0", "review", [{"start": 0, "end": 2, "text": "ok"}], {"job": "r1"})
        self.assertIn("col_t", redis.hashes[server_tables.CHANGED_KEY])


if __name__ == "__main__":
    unittest.main()
