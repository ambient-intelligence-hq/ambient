"""A manifest run's rows as one Parquet file with a link and a card. Needs
Postgres (the job store); the bucket is replaced."""
from __future__ import annotations

import io
import shutil
from pathlib import Path
from unittest import mock

from ambient.config import settings
from ambient.server import run_export
from ambient.server import tables as server_tables
from tests.test_jobs_api import ApiCase

REPO = "acme/robots"


class Bucket:
    bucket = "b"

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.signed: list[tuple[str, int]] = []

    def upload_file(self, path, key, extra_args=None):
        self.files[key] = Path(path).read_bytes()

    def get_presigned_url(self, key, expires_in=300):
        self.signed.append((key, expires_in))
        return f"https://r2.example/{key}?sig=1"


class Files:
    RECS = {"v1": {"video_id": "v1", "filename": "ep0.mp4", "collection_id": "col_1",
                   "source_uri": f"hf://datasets/{REPO}/videos/cam/file-000.mp4", "source_span": [0.0, 9.5]},
            "v2": {"video_id": "v2", "filename": "clip.mp4"}}

    async def get_file(self, video_id):
        return self.RECS.get(video_id)

    async def find_files(self, **_):
        return []


class Index:
    async def get_collection(self, ref):
        return {"id": "col_1", "sources": [{"repo": REPO, "revision": "c2"}]} if ref == "col_1" else None


def read(data: bytes) -> list[dict]:
    import pyarrow.parquet as pq
    return pq.read_table(io.BytesIO(data)).to_pylist()


