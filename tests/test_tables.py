"""Collection tables: the DuckDB file, the locked-down query worker and the
routes. No network: a small LeRobot-shaped dataset is written to a temp folder."""
import json
import os
import shutil
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ambient.config import settings
from ambient.index import tables
from ambient.index.store.sqlite import SqliteSegmentIndex
from ambient.server import tables as server_tables
from ambient.server.routes import index as index_routes

PUBLIC = {"x-ambient-scope": "public"}


def _make_dataset(root: str) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq
    os.makedirs(os.path.join(root, "meta"))
    os.makedirs(os.path.join(root, "data", "chunk-000"))
    with open(os.path.join(root, "meta", "info.json"), "w") as fh:
        json.dump({"codebase_version": "v2.1", "features": {"observation.image": {"dtype": "video"}}}, fh)
    with open(os.path.join(root, "meta", "episodes.jsonl"), "w") as fh:
        for i, n in enumerate((30, 50)):
            fh.write(json.dumps({"episode_index": i, "tasks": ["push the block"], "length": n}) + "\n")
    for i, n in enumerate((30, 50)):
        pq.write_table(pa.table({
            "episode_index": [i] * n, "frame_index": list(range(n)), "timestamp": [k / 10 for k in range(n)],
            "next.reward": [k / n if i else 0.1 for k in range(n)], "next.success": [bool(i and k == n - 1) for k in range(n)],
            "observation.state": [[float(k), 1.0] for k in range(n)],
        }), os.path.join(root, "data", "chunk-000", f"episode_{i:06d}.parquet"))


def _videos():
    return [{"video_id": f"vid_{i}", "filename": f"episode_{i:06d}_image.mp4", "duration": d, "collection_id": "col_t",
             "metadata": {"dataset": "ds", "episode_index": i, "camera": "image", "task": "push the block"}}
            for i, d in enumerate((3.0, 5.0))]


@unittest.skipUnless(tables.available(), "duckdb is not installed (the `index` extra)")
class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "ds")
        _make_dataset(self.root)
        self._old = settings.tables_folder
        settings.tables_folder = os.path.join(self.tmp, "tables")

    async def asyncTearDown(self):
        settings.tables_folder = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build(self, max_frame_bytes=10**9):
        path = os.path.join(self.tmp, "t.duckdb")
        ds = tables.lerobot_dataset_files(f"lerobot://{self.root}", max_frame_bytes=max_frame_bytes)
        return path, tables.build(path, _videos(), [ds])


