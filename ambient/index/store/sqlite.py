"""SQLite SegmentIndex: FTS5 (real BM25) + float32 vectors scored with numpy.

Used by local mode (``ambient-mcp --local``) and by the server when
``INDEX_BACKEND=sqlite`` (single host). Brute-force vector scoring is exact
and fast enough for hundreds of thousands of segments.
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from typing import Any, Optional, Sequence

import numpy as np

from ambient.index.store.base import (ANNOTATION_IN_SEGMENT, bm25_text, check_meta_filter, now,
                                      query_terms)
from ambient.index.types import Hit, SearchQuery, Segment, StoredSegment

_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS collections (id TEXT PRIMARY KEY, name TEXT UNIQUE, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS imports (id TEXT PRIMARY KEY, created_at TEXT, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS videos (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS segments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  video_id TEXT NOT NULL, collection_id TEXT, level INTEGER NOT NULL,
  start_s REAL NOT NULL, end_s REAL NOT NULL,
  label TEXT, caption TEXT, transcript TEXT,
  meta TEXT NOT NULL DEFAULT '{}', extra TEXT NOT NULL DEFAULT '{}', bm25_text TEXT);
CREATE INDEX IF NOT EXISTS segments_scope ON segments(collection_id, video_id, start_s);
CREATE VIRTUAL TABLE IF NOT EXISTS segments_fts USING fts5(bm25_text, tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS segment_embeddings (
  segment_id INTEGER NOT NULL, kind TEXT NOT NULL, model TEXT NOT NULL, dims INTEGER NOT NULL,
  emb BLOB NOT NULL, PRIMARY KEY (segment_id, kind, model));
CREATE INDEX IF NOT EXISTS seg_emb_model ON segment_embeddings(model, kind);
CREATE TABLE IF NOT EXISTS annotations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  video_id TEXT NOT NULL, collection_id TEXT, layer TEXT NOT NULL,
  start_s REAL, end_s REAL, text TEXT NOT NULL DEFAULT '',
  data TEXT NOT NULL DEFAULT '{}', source TEXT NOT NULL DEFAULT '{}', created_at TEXT);
CREATE INDEX IF NOT EXISTS annotations_video ON annotations(video_id, layer, start_s);
CREATE INDEX IF NOT EXISTS annotations_collection ON annotations(collection_id, layer);
CREATE VIRTUAL TABLE IF NOT EXISTS annotations_fts USING fts5(text, tokenize='porter unicode61');
"""