class ExportTest(ApiCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.app.state.store, self.app.state.index = Files(), Index()
        self.bucket = Bucket()
        self.patch = mock.patch.object(server_tables, "_bucket", lambda: self.bucket)
        self.patch.start()
        from ambient.jobs.manifest import read_folder
        files = read_folder(Path(__file__).parent / "fixtures" / "manifests" / "ego-coach")
        self.spec = (await self.http.post("/recipes", json={"name": "ego-coach", "spec": {
            "executor": "manifest", "manifest": files}})).json()["spec"]
        self.svc._loop_task.cancel()
        store = self.svc.store
        self.run_id = await store.create_run("ego-coach", 1, ["v1", "v2"], concurrency=1, kind="trial")
        self.see, self.other = self.spec["steps"][0], self.spec["steps"][1]
        self.assertEqual(self.see["id"], "see")
        await store.put_step_rows([
            {"step_hash": self.see["hash"], "row_id": "r1", "video_id": "v1", "step": "see", "manifest": "ego-coach",
             "state": "ok", "output": {"line": "hands", "n": 2}, "cost_usd": 0.01, "start": 12.0, "end": 14.0},
            {"step_hash": self.see["hash"], "row_id": "r2", "video_id": "v2", "step": "see", "manifest": "ego-coach",
             "state": "failed", "error_kind": "server", "error": "502"},
            {"step_hash": self.see["hash"], "row_id": "r9", "video_id": "v9", "step": "see", "manifest": "ego-coach",
             "state": "ok", "output": {"line": "another run's video"}},
            {"step_hash": self.other["hash"], "row_id": "r1", "video_id": "v1", "step": self.other["id"],
             "manifest": "ego-coach", "state": "dropped", "start": 12.0, "end": 14.0},
        ])

    async def asyncTearDown(self):
        self.patch.stop()
        await super().asyncTearDown()

    async def test_the_file_the_link_and_the_card(self):
        res = await self.http.post(f"/runs/{self.run_id}/export")
        self.assertEqual(res.status_code, 200, res.text)
        out = res.json()
        key = f"exports/runs/{self.run_id}/rows.parquet"
        self.assertEqual((out["type"], out["file"], out["rows"], out["videos"]), ("job_run_export", "rows.parquet", 3, 2))
        self.assertEqual({k: n for k, n in out["steps"].items() if n}, {"see": 2, self.other["id"]: 1})
        self.assertEqual((out["url"], out["link_ttl_s"]), (f"https://r2.example/{key}?sig=1", 3600))
        self.assertEqual(self.bucket.signed, [(key, 3600)])
        self.assertEqual(out["sources"], [{"repo": REPO, "revision": "c2"}])
        self.assertEqual([c["name"] for c in out["columns"]], [n for n, _ in run_export.COLUMNS])
        rows = read(self.bucket.files[key])
        self.assertEqual([(r["step"], r["row_id"], r["video_id"], r["state"]) for r in rows],
                         [("see", "r1", "v1", "ok"), ("see", "r2", "v2", "failed"), (self.other["id"], "r1", "v1", "dropped")])
        first = rows[0]
        self.assertEqual((first["run_id"], first["manifest"], first["manifest_version"]), (self.run_id, "ego-coach", "1"))
        self.assertEqual((first["start_s"], first["end_s"], first["output"], first["cost_usd"], first["filename"]),
                         (12.0, 14.0, '{"line": "hands", "n": 2}', 0.01, "ep0.mp4"))
        # Where the video came from: the repo, the commit the collection recorded, the file and the seconds of it.
        self.assertEqual([first[c] for c in ("source_repo", "source_revision", "source_path", "source_start_s", "source_end_s")],
                         [REPO, "c2", "videos/cam/file-000.mp4", 0.0, 9.5])
        self.assertEqual((rows[1]["output"], rows[1]["error"], rows[1]["source_repo"], rows[1]["start_s"]),
                         (None, "502", None, None))
        card = out["card"]
        self.assertTrue(card.startswith("---\nconfigs:\n- config_name: rows\n  data_files: rows.parquet\n---\n"))
        self.assertIn(f"# ego-coach (run {self.run_id})", card)
        self.assertIn("- `see` (", card)
        self.assertIn(f"[`{REPO}`](https://huggingface.co/datasets/{REPO}) at commit `c2`", card)
        self.assertIn("- `source_revision`: the commit of that dataset that was indexed", card)

    async def test_a_collection_not_rebuilt_yet_still_gets_its_commit(self):
        class Bare(Index):
            async def get_collection(self, ref):
                return {"id": "col_1", "tables_sources": [f"hf://datasets/{REPO}"]} if ref == "col_1" else None

            async def list_imports(self, limit=100):
                return [{"collection_id": "col_1", "uri": f"hf://datasets/{REPO}", "created_at": "2026-12-01T00:00:00Z"}]
        self.app.state.index = Bare()
        asked = []

        def commit_at(repo, *, revision=None, at=None, token=None):
            asked.append((repo, at))
            return "c1"
        from ambient.index import in_place
        with mock.patch.object(in_place, "commit_at", commit_at):
            out = (await self.http.post(f"/runs/{self.run_id}/export", json={"steps": ["see"]})).json()
        self.assertEqual(asked, [(REPO, "2026-12-01T00:00:00Z")])           # the commit current when it was imported
        self.assertEqual(out["sources"], [{"repo": REPO, "revision": "c1"}])
        rows = read(self.bucket.files[f"exports/runs/{self.run_id}/rows.parquet"])
        self.assertEqual([r["source_revision"] for r in rows], ["c1", None])   # the second video has no Hub source
        # The Hub being down costs the commit, not the file.
        with mock.patch.object(server_tables, "_sources", mock.AsyncMock(side_effect=RuntimeError("down"))):
            res = await self.http.post(f"/runs/{self.run_id}/export", json={"steps": ["see"]})
        self.assertEqual((res.status_code, res.json()["sources"]), (200, [{"repo": REPO, "revision": None}]))

    async def test_some_steps_and_what_is_refused(self):
        res = await self.http.post(f"/runs/{self.run_id}/export", json={"steps": ["see"]})
        self.assertEqual((res.json()["rows"], res.json()["steps"]), (2, {"see": 2}))
        self.assertEqual((await self.http.post(f"/runs/{self.run_id}/export", json={"steps": ["nope"]})).status_code, 400)
        self.assertEqual((await self.http.post(f"/runs/{self.run_id}/export", json={"steps": "see"})).status_code, 400)
        self.assertEqual((await self.http.post("/runs/run_000000000000/export")).status_code, 404)
        with mock.patch.object(settings, "run_export_max_rows", 2):
            res = await self.http.post(f"/runs/{self.run_id}/export")
        self.assertEqual((res.status_code, "too_many_rows" in res.text), (400, True))
        empty = await self.svc.store.create_run("ego-coach", 1, ["v7"], concurrency=1, kind="trial")
        res = await self.http.post(f"/runs/{empty}/export")
        self.assertEqual((res.status_code, "no_rows" in res.text), (409, True))
        with mock.patch.object(server_tables, "_bucket", lambda: None):
            self.assertEqual((await self.http.post(f"/runs/{self.run_id}/export")).status_code, 503)

    async def test_only_the_runs_owner_gets_it(self):
        other = {"x-ambient-scope": "public", "x-ambient-user": "someone-else"}
        res = await self.http.post(f"/runs/{self.run_id}/export", headers=other)
        self.assertIn(res.status_code, (403, 404), res.text)
        self.assertEqual(self.bucket.files, {})


if __name__ == "__main__":
    import unittest
    unittest.main()
