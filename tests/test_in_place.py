"""Querying a source dataset where it lives: the commit an import records, the
query guide, the source columns of `videos`, and the signed links a collection
hands out. No network: the Hub and the bucket are replaced."""
import datetime as dt
import os
import shutil
import tempfile
import types
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ambient.config import settings
from ambient.index import in_place, tables
from ambient.index.store.sqlite import SqliteSegmentIndex
from ambient.server import tables as server_tables
from ambient.server.routes import index as index_routes

PUBLIC = {"x-ambient-scope": "public"}
REPO = "acme/robots"


def _commit(sha, when):
    return types.SimpleNamespace(commit_id=sha, created_at=dt.datetime.fromisoformat(when).replace(tzinfo=dt.timezone.utc))


class FakeHub:
    """A Hub with three commits of one dataset, newest first as the library lists them."""
    commits = [_commit("c3", "2026-12-20T00:00:00"), _commit("c2", "2026-12-10T00:00:00"),
               _commit("c1", "2026-12-01T00:00:00")]

    def dataset_info(self, repo, revision=None):
        return types.SimpleNamespace(sha={"main": "c3", None: "c3", "v1": "c1"}[revision])

    def list_repo_commits(self, repo, repo_type=None):
        return self.commits


def _hub_videos(collection="col_h"):
    return [{"video_id": f"vid_{i}", "filename": f"episode_{i:06d}_cam.mp4", "duration": 5.0, "collection_id": collection,
             "source_type": "hf", "source_uri": f"hf://datasets/{REPO}/videos/cam/chunk-000/file-000.mp4",
             "source_span": [i * 5.0, i * 5.0 + 5.0], "source_revision": "c2" if i else None,
             "metadata": {"dataset": REPO, "episode_index": i, "camera": "cam", "source_repo": "must not win"}}
            for i in range(2)]


