"""PostgreSQL-backed persistence for sessions, events, and managed-agents metadata.

Async via an asyncpg connection pool so multiple uvicorn workers / replicas share
one durable store. Payloads are kept as JSONB; the store stays schema-light and
serializes whole records, mirroring the original SQLite design.

Tables:
  sessions(id, status, payload_json, messages, ...)  -- `messages` is the runner's
      conversation context, persisted so any worker can rehydrate a session. Inline
      media is stored as files and referenced from here (ambient.session_media).
  events(seq BIGSERIAL, ...)                          -- append-only event log.
  agents / environments / files                       -- managed-agents metadata
      that used to live in in-memory app.state dicts.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

import asyncpg

from ambient.config import settings
from ambient.session_media import SessionMedia


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    payload_json JSONB NOT NULL,
    messages JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    seq BIGSERIAL PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL,
    type TEXT NOT NULL,
    payload_json JSONB NOT NULL,
    ts TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS events_session_seq_idx ON events(session_id, seq);

-- Run boundaries only (each turn's user.message + run.started). A run persists one
-- event per streamed LLM chunk, so a session's log is tens of thousands of rows;
-- this tiny partial index lets the SSE endpoint find the latest run's start without
-- scanning it (see latest_run_start_seq). The predicate must match that query's.
CREATE INDEX IF NOT EXISTS events_session_run_boundary_idx
    ON events(session_id, seq) WHERE type IN ('user.message', 'run.started');

CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    payload_json JSONB NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS environments (
    id TEXT PRIMARY KEY,
    payload_json JSONB NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY,
    payload_json JSONB NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- One row per search and per question (see ambient/server/usage_log.py).
CREATE TABLE IF NOT EXISTS usage_events (
    id TEXT PRIMARY KEY,
    ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    user_id TEXT,
    source TEXT NOT NULL,
    collection_id TEXT,
    session_id TEXT,
    mode TEXT NOT NULL,
    query TEXT,
    result_count INTEGER,
    result_ids JSONB,
    latency_ms INTEGER,
    input_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    cache_hit BOOLEAN,
    status TEXT NOT NULL
);

-- Tool calls made by an agent over MCP (mode = 'tool'): which tool, with which
-- access token, and the arguments and a summary of what came back.
ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS tool TEXT;
ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS token_id TEXT;
ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS detail JSONB;

CREATE INDEX IF NOT EXISTS usage_events_ts_idx ON usage_events(ts);
CREATE INDEX IF NOT EXISTS usage_events_session_ts_idx ON usage_events(session_id, ts);
CREATE INDEX IF NOT EXISTS usage_events_user_ts_idx ON usage_events(user_id, ts);

CREATE OR REPLACE VIEW usage_top_collections AS
    SELECT collection_id, count(*) AS events,
           count(*) FILTER (WHERE mode = 'search') AS searches,
           count(*) FILTER (WHERE mode <> 'search') AS questions,
           count(DISTINCT user_id) AS users, sum(cost_usd) AS cost_usd, max(ts) AS last_used
    FROM usage_events WHERE collection_id IS NOT NULL
    GROUP BY collection_id ORDER BY events DESC;

CREATE OR REPLACE VIEW usage_top_queries AS
    SELECT lower(btrim(query)) AS query, mode, count(*) AS times,
           count(DISTINCT user_id) AS users, avg(result_count) AS avg_results, max(ts) AS last_asked
    FROM usage_events WHERE query IS NOT NULL AND btrim(query) <> ''
    GROUP BY 1, 2 ORDER BY times DESC;

CREATE OR REPLACE VIEW usage_zero_result_searches AS
    SELECT lower(btrim(query)) AS query, collection_id, count(*) AS times, max(ts) AS last_asked
    FROM usage_events WHERE mode = 'search' AND status = 'ok' AND result_count = 0
    GROUP BY 1, 2 ORDER BY times DESC;

-- One row per MCP session: read its calls in order with
--   SELECT * FROM usage_events WHERE session_id = '<id>' AND mode = 'tool' ORDER BY ts;
CREATE OR REPLACE VIEW usage_mcp_sessions AS
    SELECT session_id, max(user_id) AS user_id, max(token_id) AS token_id,
           count(*) AS calls, count(*) FILTER (WHERE status <> 'ok') AS failed,
           min(ts) AS started, max(ts) AS ended, array_agg(tool ORDER BY ts) AS tools
    FROM usage_events WHERE mode = 'tool' AND session_id IS NOT NULL
    GROUP BY session_id ORDER BY started DESC;
"""