class TestFile(Base):
    def test_tables_and_describe(self):
        path, names = self.build()
        self.assertEqual(names, ["videos", "episodes", "frames"])
        got = {t["name"]: t for t in tables.run(path, "describe")["tables"]}
        self.assertEqual(got["videos"]["rows"], 2)
        self.assertEqual(got["frames"]["rows"], 80)
        cols = [c["name"] for c in got["frames"]["columns"]]
        for c in ("dataset", "episode_index", "next_reward", "next_success", "observation_state", "t"):
            self.assertIn(c, cols)
        self.assertIn("video_id", got["videos"]["sample"][0])
        self.assertTrue(got["frames"]["note"])

    def test_a_query_joins_frames_to_videos(self):
        path, _ = self.build()
        out = tables.run(path, "query", "SELECT v.video_id, min(f.t) AS first_success_s FROM frames f "
                                        "JOIN videos v USING (dataset, episode_index) WHERE f.next_success GROUP BY ALL")
        self.assertEqual(out["columns"], ["video_id", "first_success_s"])
        self.assertEqual(out["rows"][0][0], "vid_1")
        self.assertAlmostEqual(out["rows"][0][1], 4.9, places=3)

    def test_rows_are_capped(self):
        path, _ = self.build()
        out = tables.run(path, "query", "SELECT * FROM frames", max_rows=7)
        self.assertEqual(len(out["rows"]), 7)
        self.assertTrue(out["truncated"])

    def test_large_frame_tables_are_left_out_with_a_note(self):
        path, names = self.build(max_frame_bytes=10)
        self.assertEqual(names, ["videos", "episodes"])

    def test_the_worker_cannot_reach_files_settings_or_writes(self):
        path, _ = self.build()
        secret = os.path.join(self.tmp, "secret.csv")
        with open(secret, "w") as fh:
            fh.write("a\n1\n")
        os.environ["TABLES_TEST_SECRET"] = "s3cr3t"
        self.addCleanup(os.environ.pop, "TABLES_TEST_SECRET", None)
        for sql in (f"SELECT * FROM read_csv('{secret}')", f"SELECT * FROM '{secret}'",
                    f"ATTACH '{self.tmp}/x.db' AS x", f"COPY videos TO '{self.tmp}/out.csv'",
                    "INSTALL httpfs", "SET enable_external_access=true", "DROP TABLE videos",
                    "INSERT INTO videos SELECT * FROM videos", "CREATE TABLE z AS SELECT 1",
                    "SELECT getenv('TABLES_TEST_SECRET')"):
            with self.assertRaises(tables.TablesError, msg=sql):
                tables.run(path, "query", sql)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "out.csv")))

    def test_a_runaway_query_is_stopped(self):
        path, _ = self.build()
        with self.assertRaises(tables.TablesError) as ctx:
            tables.run(path, "query", "SELECT count(*) FROM range(100000000000) a, range(1000) b", timeout_s=0.5)
        self.assertEqual(ctx.exception.code, "timeout")


class MemStore:
    def __init__(self, rows):
        self.rows = rows

    async def find_files(self, limit=1000, **equals):
        return [r for r in self.rows if all(r.get(k) == v for k, v in equals.items())][:limit]

    async def count_files_by_status(self, key, value):
        return {}


