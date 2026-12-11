"""Postgres SegmentIndex: pgvector for vectors; BM25 via ParadeDB ``pg_search``
when the extension is available, else Postgres full-text ``ts_rank_cd`` (not
true BM25; logged at startup)."""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Optional, Sequence

import asyncpg

from ambient.index.store.base import bm25_text, check_meta_filter, query_terms
from ambient.index.types import Hit, SearchQuery, Segment, StoredSegment

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS index_collections (id TEXT PRIMARY KEY, name TEXT UNIQUE, payload JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS index_imports (id TEXT PRIMARY KEY, created_at TEXT, payload JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS segments (
  id BIGSERIAL PRIMARY KEY,
  video_id TEXT NOT NULL, collection_id TEXT, level SMALLINT NOT NULL,
  start_s REAL NOT NULL, end_s REAL NOT NULL,
  label TEXT, caption TEXT, transcript TEXT,
  meta JSONB NOT NULL DEFAULT '{}', extra JSONB NOT NULL DEFAULT '{}', bm25_text TEXT);
CREATE INDEX IF NOT EXISTS segments_scope_idx ON segments (collection_id, video_id, start_s);
CREATE INDEX IF NOT EXISTS segments_video_idx ON segments (video_id);
CREATE TABLE IF NOT EXISTS segment_embeddings (
  segment_id BIGINT NOT NULL REFERENCES segments(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, model TEXT NOT NULL, dims INT NOT NULL, emb vector NOT NULL,
  PRIMARY KEY (segment_id, kind, model));
"""
_FTS_INDEX = ("CREATE INDEX IF NOT EXISTS segments_fts_idx ON segments "
              "USING gin (to_tsvector('english', coalesce(bm25_text, '')))")
_BM25_INDEX = ("CREATE INDEX IF NOT EXISTS segments_bm25_idx ON segments "
               "USING bm25 (id, bm25_text) WITH (key_field = 'id')")


class PostgresSegmentIndex:
    backend = "postgres"

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.pool: Optional[asyncpg.Pool] = None
        self.bm25 = "fts"
        self._hnsw_done: set[tuple[str, str, int]] = set()

    async def connect(self) -> None:
        if self.pool is not None:
            return
        self.pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=8)
        async with self.pool.acquire() as c:
            await c.execute(_SCHEMA)
            has = await c.fetchval("SELECT 1 FROM pg_available_extensions WHERE name = 'pg_search'")
            if has:
                try:
                    await c.execute("CREATE EXTENSION IF NOT EXISTS pg_search")
                    await c.execute(_BM25_INDEX)
                    self.bm25 = "pg_search"
                except Exception as exc:  # noqa: BLE001
                    log.warning("pg_search present but unusable (%s); using full-text ranking", exc)
            if self.bm25 == "fts":
                await c.execute(_FTS_INDEX)
                log.warning("index: pg_search not installed; Postgres keyword search uses ts_rank_cd, "
                            "not BM25 (use the paradedb image or INDEX_BACKEND=sqlite for real BM25)")

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

    async def ping(self) -> None:
        await self.pool.fetchval("SELECT 1")

    # ---------------------------------------------------------------- records
    async def _put(self, table: str, rec: dict, col: str, val: Any) -> dict:
        await self.pool.execute(
            f"INSERT INTO {table} (id, {col}, payload) VALUES ($1, $2, $3::jsonb) "
            f"ON CONFLICT (id) DO UPDATE SET {col} = EXCLUDED.{col}, payload = EXCLUDED.payload",
            rec["id"], val, json.dumps(rec))
        return rec

    async def put_collection(self, rec: dict) -> dict:
        return await self._put("index_collections", rec, "name", rec.get("name"))

    async def get_collection(self, id_or_name: str) -> Optional[dict]:
        row = await self.pool.fetchrow("SELECT payload FROM index_collections WHERE id = $1 OR name = $1", id_or_name)
        return json.loads(row["payload"]) if row else None

    async def list_collections(self) -> list[dict]:
        return [json.loads(r["payload"]) for r in
                await self.pool.fetch("SELECT payload FROM index_collections ORDER BY name")]

    async def delete_collection(self, collection_id: str, move_segments_to: Optional[str] = None) -> None:
        async with self.pool.acquire() as c, c.transaction():
            if move_segments_to:
                await c.execute("UPDATE segments SET collection_id = $2 WHERE collection_id = $1",
                                collection_id, move_segments_to)
            else:
                await c.execute("DELETE FROM segments WHERE collection_id = $1", collection_id)
            await c.execute("DELETE FROM index_collections WHERE id = $1", collection_id)

    async def put_import(self, rec: dict) -> dict:
        return await self._put("index_imports", rec, "created_at", rec.get("created_at"))

    async def get_import(self, import_id: str) -> Optional[dict]:
        row = await self.pool.fetchrow("SELECT payload FROM index_imports WHERE id = $1", import_id)
        return json.loads(row["payload"]) if row else None

    async def list_imports(self, limit: int = 100) -> list[dict]:
        return [json.loads(r["payload"]) for r in await self.pool.fetch(
            "SELECT payload FROM index_imports ORDER BY created_at DESC LIMIT $1", limit)]

    # --------------------------------------------------------------- segments
    async def replace_segments(self, video_id: str, collection_id: Optional[str],
                               segments: Sequence[Segment], meta: dict[str, Any]) -> list[int]:
        meta_json = json.dumps(meta or {})
        async with self.pool.acquire() as c, c.transaction():
            await c.execute("DELETE FROM segments WHERE video_id = $1", video_id)
            ids = []
            for s in segments:
                ids.append(await c.fetchval(
                    "INSERT INTO segments (video_id, collection_id, level, start_s, end_s, label, caption,"
                    " transcript, meta, extra, bm25_text) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10::jsonb,$11)"
                    " RETURNING id", video_id, collection_id, s.level, s.start, s.end, s.label, s.caption,
                    s.transcript, meta_json, json.dumps(s.extra or {}), bm25_text(s)))
            return ids

    async def put_embeddings(self, segment_ids: Sequence[int], kind: str, model: str,
                             vectors: Sequence[Sequence[float]]) -> None:
        if not segment_ids:
            return
        dims = len(vectors[0])
        rows = [(sid, kind, model, len(v), _vec(v)) for sid, v in zip(segment_ids, vectors)]
        async with self.pool.acquire() as c:
            await c.executemany(
                "INSERT INTO segment_embeddings (segment_id, kind, model, dims, emb) VALUES ($1,$2,$3,$4,$5::vector)"
                " ON CONFLICT (segment_id, kind, model) DO UPDATE SET dims = EXCLUDED.dims, emb = EXCLUDED.emb", rows)
        await self._ensure_hnsw(kind, model, dims)

    async def _ensure_hnsw(self, kind: str, model: str, dims: int) -> None:
        key = (kind, model, dims)
        if key in self._hnsw_done or dims > 2000:  # pgvector HNSW limit for `vector`
            return
        name = "seg_emb_hnsw_" + hashlib.sha1(f"{kind}|{model}|{dims}".encode()).hexdigest()[:12]
        try:
            await self.pool.execute(
                f"CREATE INDEX IF NOT EXISTS {name} ON segment_embeddings USING hnsw "
                f"((emb::vector({dims})) vector_cosine_ops) WHERE model = '{_lit(model)}' AND kind = '{_lit(kind)}'")
        except Exception as exc:  # noqa: BLE001 - exact scan still works
            log.warning("could not create HNSW index for %s/%s: %s", model, kind, exc)
        self._hnsw_done.add(key)

    @staticmethod
    def _scope(q: SearchQuery, start: int, alias: str = "s") -> tuple[str, list]:
        where, args = [f"{alias}.level = ${start}"], [q.level]
        def add(sql: str, *vals):
            nonlocal where
            idx = [f"${start + len(args) + i}" for i in range(len(vals))]
            where.append(sql.format(*idx)); args.extend(vals)
        if q.collection_id:
            add(f"{alias}.collection_id = {{}}", q.collection_id)
        if q.video_ids:
            add(f"{alias}.video_id = ANY({{}}::text[])", list(q.video_ids))
        if q.time_range:
            add(f"{alias}.end_s > {{}} AND {alias}.start_s < {{}}", float(q.time_range[0]), float(q.time_range[1]))
        for k, v in check_meta_filter(q.meta_filter):
            add(f"({alias}.meta ->> '{k}') = {{}}", v)
        return " AND ".join(where), args

    async def search_bm25(self, q: SearchQuery, limit: int) -> list[Hit]:
        terms = query_terms(q.text)
        if not terms:
            return []
        if self.bm25 == "pg_search":
            where, args = self._scope(q, 3)
            sql = (f"SELECT s.id, paradedb.score(s.id) AS score FROM segments s WHERE s.bm25_text @@@ $1 "
                   f"AND {where} ORDER BY score DESC LIMIT $2")
            rows = await self.pool.fetch(sql, " OR ".join(terms), limit, *args)
        else:
            where, args = self._scope(q, 3)
            tsq = " | ".join(terms)
            sql = (f"SELECT s.id, ts_rank_cd(to_tsvector('english', coalesce(s.bm25_text,'')), "
                   f"to_tsquery('english', $1), 32) AS score FROM segments s "
                   f"WHERE to_tsvector('english', coalesce(s.bm25_text,'')) @@ to_tsquery('english', $1) "
                   f"AND {where} ORDER BY score DESC LIMIT $2")
            rows = await self.pool.fetch(sql, tsq, limit, *args)
        return [Hit(segment_id=r["id"], rank=i + 1, score=float(r["score"])) for i, r in enumerate(rows)]

    async def search_vector(self, q: SearchQuery, vector: Sequence[float], *, kind: str,
                            model: str, limit: int) -> list[Hit]:
        dims = len(vector)
        where, args = self._scope(q, 5)
        async with self.pool.acquire() as c, c.transaction():
            try:
                await c.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
            except Exception:  # noqa: BLE001 - pgvector < 0.8
                pass
            sql = (f"SELECT s.id, 1 - (e.emb::vector({dims}) <=> $1::vector({dims})) AS score "
                   f"FROM segment_embeddings e JOIN segments s ON s.id = e.segment_id "
                   f"WHERE e.model = $2 AND e.kind = $3 AND e.dims = $4 AND {where} "
                   f"ORDER BY e.emb::vector({dims}) <=> $1::vector({dims}) LIMIT ${5 + len(args)}")
            rows = await c.fetch(sql, _vec(vector), model, kind, dims, *args, limit)
        return [Hit(segment_id=r["id"], rank=i + 1, score=float(r["score"])) for i, r in enumerate(rows)]

    @staticmethod
    def _row(r) -> StoredSegment:
        return StoredSegment(id=r["id"], video_id=r["video_id"], collection_id=r["collection_id"],
                             level=r["level"], start=float(r["start_s"]), end=float(r["end_s"]),
                             label=r["label"], caption=r["caption"], transcript=r["transcript"],
                             meta=json.loads(r["meta"]) if isinstance(r["meta"], str) else dict(r["meta"] or {}),
                             extra=json.loads(r["extra"]) if isinstance(r["extra"], str) else dict(r["extra"] or {}))

    async def get_segments(self, segment_ids: Sequence[int]) -> list[StoredSegment]:
        ids = [int(i) for i in segment_ids]
        if not ids:
            return []
        rows = await self.pool.fetch("SELECT * FROM segments WHERE id = ANY($1::bigint[])", ids)
        by = {r["id"]: self._row(r) for r in rows}
        return [by[i] for i in ids if i in by]

    async def list_segments(self, video_id: str, *, level: Optional[int] = None,
                            start: Optional[float] = None, end: Optional[float] = None) -> list[StoredSegment]:
        where, args = ["video_id = $1"], [video_id]
        if level is not None:
            args.append(level); where.append(f"level = ${len(args)}")
        if start is not None:
            args.append(float(start)); where.append(f"end_s > ${len(args)}")
        if end is not None:
            args.append(float(end)); where.append(f"start_s < ${len(args)}")
        rows = await self.pool.fetch(f"SELECT * FROM segments WHERE {' AND '.join(where)} ORDER BY level, start_s", *args)
        return [self._row(r) for r in rows]

    async def list_videos(self, collection_id: Optional[str] = None) -> list[dict]:
        where, args = ("WHERE collection_id = $1", [collection_id]) if collection_id else ("", [])
        rows = await self.pool.fetch(
            f"SELECT video_id, collection_id, MAX(end_s) AS duration, COUNT(*) AS n, "
            f"(array_agg(meta))[1] AS meta FROM segments {where} GROUP BY video_id, collection_id ORDER BY video_id",
            *args)
        return [{"video_id": r["video_id"], "collection_id": r["collection_id"], "duration_s": float(r["duration"]),
                 "segments": r["n"], "metadata": json.loads(r["meta"]) if isinstance(r["meta"], str) else dict(r["meta"] or {})}
                for r in rows]

    async def delete_video(self, video_id: str) -> None:
        await self.pool.execute("DELETE FROM segments WHERE video_id = $1", video_id)

    async def set_video_meta(self, video_id: str, meta: dict) -> None:
        await self.pool.execute("UPDATE segments SET meta = $2::jsonb WHERE video_id = $1", video_id,
                                json.dumps(meta or {}))

    async def embedding_models(self, collection_id: Optional[str] = None,
                               video_ids: Optional[Sequence[str]] = None) -> list[str]:
        where, args = ["TRUE"], []
        if collection_id:
            args.append(collection_id); where.append(f"s.collection_id = ${len(args)}")
        if video_ids:
            args.append(list(video_ids)); where.append(f"s.video_id = ANY(${len(args)}::text[])")
        rows = await self.pool.fetch(
            f"SELECT DISTINCT e.model FROM segment_embeddings e JOIN segments s ON s.id = e.segment_id "
            f"WHERE {' AND '.join(where)}", *args)
        return [r["model"] for r in rows]


def _vec(v: Sequence[float]) -> str:
    return "[" + ",".join(f"{float(x):.7g}" for x in v) + "]"


def _lit(s: str) -> str:
    return s.replace("'", "''")