class TestInPlace(unittest.TestCase):
    def test_hub_uris(self):
        self.assertEqual(in_place.hub_repo(f"hf://datasets/{REPO}"), (REPO, None, ""))
        self.assertEqual(in_place.hub_repo(f"hf://datasets/{REPO}@v1/videos/a.mp4"), (REPO, "v1", "videos/a.mp4"))
        for other in (None, "", "lerobot:///data/ds", "file:///a.mp4", "hf://datasets/acme", "s3://b/k"):
            self.assertIsNone(in_place.hub_repo(other))

    def test_commit_at_import_time(self):
        with mock.patch("ambient.index.connectors._hf_api", lambda token=None: FakeHub()):
            self.assertEqual(in_place.commit_at(REPO), "c3")                                   # now
            self.assertEqual(in_place.commit_at(REPO, revision="v1"), "c1")                    # a named revision
            self.assertEqual(in_place.commit_at(REPO, at="2026-12-15T09:00:00Z"), "c2")        # current that day
            self.assertEqual(in_place.commit_at(REPO, at="2026-12-10T00:00:00Z"), "c2")
            self.assertEqual(in_place.commit_at(REPO, at="2026-11-01T00:00:00Z"), "c1")        # before the first: the first
            self.assertEqual(in_place.commit_at(REPO, at="2027-01-01T00:00:00Z"), "c3")

        def broken(token=None):
            raise RuntimeError("the Hub is down")
        with mock.patch("ambient.index.connectors._hf_api", broken):
            self.assertIsNone(in_place.commit_at(REPO))                                        # never raises

    def test_lerobot_guide(self):
        g = in_place.lerobot_guide(REPO, "c2", {"codebase_version": "v3.0"})
        self.assertEqual((g["repo"], g["revision"], g["layout"], g["base"]),
                         (REPO, "c2", "lerobot v3.0", f"hf://datasets/{REPO}@c2"))
        paths = {t["name"]: t["path"] for t in g["tables"]}
        self.assertEqual(paths, {"episodes": f"hf://datasets/{REPO}@c2/meta/episodes/**/*.parquet",
                                 "frames": f"hf://datasets/{REPO}@c2/data/**/*.parquet",
                                 "tasks": f"hf://datasets/{REPO}@c2/meta/tasks.parquet"})
        self.assertIn("episode_index", g["tables"][0]["join"])
        self.assertIn("camera", g["tables"][0]["join"])
        self.assertIn("second 0", g["tables"][1]["note"])
        self.assertIn(paths["episodes"], g["example"])
        self.assertNotIn("note", g)
        old = in_place.lerobot_guide(REPO, None, {"codebase_version": "v2.1"})
        self.assertEqual(old["tables"][0]["path"], f"hf://datasets/{REPO}/meta/episodes.jsonl")
        self.assertEqual(old["tables"][2]["path"], f"hf://datasets/{REPO}/meta/tasks.jsonl")
        self.assertIn("not recorded", old["note"])                                             # says the paths read the latest

    def test_mapping_guide(self):
        g = in_place.mapping_guide(REPO, "c2", {"preset": "video_folder", "tables": [
            {"name": "metadata", "files": ["train/metadata.csv"], "format": "csv", "key": "file_name"},
            {"name": "notes", "files": ["a.parquet", "b.parquet"], "format": "parquet", "key": None}]})
        self.assertEqual(g["tables"][0]["path"], f"hf://datasets/{REPO}@c2/train/metadata.csv")
        self.assertIn("'file_name'", g["tables"][0]["join"])
        self.assertIn("source_path", g["tables"][0]["join"])
        self.assertEqual(len(g["tables"][1]["path"]), 2)
        self.assertEqual(g["tables"][1]["join"], "not linked to videos")
        # A keyed table comes with a join that is ready to run, over every one of its files.
        query = g["tables"][0]["query"]
        self.assertEqual(query, g["example"])
        self.assertIn(f"read_csv(['hf://datasets/{REPO}@c2/train/metadata.csv'], filename = true) m", query)
        self.assertIn("JOIN read_parquet('<the videos link>') v ON v.source_path = concat_ws('/', nullif(", query)
        self.assertIn('m."file_name")', query)
        self.assertNotIn("query", g["tables"][1])
        many = in_place.mapping_guide(REPO, None, {"tables": [
            {"name": "metadata", "files": ["a/metadata.jsonl", "b/metadata.jsonl"], "key": "clip"}]})
        self.assertIn(f"read_json_auto(['hf://datasets/{REPO}/a/metadata.jsonl', 'hf://datasets/{REPO}/b/metadata.jsonl']",
                      many["example"])
        only = in_place.mapping_guide(REPO, "c2", {"tables": [{"name": "notes", "files": ["n.parquet"], "key": None}]})
        self.assertEqual(only["example"], f"SELECT * FROM 'hf://datasets/{REPO}@c2/n.parquet' LIMIT 5")

    def test_the_mapping_join_finds_each_video_beside_its_table(self):
        import duckdb
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            for folder, rows in (("a", "x.mp4,1\ny.mp4,2\n"), ("b", "x.mp4,3\n"), ("", "top.mp4,4\n")):
                os.makedirs(os.path.join(tmp, folder), exist_ok=True)
                with open(os.path.join(tmp, folder, "metadata.csv"), "w") as fh:
                    fh.write("file_name,n\n" + rows)
            paths = [os.path.join(tmp, f, "metadata.csv") if f else os.path.join(tmp, "metadata.csv") for f in ("a", "b", "")]
            query = in_place._mapping_join(tmp, paths, "file_name")
            con = duckdb.connect()
            con.execute("CREATE TABLE vids AS SELECT * FROM (VALUES ('v1', 'a/x.mp4'), ('v2', 'b/x.mp4'), "
                        "('v3', 'top.mp4'), ('v4', 'c/none.mp4')) t(video_id, source_path)")
            got = con.execute(query.replace("read_parquet('<the videos link>')", "vids")
                              .replace("SELECT v.video_id, m.*", "SELECT v.video_id, m.n") + " ORDER BY 1").fetchall()
            self.assertEqual(got, [("v1", 1), ("v2", 3), ("v3", 4)])       # the same file name in two folders stays apart
        self.assertIsNone(in_place.mapping_guide(REPO, "c2", {"preset": "files", "tables": []}))

    def test_source_columns(self):
        a, b = _hub_videos()
        self.assertEqual(in_place.source_columns(b), {"source_repo": REPO, "source_revision": "c2",
                                                      "source_path": "videos/cam/chunk-000/file-000.mp4",
                                                      "source_start_s": 5.0, "source_end_s": 10.0})
        self.assertIsNone(in_place.source_columns(a)["source_revision"])
        self.assertEqual(in_place.source_columns(a, {REPO: "c1"})["source_revision"], "c1")    # the collection's commit
        upload = in_place.source_columns({"source_uri": None, "r2_key": "videos/x.mp4"})
        self.assertEqual(set(upload), set(in_place.SOURCE_COLUMNS))
        self.assertTrue(all(v is None for v in upload.values()))


class MemStore:
    def __init__(self, rows):
        self.rows = rows

    async def find_files(self, limit=1000, **equals):
        return [r for r in self.rows if all(r.get(k) == v for k, v in equals.items())][:limit]

    async def count_files_by_status(self, key, value):
        return {}