class SqliteSegmentIndex:
    backend = "sqlite"

    def __init__(self, path: str) -> None:
        self.path = path
        self._db: Optional[sqlite3.Connection] = None
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        if self._db is not None:
            return
        if self.path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    async def ping(self) -> None:
        await self._run(lambda db: db.execute("SELECT 1").fetchone())

    async def _run(self, fn):
        async with self._lock:
            return await asyncio.to_thread(fn, self._db)

    # ---------------------------------------------------------------- records
    async def _put(self, table: str, rec: dict, extra_cols: dict | None = None) -> dict:
        cols = {"id": rec["id"], **(extra_cols or {}), "payload": json.dumps(rec)}
        def fn(db):
            db.execute(f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                       list(cols.values()))
            db.commit()
        await self._run(fn)
        return rec

    async def _get(self, table: str, where: str, args: list) -> Optional[dict]:
        def fn(db):
            row = db.execute(f"SELECT payload FROM {table} WHERE {where}", args).fetchone()
            return json.loads(row["payload"]) if row else None
        return await self._run(fn)

    async def put_collection(self, rec: dict) -> dict:
        return await self._put("collections", rec, {"name": rec.get("name")})

    async def get_collection(self, id_or_name: str) -> Optional[dict]:
        return await self._get("collections", "id = ? OR name = ?", [id_or_name, id_or_name])

    async def list_collections(self) -> list[dict]:
        return await self._run(lambda db: [json.loads(r["payload"]) for r in
                                           db.execute("SELECT payload FROM collections ORDER BY name")])

    async def delete_collection(self, collection_id: str, move_segments_to: Optional[str] = None) -> None:
        def fn(db):
            if move_segments_to:
                db.execute("UPDATE segments SET collection_id = ? WHERE collection_id = ?",
                           [move_segments_to, collection_id])
            else:
                ids = [r[0] for r in db.execute("SELECT id FROM segments WHERE collection_id = ?", [collection_id])]
                self._delete_segment_ids(db, ids)
            # Annotations stay with their videos, which move to the default
            # collection or are removed one by one by the caller.
            db.execute("UPDATE annotations SET collection_id = ? WHERE collection_id = ?",
                       [move_segments_to, collection_id])
            db.execute("DELETE FROM collections WHERE id = ?", [collection_id])
            db.commit()
        await self._run(fn)

    async def put_import(self, rec: dict) -> dict:
        return await self._put("imports", rec, {"created_at": rec.get("created_at") or now()})

    async def get_import(self, import_id: str) -> Optional[dict]:
        return await self._get("imports", "id = ?", [import_id])

    async def list_imports(self, limit: int = 100) -> list[dict]:
        return await self._run(lambda db: [json.loads(r["payload"]) for r in db.execute(
            "SELECT payload FROM imports ORDER BY created_at DESC LIMIT ?", [limit])])

    # local-mode file rows (the server keeps these in its own Store)
    async def put_video(self, rec: dict) -> dict:
        return await self._put("videos", {**rec, "id": rec["video_id"]})

    async def get_video(self, video_id: str) -> Optional[dict]:
        return await self._get("videos", "id = ?", [video_id])

    async def list_video_records(self) -> list[dict]:
        return await self._run(lambda db: [json.loads(r["payload"]) for r in db.execute("SELECT payload FROM videos")])

    # --------------------------------------------------------------- segments
    @staticmethod
    def _delete_segment_ids(db, ids: list[int]) -> None:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            db.execute(f"DELETE FROM segments_fts WHERE rowid IN ({marks})", chunk)
            db.execute(f"DELETE FROM segment_embeddings WHERE segment_id IN ({marks})", chunk)
            db.execute(f"DELETE FROM segments WHERE id IN ({marks})", chunk)

    async def replace_segments(self, video_id: str, collection_id: Optional[str],
                               segments: Sequence[Segment], meta: dict[str, Any]) -> list[int]:
        meta_json = json.dumps(meta or {})
        def fn(db):
            old = [r[0] for r in db.execute("SELECT id FROM segments WHERE video_id = ?", [video_id])]
            self._delete_segment_ids(db, old)
            ids = []
            for s in segments:
                text = bm25_text(s)
                cur = db.execute(
                    "INSERT INTO segments (video_id, collection_id, level, start_s, end_s, label, caption,"
                    " transcript, meta, extra, bm25_text) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    [video_id, collection_id, s.level, s.start, s.end, s.label, s.caption, s.transcript,
                     meta_json, json.dumps(s.extra or {}), text])
                ids.append(cur.lastrowid)
                db.execute("INSERT INTO segments_fts (rowid, bm25_text) VALUES (?, ?)", [cur.lastrowid, text])
            db.commit()
            return ids
        return await self._run(fn)

    async def replace_rollups(self, video_id: str, collection_id: Optional[str],
                              segments: Sequence[Segment], meta: dict[str, Any]) -> list[int]:
        meta_json = json.dumps(meta or {})
        def fn(db):
            old = [r[0] for r in db.execute("SELECT id FROM segments WHERE video_id = ? AND level > 0", [video_id])]
            self._delete_segment_ids(db, old)
            ids = []
            for s in segments:
                text = bm25_text(s)
                cur = db.execute(
                    "INSERT INTO segments (video_id, collection_id, level, start_s, end_s, label, caption,"
                    " transcript, meta, extra, bm25_text) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    [video_id, collection_id, s.level, s.start, s.end, s.label, s.caption, s.transcript,
                     meta_json, json.dumps(s.extra or {}), text])
                ids.append(cur.lastrowid)
                db.execute("INSERT INTO segments_fts (rowid, bm25_text) VALUES (?, ?)", [cur.lastrowid, text])
            db.commit()
            return ids
        return await self._run(fn)

    async def put_embeddings(self, segment_ids: Sequence[int], kind: str, model: str,
                             vectors: Sequence[Sequence[float]]) -> None:
        def fn(db):
            for sid, v in zip(segment_ids, vectors):
                arr = np.asarray(v, dtype=np.float32)
                db.execute("INSERT OR REPLACE INTO segment_embeddings VALUES (?,?,?,?,?)",
                           [sid, kind, model, int(arr.shape[0]), arr.tobytes()])
            db.commit()
        await self._run(fn)

    @staticmethod
    def _scope(q: SearchQuery, alias: str = "s") -> tuple[str, list]:
        where, args = [f"{alias}.level = ?"], [q.level]
        if q.collection_id:
            where.append(f"{alias}.collection_id = ?"); args.append(q.collection_id)
        if q.video_ids:
            where.append(f"{alias}.video_id IN ({','.join('?' * len(q.video_ids))})"); args.extend(q.video_ids)
        if q.time_range:
            where.append(f"{alias}.end_s > ? AND {alias}.start_s < ?"); args.extend(q.time_range)
        for k, v in check_meta_filter(q.meta_filter):
            where.append(f"CAST(json_extract({alias}.meta, '$.\"{k}\"') AS TEXT) = ?"); args.append(v)
        return " AND ".join(where), args

    async def search_bm25(self, q: SearchQuery, limit: int) -> list[Hit]:
        terms = query_terms(q.text)
        if not terms:
            return []
        match = " OR ".join(f'"{t}"' for t in terms)
        where, args = self._scope(q)
        def fn(db):
            rows = db.execute(
                f"SELECT s.id, bm25(segments_fts) AS score FROM segments_fts JOIN segments s"
                f" ON s.id = segments_fts.rowid WHERE segments_fts MATCH ? AND {where}"
                f" ORDER BY score LIMIT ?", [match, *args, limit]).fetchall()
            return [Hit(segment_id=r["id"], rank=i + 1, score=-float(r["score"])) for i, r in enumerate(rows)]
        return await self._run(fn)

    async def search_vector(self, q: SearchQuery, vector: Sequence[float], *, kind: str,
                            model: str, limit: int) -> list[Hit]:
        where, args = self._scope(q)
        qv = np.asarray(vector, dtype=np.float32)
        def fn(db):
            rows = db.execute(
                f"SELECT s.id, e.emb FROM segment_embeddings e JOIN segments s ON s.id = e.segment_id"
                f" WHERE e.kind = ? AND e.model = ? AND {where}", [kind, model, *args]).fetchall()
            if not rows:
                return []
            mat = np.frombuffer(b"".join(r["emb"] for r in rows), dtype=np.float32).reshape(len(rows), -1)
            if mat.shape[1] != qv.shape[0]:
                raise ValueError(f"query vector has {qv.shape[0]} dims, index has {mat.shape[1]} ({model})")
            scores = mat @ qv
            order = np.argsort(-scores)[:limit]
            return [Hit(segment_id=int(rows[i]["id"]), rank=r + 1, score=float(scores[i]))
                    for r, i in enumerate(order)]
        return await self._run(fn)

    @staticmethod
    def _row(r) -> StoredSegment:
        return StoredSegment(id=r["id"], video_id=r["video_id"], collection_id=r["collection_id"],
                             level=r["level"], start=r["start_s"], end=r["end_s"], label=r["label"],
                             caption=r["caption"], transcript=r["transcript"], meta=json.loads(r["meta"] or "{}"),
                             extra=json.loads(r["extra"] or "{}"))

    async def get_segments(self, segment_ids: Sequence[int]) -> list[StoredSegment]:
        ids = list(segment_ids)
        if not ids:
            return []
        def fn(db):
            rows = db.execute(f"SELECT * FROM segments WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
            by = {r["id"]: self._row(r) for r in rows}
            return [by[i] for i in ids if i in by]
        return await self._run(fn)

    async def list_segments(self, video_id: str, *, level: Optional[int] = None,
                            start: Optional[float] = None, end: Optional[float] = None) -> list[StoredSegment]:
        where, args = ["video_id = ?"], [video_id]
        if level is not None:
            where.append("level = ?"); args.append(level)
        if start is not None:
            where.append("end_s > ?"); args.append(start)
        if end is not None:
            where.append("start_s < ?"); args.append(end)
        return await self._run(lambda db: [self._row(r) for r in db.execute(
            f"SELECT * FROM segments WHERE {' AND '.join(where)} ORDER BY level, start_s", args)])

    async def list_videos(self, collection_id: Optional[str] = None) -> list[dict]:
        where, args = ("WHERE collection_id = ?", [collection_id]) if collection_id else ("", [])
        def fn(db):
            rows = db.execute(
                f"SELECT video_id, collection_id, MAX(end_s) AS duration, COUNT(*) AS n,"
                f" MIN(meta) AS meta FROM segments {where} GROUP BY video_id, collection_id ORDER BY video_id",
                args).fetchall()
            return [{"video_id": r["video_id"], "collection_id": r["collection_id"],
                     "duration_s": r["duration"], "segments": r["n"], "metadata": json.loads(r["meta"] or "{}")}
                    for r in rows]
        return await self._run(fn)

    async def delete_video(self, video_id: str) -> None:
        def fn(db):
            ids = [r[0] for r in db.execute("SELECT id FROM segments WHERE video_id = ?", [video_id])]
            self._delete_segment_ids(db, ids)
            db.execute("DELETE FROM videos WHERE id = ?", [video_id])
            db.commit()
        await self._run(fn)

    async def set_video_meta(self, video_id: str, meta: dict) -> None:
        def fn(db):
            db.execute("UPDATE segments SET meta = ? WHERE video_id = ?", [json.dumps(meta or {}), video_id])
            db.commit()
        await self._run(fn)

    async def embedding_models(self, collection_id: Optional[str] = None,
                               video_ids: Optional[Sequence[str]] = None) -> list[str]:
        where, args = ["1=1"], []
        if collection_id:
            where.append("s.collection_id = ?"); args.append(collection_id)
        if video_ids:
            where.append(f"s.video_id IN ({','.join('?' * len(video_ids))})"); args.extend(video_ids)
        return await self._run(lambda db: [r[0] for r in db.execute(
            f"SELECT DISTINCT e.model FROM segment_embeddings e JOIN segments s ON s.id = e.segment_id"
            f" WHERE {' AND '.join(where)}", args)])

    # ------------------------------------------------------------ annotations
    @staticmethod
    def _delete_annotation_ids(db, ids: list[int]) -> None:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            db.execute(f"DELETE FROM annotations_fts WHERE rowid IN ({marks})", chunk)
            db.execute(f"DELETE FROM annotations WHERE id IN ({marks})", chunk)

    async def replace_annotations(self, video_id: str, collection_id: Optional[str], layer: str,
                                  rows: Sequence[dict], source: Optional[dict] = None) -> int:
        source_json, at = json.dumps(source or {}), now()
        def fn(db):
            old = [r[0] for r in db.execute("SELECT id FROM annotations WHERE video_id = ? AND layer = ?",
                                            [video_id, layer])]
            self._delete_annotation_ids(db, old)
            for r in rows:
                cur = db.execute(
                    "INSERT INTO annotations (video_id, collection_id, layer, start_s, end_s, text, data,"
                    " source, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    [video_id, collection_id, layer, r["start"], r["end"], r["text"],
                     json.dumps(r["data"] or {}), source_json, at])
                if r["text"]:
                    db.execute("INSERT INTO annotations_fts (rowid, text) VALUES (?, ?)", [cur.lastrowid, r["text"]])
            db.commit()
            return len(rows)
        return await self._run(fn)

    @staticmethod
    def _annotation(r) -> dict:
        return {"id": r["id"], "video_id": r["video_id"], "collection_id": r["collection_id"],
                "layer": r["layer"], "start": r["start_s"], "end": r["end_s"], "text": r["text"],
                "data": json.loads(r["data"] or "{}"), "source": json.loads(r["source"] or "{}"),
                "created_at": r["created_at"]}

    async def list_annotations(self, video_id: str, *, layer: Optional[str] = None,
                               start: Optional[float] = None, end: Optional[float] = None,
                               limit: int = 1000) -> list[dict]:
        where, args = ["video_id = ?"], [video_id]
        if layer:
            where.append("layer = ?"); args.append(layer)
        if start is not None or end is not None:
            lo = 0.0 if start is None else float(start)
            hi = float("inf") if end is None else float(end)
            # whole-video rows, spans that overlap the window, points inside it
            where.append("(start_s IS NULL OR (start_s < ? AND end_s > ?)"
                         " OR (start_s = end_s AND start_s >= ? AND start_s < ?))")
            args.extend([hi, lo, lo, hi])
        return await self._run(lambda db: [self._annotation(r) for r in db.execute(
            f"SELECT * FROM annotations WHERE {' AND '.join(where)}"
            f" ORDER BY start_s IS NOT NULL, start_s, layer, id LIMIT ?", [*args, int(limit)])])

    async def sample_annotations(self, layer: str, *, collection_id: Optional[str] = None,
                                 video_id: Optional[str] = None, limit: int = 25) -> list[dict]:
        where, args = ["layer = ?"], [layer]
        if collection_id:
            where.append("collection_id = ?"); args.append(collection_id)
        if video_id:
            where.append("video_id = ?"); args.append(video_id)
        return await self._run(lambda db: [self._annotation(r) for r in db.execute(
            f"SELECT * FROM annotations WHERE {' AND '.join(where)} ORDER BY id LIMIT ?", [*args, int(limit)])])

    async def annotation_layers(self, collection_id: Optional[str] = None,
                                video_id: Optional[str] = None) -> list[dict]:
        where, args = ["1=1"], []
        if collection_id:
            where.append("collection_id = ?"); args.append(collection_id)
        if video_id:
            where.append("video_id = ?"); args.append(video_id)
        return await self._run(lambda db: [
            {"layer": r["layer"], "annotations": r["n"], "videos": r["v"], "stale_videos": r["s"]}
            for r in db.execute(
                f"SELECT layer, COUNT(*) AS n, COUNT(DISTINCT video_id) AS v,"
                f" COUNT(DISTINCT CASE WHEN json_extract(source, '$.stale') IS NOT NULL THEN video_id END) AS s"
                f" FROM annotations WHERE {' AND '.join(where)} GROUP BY layer ORDER BY layer", args)])

    async def mark_stale(self, video_id: str, layer: str, stale: dict) -> int:
        def fn(db):
            cur = db.execute(
                "UPDATE annotations SET source = json_set(COALESCE(source, '{}'), '$.stale', json(?))"
                " WHERE video_id = ? AND layer = ?", [json.dumps(stale), video_id, layer])
            db.commit()
            return cur.rowcount
        return await self._run(fn)

    async def delete_annotations(self, video_id: str, layer: Optional[str] = None) -> int:
        def fn(db):
            sql, args = "SELECT id FROM annotations WHERE video_id = ?", [video_id]
            if layer:
                sql += " AND layer = ?"; args.append(layer)
            ids = [r[0] for r in db.execute(sql, args)]
            self._delete_annotation_ids(db, ids)
            db.commit()
            return len(ids)
        return await self._run(fn)

    async def search_annotations(self, q: SearchQuery, limit: int) -> list[Hit]:
        terms = query_terms(q.text)
        if not terms:
            return []
        match = " OR ".join(f'"{t}"' for t in terms)
        inner, inner_args = ["annotations_fts MATCH ?"], [match]
        if q.collection_id:
            inner.append("a.collection_id = ?"); inner_args.append(q.collection_id)
        if q.video_ids:
            inner.append(f"a.video_id IN ({','.join('?' * len(q.video_ids))})"); inner_args.extend(q.video_ids)
        if q.annotation_layers:
            inner.append(f"a.layer IN ({','.join('?' * len(q.annotation_layers))})")
            inner_args.extend(q.annotation_layers)
        where, args = self._scope(q)
        def fn(db):
            rows = db.execute(
                # MATERIALIZED: bm25() only works directly on the FTS query.
                f"WITH a AS MATERIALIZED ("
                f"  SELECT a.video_id, a.start_s, a.end_s, bm25(annotations_fts) AS score"
                f"  FROM annotations_fts JOIN annotations a ON a.id = annotations_fts.rowid"
                f"  WHERE {' AND '.join(inner)})"
                f" SELECT s.id, MIN(a.score) AS score FROM a"
                f" JOIN segments s ON s.video_id = a.video_id AND {ANNOTATION_IN_SEGMENT}"
                f" WHERE {where} GROUP BY s.id ORDER BY score, s.video_id, s.start_s LIMIT ?",
                [*inner_args, *args, limit]).fetchall()
            return [Hit(segment_id=r["id"], rank=i + 1, score=-float(r["score"])) for i, r in enumerate(rows)]
        return await self._run(fn)
