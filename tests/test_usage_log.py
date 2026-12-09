"""The usage log: one row per search and per question.

Fakes for the unit tests; the table and its views run against a real Postgres
when one is reachable (skipped otherwise).
"""
from __future__ import annotations

import os
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

from ambient.config import settings
from ambient.server import usage_log


class Rows:
    def __init__(self, fail=False):
        self.rows, self.fail = [], fail

    async def add_usage_event(self, row):
        if self.fail:
            raise RuntimeError("db down")
        self.rows.append(row)


class CallerTests(unittest.TestCase):
    def test_headers_win_over_the_session(self):
        req = SimpleNamespace(headers={"x-ambient-user": "u1", "x-ambient-source": "MCP"})
        self.assertEqual(usage_log.caller(req, {"metadata": {"user_id": "u2", "source": "studio"}}), ("u1", "mcp"))

    def test_the_session_says_who_when_the_request_does_not(self):
        req = SimpleNamespace(headers={})
        self.assertEqual(usage_log.caller(req, {"metadata": {"actor_id": "a", "user_id": "u", "source": "studio"}}),
                         ("a", "studio"))
        self.assertEqual(usage_log.caller(req, {"metadata": {"user_id": "u"}}), ("u", "api"))

    def test_an_unknown_source_is_api_and_nobody_is_anonymous(self):
        self.assertEqual(usage_log.caller(SimpleNamespace(headers={"x-ambient-source": "evil"})), (None, "api"))

    def test_modes(self):
        self.assertEqual(usage_log.run_mode("agent", False), "deep")
        self.assertEqual(usage_log.run_mode("agent", True), "deep")
        self.assertEqual(usage_log.run_mode("fast", False), "ask_video")
        self.assertEqual(usage_log.run_mode("fast", True), "ask_collection")


class RecordTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_search_row(self):
        store = Rows()
        await usage_log.record(store, mode="search", query="red car", caller=("u1", "studio"),
                               collection_id="col_1", result_ids=["a", "b"], latency_ms=12.7, cost_usd=0.002)
        (row,) = store.rows
        self.assertEqual({k: row[k] for k in ("user_id", "source", "collection_id", "mode", "query", "result_count",
                                              "result_ids", "latency_ms", "cost_usd", "status")},
                         {"user_id": "u1", "source": "studio", "collection_id": "col_1", "mode": "search",
                          "query": "red car", "result_count": 2, "result_ids": ["a", "b"], "latency_ms": 12,
                          "cost_usd": 0.002, "status": "ok"})

    async def test_no_results_is_zero_and_a_failed_search_has_no_count(self):
        store = Rows()
        await usage_log.record(store, mode="search", query="q", result_ids=[])
        await usage_log.record(store, mode="search", query="q", status="error")
        self.assertEqual([r["result_count"] for r in store.rows], [0, None])

    async def test_a_failed_write_does_not_raise(self):
        with self.assertLogs("ambient.server.usage_log", "ERROR"):
            await usage_log.record(Rows(fail=True), mode="search", query="q")

    async def test_switches(self):
        store = Rows()
        with mock.patch.object(settings, "usage_log", False):
            await usage_log.record(store, mode="search", query="q")
        self.assertEqual(store.rows, [])
        with mock.patch.object(settings, "usage_log_queries", False):
            await usage_log.record(store, mode="search", query="secret")
        self.assertIsNone(store.rows[0]["query"])

    async def test_a_store_without_the_table_is_fine(self):
        await usage_log.record(object(), mode="search", query="q")

    async def test_a_run_logs_its_own_share_of_the_sessions_totals(self):
        usage = {"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 0, "cost": 0.5}
        mark = usage_log.RunMark(usage, "what happens?")
        usage.update(input_tokens=1700, output_tokens=150, cache_read_input_tokens=300, cost=0.75)
        d = mark.delta(usage)
        self.assertEqual((d["input_tokens"], d["output_tokens"], d["cost_usd"], d["cache_hit"]), (700, 50, 0.25, True))
        self.assertGreaterEqual(d["latency_ms"], 0)


class ToolCallTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_tool_call_row(self):
        rows = Rows()
        ok = await usage_log.record_tool(rows, tool="search_moments", user_id="u1", token_id="tok_1",
                                         session_id="mcp_1", arguments={"query": "red car"},
                                         result={"count": 2, "ids": ["a", "b"]}, latency_ms=12.7)
        self.assertTrue(ok)
        row = rows.rows[0]
        self.assertEqual((row["mode"], row["source"], row["tool"], row["token_id"], row["session_id"]),
                         ("tool", "mcp", "search_moments", "tok_1", "mcp_1"))
        self.assertEqual(row["detail"], {"arguments": {"query": "red car"}, "result": {"count": 2, "ids": ["a", "b"]}})
        self.assertEqual(row["latency_ms"], 12)
        self.assertIsNone(row.get("query"))

    async def test_large_or_odd_detail_is_dropped_not_stored(self):
        rows = Rows()
        await usage_log.record_tool(rows, tool="t", arguments={"q": "x" * 20000}, result={"n": object()})
        self.assertEqual(rows.rows[0]["detail"]["arguments"], {"dropped": "20009 bytes"})
        self.assertEqual(rows.rows[0]["detail"]["result"], {"dropped": "not JSON"})

    async def test_arguments_follow_the_query_switch_and_failures_do_not_raise(self):
        rows = Rows()
        with mock.patch.object(settings, "usage_log_queries", False):
            await usage_log.record_tool(rows, tool="t", arguments={"query": "secret"}, result={"count": 0})
        self.assertEqual(rows.rows[0]["detail"], {"result": {"count": 0}})
        self.assertFalse(await usage_log.record_tool(Rows(fail=True), tool="t"))
        with mock.patch.object(settings, "usage_log", False):
            self.assertFalse(await usage_log.record_tool(rows, tool="t"))


class RunnerLogTests(unittest.IsolatedAsyncioTestCase):
    async def test_finishing_a_run_writes_one_row(self):
        from ambient.server.runner import SessionRunner
        from ambient.server.sandbox import SandboxLimits

        class Store(Rows):
            async def save_messages(self, *_a): ...
            async def update_session(self, *_a, **_k): return {}
            async def append_event(self, *_a, **_k): return {"event_id": "e", "seq": 1, "ts": "t"}

        class Broker:
            async def release(self, *_a): ...
            async def publish(self, *_a, **_k): ...

        store = Store()
        r = SessionRunner(session_id="ses_a", video_id=None, collection_id="col_1", model="m", max_turns_per_run=5,
                          backend="inprocess", limits=SandboxLimits(), store=store, broker=Broker(), mode="fast")
        r.run_caller = ("u1", "mcp")
        r._run_mark = usage_log.RunMark(r.usage, "who wins?")
        r.usage["input_tokens"] += 40
        r._run_finished = False
        with mock.patch.object(r, "_emit", mock.AsyncMock()), mock.patch.object(r, "_persist_usage", mock.AsyncMock()), \
                mock.patch.object(r, "_set_status", mock.AsyncMock()):
            await r._finish_run({"run_id": "run_1", "stop_reason": "end_turn", "answer": "x"})
            await r._finish_run({"run_id": "run_1", "stop_reason": "end_turn", "answer": "x"})   # no second row
        (row,) = store.rows
        self.assertEqual((row["mode"], row["query"], row["user_id"], row["source"], row["collection_id"],
                          row["session_id"], row["input_tokens"], row["status"]),
                         ("ask_collection", "who wins?", "u1", "mcp", "col_1", "ses_a", 40, "end_turn"))


PG = os.environ.get("TEST_DATABASE_URL") or settings.database_url


class TableAndViewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        try:
            import asyncpg
            self.admin = await asyncpg.connect(PG, timeout=2)
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"no Postgres: {exc}")
        self.db = f"usage_{uuid.uuid4().hex[:8]}"
        await self.admin.execute(f'CREATE DATABASE "{self.db}"')
        from ambient.server.store import Store
        self.store = Store(PG.rsplit("/", 1)[0] + "/" + self.db)
        await self.store.connect()

    async def asyncTearDown(self):
        if getattr(self, "store", None):
            await self.store.close()
            await self.admin.execute(f'DROP DATABASE "{self.db}"')
        if getattr(self, "admin", None):
            await self.admin.close()

    async def test_rows_land_and_the_views_summarise_them(self):
        s = self.store
        await usage_log.record(s, mode="search", query="Red Car ", caller=("u1", "studio"), collection_id="col_a",
                               result_ids=["m1"])
        await usage_log.record(s, mode="search", query="red car", caller=("u2", "api"), collection_id="col_a",
                               result_ids=[])
        await usage_log.record(s, mode="deep", query="why?", caller=(None, "mcp"), collection_id="col_b",
                               session_id="ses_1", input_tokens=10, cost_usd=0.5, status="end_turn")
        rows = await s.list_usage_events()
        self.assertEqual(len(rows), 3)
        self.assertEqual({r["source"] for r in rows}, {"studio", "api", "mcp"})
        pool = s._pool
        top = await pool.fetch("SELECT collection_id, events, searches, questions, users FROM usage_top_collections")
        self.assertEqual([tuple(r) for r in top], [("col_a", 2, 2, 0, 2), ("col_b", 1, 0, 1, 0)])
        q = await pool.fetchrow("SELECT query, times, users FROM usage_top_queries LIMIT 1")
        self.assertEqual(tuple(q), ("red car", 2, 2))
        zero = await pool.fetch("SELECT query, collection_id, times FROM usage_zero_result_searches")
        self.assertEqual([tuple(r) for r in zero], [("red car", "col_a", 1)])

    async def test_an_mcp_session_reads_back_in_order(self):
        s = self.store
        for tool, status in (("list_collections", "ok"), ("search_moments", "ok"), ("get_frames", "limited")):
            await usage_log.record_tool(s, tool=tool, user_id="u1", token_id="tok_1", session_id="mcp_a",
                                        arguments={"n": 1}, result={"count": 1}, status=status)
        await usage_log.record_tool(s, tool="search_moments", user_id="u2", token_id="tok_2", session_id="mcp_b")
        calls = await s.list_usage_events(session_id="mcp_a")
        self.assertEqual([c["tool"] for c in calls], ["list_collections", "search_moments", "get_frames"])
        self.assertEqual(calls[0]["detail"], {"arguments": {"n": 1}, "result": {"count": 1}})
        self.assertEqual(len(await s.list_usage_events(source="mcp")), 4)
        row = await s._pool.fetchrow("SELECT user_id, token_id, calls, failed, tools FROM usage_mcp_sessions "
                                     "WHERE session_id = 'mcp_a'")
        self.assertEqual(tuple(row), ("u1", "tok_1", 3, 1, ["list_collections", "search_moments", "get_frames"]))
        # Tool rows carry no query or collection, so they stay out of the other views.
        self.assertEqual(await s._pool.fetchval("SELECT count(*) FROM usage_top_queries"), 0)

    async def test_the_schema_applies_twice(self):
        from ambient.server.store import Store
        again = Store(self.store.dsn)
        await again.connect()
        await again.close()


if __name__ == "__main__":
    unittest.main()