class Store:
    def __init__(self, dsn: Optional[str] = None) -> None:
        self.dsn = dsn or settings.database_url
        self._pool: Optional[asyncpg.Pool] = None
        self.media = SessionMedia()

    async def connect(self) -> None:
        # command_timeout bounds every statement: a connection that dies mid-query
        # (seen under heavy host load) raises instead of hanging the run forever.
        self._pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=10, command_timeout=60)
        # One worker at a time: several starting together would race on the DDL.
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(7426001)")
            await conn.execute(SCHEMA)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def ping(self) -> None:
        await self._pool.fetchval("SELECT 1")

    # --- usage log --------------------------------------------------------
    async def add_usage_event(self, row: dict[str, Any]) -> None:
        cols = ("id", "user_id", "source", "collection_id", "session_id", "mode", "query", "result_count",
                "result_ids", "latency_ms", "input_tokens", "output_tokens", "cost_usd", "cache_hit", "status",
                "tool", "token_id", "detail")
        as_json = ("result_ids", "detail")
        values = [json.dumps(row.get(c)) if c in as_json and row.get(c) is not None else row.get(c)
                  for c in cols]
        values[cols.index("input_tokens")] = values[cols.index("input_tokens")] or 0
        values[cols.index("output_tokens")] = values[cols.index("output_tokens")] or 0
        values[cols.index("cost_usd")] = values[cols.index("cost_usd")] or 0.0
        marks = ", ".join(f"${i + 1}::jsonb" if c in as_json else f"${i + 1}" for i, c in enumerate(cols))
        await self._pool.execute(f"INSERT INTO usage_events ({', '.join(cols)}) VALUES ({marks})", *values)

    async def list_usage_events(self, limit: int = 100, session_id: Optional[str] = None,
                                source: Optional[str] = None) -> list[dict[str, Any]]:
        """Newest first; one session's events come oldest first, as they happened."""
        where, args = [], []
        for col, value in (("session_id", session_id), ("source", source)):
            if value:
                args.append(value)
                where.append(f"{col} = ${len(args)}")
        args.append(limit)
        rows = await self._pool.fetch(
            "SELECT * FROM usage_events" + (f" WHERE {' AND '.join(where)}" if where else "")
            + f" ORDER BY ts {'ASC' if session_id else 'DESC'} LIMIT ${len(args)}", *args)
        out = []
        for r in rows:
            d = dict(r)
            for c in ("result_ids", "detail"):
                if isinstance(d.get(c), str):
                    d[c] = json.loads(d[c])
            out.append(d)
        return out

    # --- sessions ---------------------------------------------------------

    async def create_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_id = payload.get("session_id") or _new_id("ses")
        now = _now()
        record = dict(payload)
        record.setdefault("session_id", session_id)
        record.setdefault("created_at", now)
        record["updated_at"] = now
        record.setdefault("status", "created")

        await self._pool.execute(
            "INSERT INTO sessions(id, status, payload_json, created_at, updated_at) "
            "VALUES ($1, $2, $3, $4, $5)",
            session_id, record["status"], json.dumps(record), record["created_at"], record["updated_at"],
        )
        return record

    async def get_session(self, session_id: str) -> Optional[dict[str, Any]]:
        row = await self._pool.fetchrow(
            "SELECT payload_json FROM sessions WHERE id = $1", session_id
        )
        return json.loads(row["payload_json"]) if row else None

    async def list_sessions_with_idle_sandbox(self, idle_cutoff: Optional[str], hard_cutoff: Optional[str],
                                              limit: int = 200) -> list[dict[str, Any]]:
        """Sessions that still hold an e2b sandbox, are not running, and were last
        touched before ``idle_cutoff`` or whose sandbox was started before
        ``hard_cutoff`` (for the reaper). A sandbox with no recorded start time
        counts from the session's creation. Cutoffs are ISO-8601 UTC strings;
        None skips that test."""
        rows = await self._pool.fetch(
            "SELECT payload_json FROM sessions "
            "WHERE payload_json->'sandbox'->>'backend' = 'e2b' "
            "AND payload_json->'sandbox'->>'id' IS NOT NULL "
            "AND status <> 'running' "
            "AND (($1::text IS NOT NULL AND updated_at < $1) OR ($2::text IS NOT NULL AND COALESCE(payload_json->'sandbox'->>'started_at', created_at) < $2)) "
            "ORDER BY updated_at ASC LIMIT $3",
            idle_cutoff, hard_cutoff, limit,
        )
        return [json.loads(r["payload_json"]) for r in rows]

    async def update_session(self, session_id: str, mutator, touch: bool = True) -> dict[str, Any]:
        """Apply ``mutator`` to the record. ``touch=False`` keeps ``updated_at``,
        for bookkeeping that should not count as activity."""
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT payload_json FROM sessions WHERE id = $1 FOR UPDATE",
                    session_id,
                )
                if row is None:
                    raise KeyError(session_id)
                record = json.loads(row["payload_json"])
                record = mutator(record)
                if touch:
                    record["updated_at"] = _now()
                await conn.execute(
                    "UPDATE sessions SET status = $1, payload_json = $2, updated_at = $3 WHERE id = $4",
                    record["status"], json.dumps(record), record["updated_at"], session_id,
                )
                return record

    async def list_sessions(self, limit: int = 50, owner: Optional[str] = None) -> list[dict[str, Any]]:
        """Newest first. `owner`: only the sessions of that user (Studio's user id)."""
        rows = await self._pool.fetch(
            "SELECT payload_json FROM sessions WHERE ($2::text IS NULL OR payload_json->>'owner' = $2)"
            " ORDER BY created_at DESC LIMIT $1", limit, owner
        )
        return [json.loads(r["payload_json"]) for r in rows]

    async def delete_session(self, session_id: str) -> bool:
        result = await self._pool.execute("DELETE FROM sessions WHERE id = $1", session_id)
        # asyncpg returns e.g. "DELETE 1"
        deleted = result.rsplit(" ", 1)[-1] != "0"
        if deleted:
            await self.media.delete_session(session_id)
        return deleted

    # --- runner messages (rehydration state) ------------------------------

    async def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        row = await self._pool.fetchrow(
            "SELECT messages FROM sessions WHERE id = $1", session_id
        )
        if row is None or row["messages"] is None:
            return []
        return await self.media.hydrate(session_id, json.loads(row["messages"]))

    async def save_messages(self, session_id: str, messages: list[dict[str, Any]]) -> None:
        stored = await self.media.dehydrate(session_id, messages)
        await self._pool.execute(
            "UPDATE sessions SET messages = $1, updated_at = $2 WHERE id = $3",
            json.dumps(stored), _now(), session_id,
        )

    # --- events -----------------------------------------------------------

    async def append_event(
        self,
        session_id: str,
        type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        event_id = _new_id("evt")
        ts = _now()
        seq = await self._pool.fetchval(
            "INSERT INTO events(event_id, session_id, type, payload_json, ts) "
            "VALUES ($1, $2, $3, $4, $5) RETURNING seq",
            event_id, session_id, type, json.dumps(payload), ts,
        )
        return {
            "event_id": event_id,
            "seq": seq,
            "session_id": session_id,
            "type": type,
            "payload": payload,
            "ts": ts,
        }

    async def latest_run_start_seq(self, session_id: str) -> int:
        """Seq of the session's newest run boundary (`user.message` / `run.started`),
        or 0 if it has none. Served by events_session_run_boundary_idx, so it stays
        cheap no matter how many chunk events the session's runs have logged."""
        seq = await self._pool.fetchval(
            "SELECT seq FROM events WHERE session_id = $1 "
            "AND type IN ('user.message', 'run.started') ORDER BY seq DESC LIMIT 1",
            session_id,
        )
        return int(seq or 0)

    async def list_events(
        self,
        session_id: str,
        after_seq: int = 0,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(
            "SELECT event_id, seq, type, payload_json, ts FROM events "
            "WHERE session_id = $1 AND seq > $2 ORDER BY seq ASC LIMIT $3",
            session_id, after_seq, limit,
        )
        return [
            {
                "event_id": r["event_id"],
                "seq": r["seq"],
                "type": r["type"],
                "payload": json.loads(r["payload_json"]),
                "ts": r["ts"],
            }
            for r in rows
        ]

    # --- managed-agents metadata (agents / environments / files) ----------

    async def _put_record(self, table: str, record: dict[str, Any]) -> dict[str, Any]:
        await self._pool.execute(
            f"INSERT INTO {table}(id, payload_json, created_at, updated_at) "
            "VALUES ($1, $2, $3, $4) "
            "ON CONFLICT (id) DO UPDATE SET payload_json = EXCLUDED.payload_json, "
            "updated_at = EXCLUDED.updated_at",
            record["id"], json.dumps(record),
            record.get("created_at") or _now(), record.get("updated_at") or _now(),
        )
        return record

    async def _get_record(self, table: str, record_id: str) -> Optional[dict[str, Any]]:
        row = await self._pool.fetchrow(
            f"SELECT payload_json FROM {table} WHERE id = $1", record_id
        )
        return json.loads(row["payload_json"]) if row else None

    async def _list_records(self, table: str, limit: int = 1000) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(
            f"SELECT payload_json FROM {table} ORDER BY created_at DESC LIMIT $1", limit
        )
        return [json.loads(r["payload_json"]) for r in rows]

    async def put_agent(self, record: dict[str, Any]) -> dict[str, Any]:
        return await self._put_record("agents", record)

    async def get_agent(self, agent_id: str) -> Optional[dict[str, Any]]:
        return await self._get_record("agents", agent_id)

    async def list_agents(self, limit: int = 1000) -> list[dict[str, Any]]:
        return await self._list_records("agents", limit)

    async def put_environment(self, record: dict[str, Any]) -> dict[str, Any]:
        return await self._put_record("environments", record)

    async def get_environment(self, environment_id: str) -> Optional[dict[str, Any]]:
        return await self._get_record("environments", environment_id)

    async def put_file(self, record: dict[str, Any]) -> dict[str, Any]:
        # File records key on the video id (== Files API file id).
        rec = dict(record)
        rec.setdefault("id", record.get("video_id"))
        rec.setdefault("created_at", record.get("created_at") or _now())
        rec.setdefault("updated_at", _now())
        return await self._put_record("files", rec)

    async def get_file(self, file_id: str | None) -> Optional[dict[str, Any]]:
        return await self._get_record("files", file_id)

    async def collections_of(self, file_ids: list[str]) -> dict[str, Optional[str]]:
        """file id -> its collection id, for the ids that exist, in one query."""
        if not file_ids:
            return {}
        rows = await self._pool.fetch(
            "SELECT id, payload_json->>'collection_id' AS collection_id FROM files WHERE id = ANY($1::text[])",
            list(dict.fromkeys(file_ids)))
        return {r["id"]: r["collection_id"] for r in rows}

    async def update_file(self, file_id: str, mutator) -> dict[str, Any]:
        """Read-modify-write a file record under a row lock.

        `put_file` overwrites the whole payload, so concurrent status updates
        (upload handler, ingest consumer, sweeper) must serialize through here.
        Mirrors `update_session`. Raises KeyError if the file is gone.
        """
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT payload_json FROM files WHERE id = $1 FOR UPDATE", file_id
                )
                if row is None:
                    raise KeyError(file_id)
                record = json.loads(row["payload_json"])
                record = mutator(record)
                record["updated_at"] = _now()
                await conn.execute(
                    "UPDATE files SET payload_json = $1, updated_at = $2 WHERE id = $3",
                    json.dumps(record), record["updated_at"], file_id,
                )
                return record

    async def list_stale_ingest_files(
        self, cutoff: str, limit: int = 100, key: str = "description_status"
    ) -> list[dict[str, Any]]:
        """Files stuck in pending/processing past `cutoff` (for the sweeper).
        ``key`` picks the job: ``description_status`` or ``index_status``.

        `updated_at` is an ISO-8601 UTC string (always 'Z', fixed width via
        `_now()`), so lexical comparison is chronological.
        """
        rows = await self._pool.fetch(
            "SELECT payload_json FROM files "
            "WHERE payload_json->>$3 IN ('pending', 'processing') "
            "AND updated_at < $1 ORDER BY updated_at ASC LIMIT $2",
            cutoff, limit, key if key in ("description_status", "index_status") else "description_status",
        )
        return [json.loads(r["payload_json"]) for r in rows]

    async def list_files(self, limit: int = 1000) -> list[dict[str, Any]]:
        return await self._list_records("files", limit)

    async def find_files(self, *, limit: int = 1000, **equals: Any) -> list[dict[str, Any]]:
        """Files whose payload has each given top-level key equal to the value
        (compared as text), newest first. e.g. find_files(collection_id="default")."""
        where, args = [], []
        for key, value in equals.items():
            if value is None:
                continue
            args.append(str(value))
            where.append(f"payload_json->>'{key}' = ${len(args)}")
        args.append(limit)
        sql = (f"SELECT payload_json FROM files {'WHERE ' + ' AND '.join(where) if where else ''} "
               f"ORDER BY created_at DESC LIMIT ${len(args)}")
        return [json.loads(r["payload_json"]) for r in await self._pool.fetch(sql, *args)]

    async def count_files_by_status(self, key: str, value: str) -> dict[str, int]:
        """{index_status: count} over files whose payload `key` equals `value`."""
        rows = await self._pool.fetch(
            f"SELECT coalesce(payload_json->>'index_status', 'none') AS s, count(*) AS n FROM files "
            f"WHERE payload_json->>'{key}' = $1 GROUP BY 1", value)
        return {r["s"]: int(r["n"]) for r in rows}

    async def count_segmenter_fallbacks(self, collection_id: str) -> int:
        """Indexed videos of a collection whose segmenter failed, so they were
        split into fixed windows instead."""
        return int(await self._pool.fetchval(
            "SELECT count(*) FROM files WHERE payload_json->>'collection_id' = $1"
            " AND payload_json->>'index_status' = 'ready'"
            " AND coalesce(payload_json->>'index_segmenter_fallback', '') <> ''", collection_id) or 0)

    async def delete_file(self, file_id: str) -> Optional[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT payload_json FROM files WHERE id = $1 FOR UPDATE", file_id
                )
                if row is None:
                    return None
                await conn.execute("DELETE FROM files WHERE id = $1", file_id)
                return json.loads(row["payload_json"])
