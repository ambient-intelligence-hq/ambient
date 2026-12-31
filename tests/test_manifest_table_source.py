"""Rows from a query over the collection's tables (`source: table`): the
format, the rows a query's result makes, the query run for one video, a run,
and the check when a run starts."""
from __future__ import annotations

import os
import re
import tempfile
import unittest
from typing import Any
from unittest import mock

from ambient.index import tables
from ambient.jobs import manifest_services
from ambient.jobs.executors import ItemError
from ambient.jobs.manifest import load_manifest
from ambient.jobs.manifest.docs import read_topic
from ambient.jobs.manifest_run import MAX_SOURCE_ROWS, ManifestExecutor, ModelAnswer, Services, table_rows
from ambient.server import tables as server_tables
from tests.test_manifest_runs import MemoryRows
from tests.test_manifest_sources import files, problems

QUERY = 'SELECT v.video_id, s.start_s AS start, s.end_s AS "end", s.subtask AS text, s.skill\n' \
        "FROM subtasks s JOIN videos v USING (episode_index)"


def with_source(block: str, read: str = "[source.text]") -> dict[str, str]:
    def change(text: str) -> str:
        text, n = re.subn(r"source:\n  layer: captions[^\n]*\n", block, text)
        assert n == 1
        return text.replace("read: [source.text]", f"read: {read}")
    return files("layer-check", change)


def table_block(query: str = QUERY, extra: str = "") -> str:
    body = "".join(f"      {line}\n" for line in query.splitlines())
    return f"source:\n  table:\n    query: |\n{body}{extra}"


class FormatTest(unittest.TestCase):
    def test_a_query_as_text_or_with_options(self):
        short = load_manifest(with_source("source:\n  table: select video_id from videos;\n"))
        self.assertEqual(short.source, {"table": {"query": "select video_id from videos"}})   # the last ; goes
        self.assertIsNone(short.source_layer)
        self.assertIsNone(short.source_fields)                    # whatever the query returns
        full = load_manifest(with_source(table_block(extra="    fill_end: true\n"), "[source.text, source.skill]"))
        self.assertEqual(full.source, {"table": {"query": QUERY, "fill_end": True}})
        # Another query is another source: steps run again.
        other = load_manifest(with_source(table_block(QUERY + " WHERE s.skill = 'pick'")))
        self.assertNotEqual(full.steps[0].hash.split()[0], "")
        self.assertNotEqual(load_manifest(with_source(table_block())).steps[0].hash, other.steps[0].hash)

    def test_what_is_refused(self):
        for bad, said in (("source:\n  table: drop table videos\n", "one SELECT statement"),
                          ("source:\n  table: select 1; select 2\n", "no ';' inside"),
                          ("source:\n  table: ''\n", ""),
                          ("source:\n  table: select video_id from videos limit 10\n", "no LIMIT or OFFSET"),
                          ("source:\n  table: select video_id from videos order by 1 OFFSET 5\n", "no LIMIT or OFFSET"),
                          ("source:\n  table: {fill_end: true}\n", "not valid"),
                          ("source:\n  table: select 1\n  video: true\n", "exactly one of: layer, video, windows, table")):
            found = problems(with_source(bad))
            self.assertTrue(any(w.startswith("source") and said in p for w, p in found), (bad, found))
        # A limit in a subquery, or the word in a name, a string or a comment, is fine.
        for fine in ("select video_id from (select * from videos limit 5) v",
                     "select video_id, 'no limit' as text from videos -- limit 3",
                     'select video_id, speed_limit as "limit" from videos',
                     "with v as (select * from videos order by 1 limit 2 offset 1) select video_id from v"):
            self.assertEqual(problems(with_source(table_block(fine))), [], fine)
        self.assertIn("source: {table: <SELECT>}", read_topic("sources")["text"])