class TestService(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.index = SqliteSegmentIndex(os.path.join(self.tmp, "idx.sqlite"))
        await self.index.connect()
        await self.index.put_collection({"id": "col_t", "name": "t", "index": {}})
        await self.index.put_collection({"id": "col_open", "name": "open", "index": {}, "visibility": "public"})
        self.store = MemStore(_videos())
        app = FastAPI()
        app.include_router(index_routes.router)
        app.state.index, app.state.store, app.state.search = self.index, self.store, None
        self.client = TestClient(app, headers={"x-api-key": settings.api_key})

    async def asyncTearDown(self):
        await self.index.close()
        await super().asyncTearDown()

    async def test_rebuild_replaces_the_file_and_keeps_one(self):
        await server_tables.add_source(self.index, "col_t", f"lerobot://{self.root}")
        await server_tables.add_source(self.index, "col_t", f"lerobot://{self.root}")
        first = await server_tables.rebuild(self.index, self.store, "col_t")
        self.assertEqual(first["tables"], ["videos", "episodes", "frames"])
        second = await server_tables.rebuild(self.index, self.store, "col_t")
        col = await self.index.get_collection("col_t")
        self.assertEqual(col["tables_sources"], [f"lerobot://{self.root}"])
        self.assertEqual(col["tables"]["build_id"], second["build_id"])
        self.assertEqual(sorted(os.listdir(os.path.join(settings.tables_folder, "col_t"))),
                         [second["build_id"], f"{second['build_id']}.duckdb"])
        self.assertEqual(sorted(os.listdir(os.path.join(settings.tables_folder, "col_t", second["build_id"]))),
                         ["README.md", "episodes.parquet", "frames.parquet", "videos.parquet"])
        out = await server_tables.query(col, "SELECT count(*) FROM episodes")
        self.assertEqual(out["rows"], [[2]])
        await server_tables.remove(col)
        self.assertFalse(os.path.exists(os.path.join(settings.tables_folder, "col_t")))

    def test_routes(self):
        c = self.client
        self.assertEqual(c.get("/v1/collections/col_t/tables").status_code, 404)
        built = c.post("/v1/collections/col_t/tables/rebuild").json()
        self.assertEqual(built["tables"], ["videos"])
        got = c.get("/v1/collections/col_t/tables").json()
        self.assertEqual([t["name"] for t in got["data"]], ["videos"])
        rows = c.post("/v1/collections/col_t/tables/query",
                      json={"sql": "SELECT video_id FROM videos WHERE duration_s > 4"}).json()
        self.assertEqual(rows["rows"], [["vid_1"]])
        bad = c.post("/v1/collections/col_t/tables/query", json={"sql": "SELECT nope FROM videos"})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(c.post("/v1/collections/col_t/tables/query", json={}).status_code, 400)

    def test_table_files(self):
        c = self.client
        self.assertEqual(c.get("/v1/collections/col_t/tables/files").status_code, 404)
        c.post("/v1/collections/col_t/tables/rebuild")
        got = c.get("/v1/collections/col_t/tables/files").json()
        self.assertFalse(got["needs_rebuild"])
        (videos,) = got["data"]
        self.assertEqual((videos["table"], videos["file"], videos["rows"]), ("videos", "videos.parquet", 2))
        self.assertIn({"name": "video_id", "type": "VARCHAR"}, videos["columns"])
        self.assertNotIn("key", videos)
        whole = c.get("/v1/collections/col_t/tables/files/videos.parquet")
        self.assertEqual(whole.status_code, 200)
        self.assertEqual(whole.content[:4], b"PAR1")
        self.assertEqual(len(whole.content), videos["size_bytes"])
        part = c.get("/v1/collections/col_t/tables/files/videos.parquet", headers={"range": "bytes=0-3"})
        self.assertEqual((part.status_code, part.content), (206, b"PAR1"))
        for name in ("nope.parquet", "..%2F..%2Fetc%2Fpasswd", "videos.duckdb"):
            self.assertEqual(c.get(f"/v1/collections/col_t/tables/files/{name}").status_code, 404, name)

    async def test_a_build_without_files_asks_for_a_rebuild(self):
        await server_tables.rebuild(self.index, self.store, "col_t")
        col = await self.index.get_collection("col_t")
        del col["tables"]["files"]
        await self.index.put_collection(col)
        got = self.client.get("/v1/collections/col_t/tables/files").json()
        self.assertEqual((got["needs_rebuild"], got["data"]), (True, []))

    def test_public_scope_reads_files_of_public_collections_only(self):
        c = self.client
        self.store.rows.append({**_videos()[0], "video_id": "vid_open", "collection_id": "col_open"})
        c.post("/v1/collections/col_open/tables/rebuild")
        c.post("/v1/collections/col_t/tables/rebuild")
        self.assertEqual(c.get("/v1/collections/col_open/tables/files", headers=PUBLIC).status_code, 200)
        self.assertEqual(c.get("/v1/collections/col_open/tables/files/videos.parquet", headers=PUBLIC).status_code, 200)
        self.assertIn(c.get("/v1/collections/col_t/tables/files", headers=PUBLIC).status_code, (403, 404))
        self.assertIn(c.get("/v1/collections/col_t/tables/files/videos.parquet", headers=PUBLIC).status_code,
                      (403, 404))

    def test_public_scope_cannot_use_tables(self):
        c = self.client
        c.post("/v1/collections/col_open/tables/rebuild")
        self.assertEqual(c.get("/v1/collections/col_open/tables").status_code, 200)
        for call in (lambda: c.get("/v1/collections/col_open/tables", headers=PUBLIC),
                     lambda: c.post("/v1/collections/col_open/tables/query", json={"sql": "SELECT 1"}, headers=PUBLIC),
                     lambda: c.post("/v1/collections/col_open/tables/rebuild", headers=PUBLIC)):
            self.assertIn(call().status_code, (403, 404))


if __name__ == "__main__":
    unittest.main()