class FakeBucket:
    bucket = "b"

    def __init__(self):
        self.signed = []

    def upload_file(self, path, key, extra_args=None):
        return key

    def get_presigned_url(self, key, expires_in=300):
        self.signed.append((key, expires_in))
        return f"https://r2.example/{key}?X-Amz-Expires={expires_in}&X-Amz-Signature=s"


@unittest.skipUnless(tables.available(), "duckdb is not installed (the `index` extra)")
class TestCollection(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = settings.tables_folder
        settings.tables_folder = os.path.join(self.tmp, "tables")
        self.index = SqliteSegmentIndex(os.path.join(self.tmp, "idx.sqlite"))
        await self.index.connect()
        await self.index.put_collection({"id": "col_h", "name": "hub", "index": {}, "visibility": "public"})
        await self.index.put_collection({"id": "col_u", "name": "uploads", "index": {}, "visibility": "public"})
        await self.index.put_collection({"id": "col_p", "name": "private", "index": {}})
        self.store = MemStore(_hub_videos() + [
            {"video_id": "vid_u", "filename": "a.mp4", "duration": 3.0, "collection_id": "col_u", "metadata": {"k": 1}}])
        self.bucket = FakeBucket()
        app = FastAPI()
        app.include_router(index_routes.router)
        app.state.index, app.state.store, app.state.search = self.index, self.store, None
        self.client = TestClient(app, headers={"x-api-key": settings.api_key})
        self.patches = [mock.patch.object(server_tables, "_bucket", lambda: self.bucket),
                        mock.patch("ambient.index.connectors._hf_api", lambda token=None: FakeHub())]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        await self.index.close()
        settings.tables_folder = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rows(self, col, sql):
        return tables.run(server_tables._local(col["id"], col["tables"]["build_id"]), "query", sql)["rows"]

    async def test_videos_say_where_they_came_from(self):
        await server_tables.note_source(self.index, "col_h", f"hf://datasets/{REPO}", "c1")
        await server_tables.rebuild(self.index, self.store, "col_h")
        col = await self.index.get_collection("col_h")
        self.assertEqual(self._rows(col, "SELECT video_id, source_repo, source_revision, source_path, source_start_s, "
                                         "source_end_s, episode_index FROM videos ORDER BY video_id"),
                         [["vid_0", REPO, "c1", "videos/cam/chunk-000/file-000.mp4", 0.0, 5.0, 0],     # the collection's commit
                          ["vid_1", REPO, "c2", "videos/cam/chunk-000/file-000.mp4", 5.0, 10.0, 1]])   # its own
        cols = [c["name"] for c in next(f for f in col["tables"]["files"] if f["table"] == "videos")["columns"]]
        self.assertEqual(cols.count("source_repo"), 1)                 # a metadata key of the same name does not double it
        # Whole files have no start or end, so those two columns are left out.
        whole = [{**v, "source_span": None} for v in _hub_videos()]
        path = os.path.join(self.tmp, "whole.duckdb")
        tables.build(path, whole, [], None, {REPO: "c1"})
        names = [r[0] for r in tables.run(path, "query", "SELECT column_name FROM information_schema.columns "
                                                          "WHERE table_name = 'videos' ORDER BY ordinal_position")["rows"]]
        self.assertEqual([n for n in names if n.startswith("source_")], ["source_repo", "source_revision", "source_path"])
        # A collection with no Hub videos gets no empty source columns.
        await server_tables.rebuild(self.index, self.store, "col_u")
        up = await self.index.get_collection("col_u")
        self.assertNotIn("source_repo", [c["name"] for c in up["tables"]["files"][0]["columns"]])

    async def test_a_source_recorded_before_commits_gets_the_one_of_its_import_day(self):
        col = await self.index.get_collection("col_h")
        await self.index.put_collection({**col, "tables_mappings": [{"uri": f"hf://datasets/{REPO}", "mapping": {
            "preset": "video_folder", "tables": [{"name": "meta", "files": ["metadata.csv"], "format": "csv", "key": "file_name"}]}}]})
        await self.index.put_import({"id": "imp_1", "uri": f"hf://datasets/{REPO}", "collection_id": "col_h",
                                     "created_at": "2026-12-15T09:00:00Z"})
        with mock.patch.object(server_tables, "_mapped_tables", lambda *a, **k: []):
            entry = await server_tables.rebuild(self.index, self.store, "col_h")
        col = await self.index.get_collection("col_h")
        self.assertEqual([(s["repo"], s["revision"], s["imported_at"]) for s in col["sources"]],
                         [(REPO, "c2", "2026-12-15T09:00:00Z")])
        self.assertEqual(entry["sources"][0]["base"], f"hf://datasets/{REPO}@c2")
        self.assertEqual(entry["sources"][0]["tables"][0]["path"], f"hf://datasets/{REPO}@c2/metadata.csv")
        self.assertEqual(self._rows(col, "SELECT DISTINCT source_revision FROM videos ORDER BY 1"), [["c2"]])

    async def test_noting_a_source_keeps_one_entry_per_repo(self):
        await server_tables.note_source(self.index, "col_h", f"hf://datasets/{REPO}", "c1", "2026-12-01T00:00:00Z")
        await server_tables.note_source(self.index, "col_h", f"hf://datasets/{REPO}", "c3", "2026-12-21T00:00:00Z")
        await server_tables.note_source(self.index, "col_h", "lerobot:///local/ds", "x")
        col = await self.index.get_collection("col_h")
        self.assertEqual([(s["repo"], s["revision"]) for s in col["sources"]], [(REPO, "c3")])

    async def test_details_hand_out_signed_links_and_guides(self):
        col = await self.index.get_collection("col_h")
        guide = in_place.lerobot_guide(REPO, "c2", {"codebase_version": "v3.0"})
        await self.index.put_collection({**col, "tables": {
            "build_id": "b1", "built_at": "2026-12-31T10:00:00Z", "key": "tables/col_h/b1.duckdb", "sources": [guide],
            "files": [{"table": "videos", "file": "videos.parquet", "rows": 2, "key": "tables/col_h/b1/videos.parquet"},
                      {"table": "frames", "file": "frames.parquet", "rows": 9, "key": "tables/col_h/b1/frames.parquet"}]}})
        with mock.patch.object(settings, "tables_link_ttl_s", 3600):
            got = self.client.get("/v1/collections/col_h/details", headers=PUBLIC).json()["tables"]
        self.assertEqual((got["built_at"], got["link_ttl_s"]), ("2026-12-31T10:00:00Z", 3600))
        # The dataset's own tables are read in place, so only `videos` gets a link.
        self.assertEqual([f["table"] for f in got["files"]], ["videos"])
        self.assertEqual(got["files"][0]["url"],
                         "https://r2.example/tables/col_h/b1/videos.parquet?X-Amz-Expires=3600&X-Amz-Signature=s")
        self.assertNotIn("key", got["files"][0])
        self.assertEqual(got["sources"][0]["tables"][1]["path"], f"hf://datasets/{REPO}@c2/data/**/*.parquet")
        self.assertEqual(self.bucket.signed, [("tables/col_h/b1/videos.parquet", 3600)])

    async def test_details_for_other_collections(self):
        # No Hub source: every table file is ours to hand out.
        up = await self.index.get_collection("col_u")
        await self.index.put_collection({**up, "tables": {"build_id": "b2", "built_at": "t", "files": [
            {"table": "videos", "file": "videos.parquet", "key": "k1"}, {"table": "labels", "file": "labels.parquet", "key": "k2"}]}})
        got = self.client.get("/v1/collections/col_u/details").json()["tables"]
        self.assertEqual([(f["table"], "url" in f) for f in got["files"]], [("videos", True), ("labels", True)])
        self.assertEqual(got["sources"], [])
        # No tables yet: nothing to hand out, and the rest of the details still come.
        self.assertIsNone(self.client.get("/v1/collections/col_h/details").json()["tables"])
        # A private collection stays hidden from the public scope, links and all.
        self.assertIn(self.client.get("/v1/collections/col_p/details", headers=PUBLIC).status_code, (403, 404))
        # No bucket: the files are listed without links.
        with mock.patch.object(server_tables, "_bucket", lambda: None):
            got = self.client.get("/v1/collections/col_u/details").json()["tables"]
        self.assertEqual([("url" in f) for f in got["files"]], [False, False])


class TestImportRecordsTheCommit(unittest.IsolatedAsyncioTestCase):
    async def test_revision_of_an_import(self):
        from ambient.server.indexing import ImportRunner
        svc = ImportRunner.__new__(ImportRunner)
        svc._token = mock.AsyncMock(return_value="hf_secret")
        seen = {}

        def fake_commit(repo, *, revision=None, at=None, token=None):
            seen.update(repo=repo, revision=revision, token=token)
            return "c9"
        with mock.patch.object(in_place, "commit_at", fake_commit):
            self.assertEqual(await svc._source_revision("imp_1", f"hf://datasets/{REPO}@v1"), "c9")
            self.assertEqual(seen, {"repo": REPO, "revision": "v1", "token": "hf_secret"})
            self.assertIsNone(await svc._source_revision("imp_1", "file:///videos"))
        with mock.patch.object(in_place, "commit_at", mock.Mock(side_effect=RuntimeError("down"))):
            self.assertIsNone(await svc._source_revision("imp_1", f"hf://datasets/{REPO}"))      # the import goes on


if __name__ == "__main__":
    unittest.main()