class RowsTest(unittest.TestCase):
    RESULT = {"columns": ["video_id", "start", "end", "text", "skill", "n"],
              "rows": [["v1", 4.0, 9.5, "place cup", "place", 2], ["v1", 0.0, 4.0, "pick cup", "pick", 1],
                       ["v2", 0.0, 3.0, "other video", "pick", 1], ["v1", None, None, "whole", None, 0],
                       ["v1", 12.0, None, "a moment", "tap", 3]]}

    def test_rows_fields_and_order(self):
        rows = table_rows("v1", self.RESULT)
        self.assertEqual([(r.start, r.end, r.values["source.text"]) for r in rows],
                         [(None, None, "whole"), (0.0, 4.0, "pick cup"), (4.0, 9.5, "place cup"), (12.0, None, "a moment")])
        self.assertEqual(rows[1].values, {"source.skill": "pick", "source.n": 1, "source.text": "pick cup",
                                          "source.start": 0.0, "source.end": 4.0})
        # Ids do not depend on the order the query gave the rows in.
        again = table_rows("v1", {**self.RESULT, "rows": list(reversed(self.RESULT["rows"]))})
        self.assertEqual([r.id for r in again], [r.id for r in rows])
        self.assertEqual(len({r.id for r in rows}), 4)
        self.assertEqual(table_rows("v3", self.RESULT), [])

    def test_fill_end_and_rows_with_the_same_times(self):
        filled = table_rows("v1", self.RESULT, duration=30.0)
        self.assertEqual((filled[-1].start, filled[-1].end), (12.0, 30.0))
        self.assertEqual((filled[0].start, filled[0].end), (None, None))          # a whole-video row stays one
        twice = {"columns": ["video_id", "start", "end", "text"],
                 "rows": [["v1", 1, 2, "b"], ["v1", 1, 2, "a"]]}
        rows = table_rows("v1", twice)
        self.assertEqual([r.values["source.text"] for r in rows], ["a", "b"])
        self.assertNotEqual(rows[0].id, rows[1].id)

    def test_what_a_result_must_be(self):
        for result, said in (({"columns": ["start"], "rows": [[1]]}, "video_id column"),
                             ({"columns": ["video_id", "start"], "rows": [["v1", "soon"]]}, "numbers"),
                             ({"columns": ["video_id", "start", "end"], "rows": [["v1", 5, 2]]}, "before it starts")):
            with self.assertRaises(ItemError) as ctx:
                table_rows("v1", result)
            self.assertEqual(ctx.exception.kind, "rejected")
            self.assertIn(said, str(ctx.exception))
        many = {"columns": ["video_id", "start"], "rows": [["v1", float(i)] for i in range(MAX_SOURCE_ROWS + 5)]}
        self.assertEqual(len(table_rows("v1", many)), MAX_SOURCE_ROWS)


class _Store:
    def __init__(self, recs): self.recs = recs
    async def get_file(self, video_id): return self.recs.get(video_id)


class _Index:
    def __init__(self, cols): self.cols = cols
    async def get_collection(self, cid): return self.cols.get(cid)


@unittest.skipUnless(tables.available(), "duckdb is not installed (the `index` extra)")
class QueryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import duckdb
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "t.duckdb")
        con = duckdb.connect(self.db)
        con.execute("CREATE TABLE videos AS SELECT * FROM (VALUES ('vid_a', 0), ('vid_b', 1)) t(video_id, episode_index)")
        con.execute("CREATE TABLE subtasks AS SELECT * FROM (VALUES (0, 0.0, 4.0, 'pick cup', 'pick'), "
                    "(0, 4.0, 9.5, 'place cup', 'place'), (1, 0.0, 3.0, 'open door', 'open')) "
                    "t(episode_index, start_s, end_s, subtask, skill)")
        con.close()
        self.store = _Store({"vid_a": {"collection_id": "col_t"}, "vid_b": {"collection_id": "col_t"},
                             "vid_loose": {}, "vid'x": {"collection_id": "col_t"}})
        self.index = _Index({"col_t": {"id": "col_t"}})

        async def path(collection):
            return self.db
        self.patch = mock.patch.object(server_tables, "_path", path)
        self.patch.start()

    async def asyncTearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    async def ask(self, video_id, query=QUERY):
        return await manifest_services.table_query(self.store, self.index, video_id, query, 100)

    async def test_one_videos_rows(self):
        rows = table_rows("vid_a", await self.ask("vid_a"))
        self.assertEqual([(r.start, r.end, r.values["source.text"], r.values["source.skill"]) for r in rows],
                         [(0.0, 4.0, "pick cup", "pick"), (4.0, 9.5, "place cup", "place")])
        self.assertEqual([r[0] for r in (await self.ask("vid_b"))["rows"]], ["vid_b"])
        # A comment at the end of the query does not swallow the video filter.
        got = await self.ask("vid_b", QUERY + " -- every subtask")
        self.assertEqual(len(got["rows"]), 1)
        # WITH works, and the tables cannot be written or left.
        got = await self.ask("vid_a", "WITH x AS (SELECT video_id FROM videos) SELECT * FROM x")
        self.assertEqual(got["rows"], [["vid_a"]])

    async def test_what_cannot_run(self):
        for video, query, said in (
                ("vid_a", "SELECT start_s FROM subtasks", "must return a video_id column"),
                ("vid_a", "SELECT * FROM nowhere", "query failed"),
                ("vid_a", "SELECT video_id FROM read_csv('/etc/passwd') t(video_id)", "query failed"),
                ("vid_a", "SELECT video_id FROM videos) AS q; DELETE FROM videos; SELECT * FROM (SELECT 1", "query failed"),
                ("vid_loose", QUERY, "in a collection"),
                ("vid'x", QUERY, "cannot be used")):
            with self.assertRaises(ItemError) as ctx:
                await self.ask(video, query)
            self.assertEqual(ctx.exception.kind, "rejected", query)
            self.assertIn(said, str(ctx.exception), query)
        with self.assertRaises(FileNotFoundError):
            await self.ask("vid_gone")
        import duckdb
        con = duckdb.connect(self.db, read_only=True)
        self.assertEqual(con.execute("SELECT count(*) FROM videos").fetchall(), [(2,)])
        con.close()

    async def test_no_tables(self):
        async def none(collection):
            raise tables.TablesError("no_tables", "this collection has no tables yet")
        with mock.patch.object(server_tables, "_path", none):
            with self.assertRaises(ItemError) as ctx:
                await self.ask("vid_a")
        self.assertIn("has no tables to query", str(ctx.exception))


class RunTest(unittest.IsolatedAsyncioTestCase):
    def services(self, result, duration=30.0, table=True) -> Services:
        self.rows = MemoryRows()
        self.prompts: list[str] = []
        self.frames_asked: list[tuple] = []
        self.queries: list[tuple] = []

        async def source(video_id, layer):
            raise AssertionError("a table source reads no layer")

        async def video(video_id) -> dict[str, Any]:
            return {"duration": duration, "filename": "a.mp4"}

        async def frames(video_id, start, end, fps, max_side, n):
            self.frames_asked.append((start, end))
            return ["f"]

        async def model(model_id, text, frame_list, schema, options) -> ModelAnswer:
            self.prompts.append(text)
            out = {k: (True if v.get("type") == "boolean" else "ok") for k, v in schema.get("properties", {}).items()}
            return ModelAnswer(out, 0.01)

        async def publish(video_id, layer, rows, src):
            pass

        async def ask(video_id, query):
            self.queries.append((video_id, query))
            if isinstance(result, Exception):
                raise result
            return result
        return Services(rows=self.rows, source=source, frames=frames, model=model, publish=publish, video=video,
                        table=ask if table else None)

    async def test_a_step_runs_on_the_querys_rows(self):
        spec = {"executor": "manifest", "manifest": with_source(table_block(extra="    fill_end: true\n")),
                "calls_per_video": 4}
        first = load_manifest(spec["manifest"]).steps[0].id
        out = (await ManifestExecutor(self.services(RowsTest.RESULT)).run(spec, "v1", 1)).output
        self.assertEqual((out["rows"], out["steps"][first]["ok"]), (4, 4))
        self.assertEqual(self.queries, [("v1", QUERY)])
        self.assertTrue(any("pick cup" in p for p in self.prompts))
        self.assertIn((10.0, 32.0), self.frames_asked)                   # the moment was given the video's end (30), then the step's 2 s either side
        probe = await ManifestExecutor(self.services(RowsTest.RESULT)).probe(spec, "v1", first)
        self.assertEqual(probe["source_rows"], 4)

    async def test_a_query_that_cannot_run_fails_the_video_and_calls_no_model(self):
        spec = {"executor": "manifest", "manifest": with_source(table_block())}
        with self.assertRaises(ItemError) as ctx:
            await ManifestExecutor(self.services(ItemError("rejected", "the table source's query failed: x"))).run(spec, "v1", 1)
        self.assertEqual((ctx.exception.kind, self.prompts), ("rejected", []))
        with self.assertRaises(ItemError) as ctx:
            await ManifestExecutor(self.services(RowsTest.RESULT, table=False)).run(spec, "v1", 1)
        self.assertEqual(ctx.exception.kind, "unavailable")


try:
    from tests.test_jobs_api import ApiCase
except Exception:  # noqa: BLE001
    ApiCase = None

if ApiCase is not None:
    class StartCheckTest(ApiCase):
        async def test_starting_a_run_checks_the_query_on_the_first_video(self):
            fs = with_source(table_block())
            saved = await self.http.post("/recipes", json={"name": "from-table", "spec": {"executor": "manifest", "manifest": fs}})
            self.assertEqual(saved.status_code, 201, saved.text)
            self.assertEqual(saved.json()["spec"]["source"], {"table": {"query": QUERY}})
            body = {"recipe": "from-table", "items": ["vid_b", "vid_a"], "budget_usd": 1}
            bad = mock.AsyncMock(side_effect=ItemError("rejected", "the table source's query failed: no table subtasks"))
            with mock.patch.object(manifest_services, "table_query", bad):
                res = await self.http.post("/runs", json=body)
            self.assertEqual(res.status_code, 400, res.text)
            self.assertIn("no table subtasks (checked on vid_b)", res.text)
            self.assertEqual(bad.await_args.args[2:4], ("vid_b", QUERY))
            self.assertEqual((await self.http.get("/runs")).json()["data"], [])       # nothing was started
            good = mock.AsyncMock(return_value={"columns": ["video_id"], "rows": []})
            from ambient.server.routes import jobs as jobs_routes
            with mock.patch.object(manifest_services, "table_query", good), \
                    mock.patch.object(jobs_routes.pricing, "is_priced", lambda m: True):
                res = await self.http.post("/runs", json=body)
            self.assertEqual(res.status_code, 201, res.text)
            await self.http.post(f"/runs/{res.json()['id']}/cancel")


if __name__ == "__main__":
    unittest.main()
