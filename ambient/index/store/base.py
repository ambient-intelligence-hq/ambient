"""SegmentIndex: storage plus the two primitive searches (BM25, vector).

Fusion, span merging and reranking live in ``SearchService`` so every backend
behaves the same. The index also owns collections and imports, so local mode
(SQLite, no server) has them too.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Optional, Protocol, Sequence

from ambient.index.types import Hit, SearchQuery, Segment, StoredSegment

_META_KEY = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_TOKEN = re.compile(r"[A-Za-z0-9]+")
_STOP = {"a", "an", "the", "of", "to", "in", "on", "into", "onto", "and", "or", "is", "are",
         "it", "its", "with", "for", "at", "by", "from", "this", "that", "be", "as", "one",
         "another", "both"}


class SegmentIndex(Protocol):
    backend: str

    async def connect(self) -> None: ...
    async def close(self) -> None: ...

    # collections / imports (JSON records with an "id")
    async def put_collection(self, rec: dict) -> dict: ...
    async def get_collection(self, id_or_name: str) -> Optional[dict]: ...
    async def list_collections(self) -> list[dict]: ...
    async def ping(self) -> None:
        """Raise if the store can't be reached (readiness check)."""
        ...

    async def delete_collection(self, collection_id: str, move_segments_to: Optional[str] = None) -> None:
        """Delete a collection. Its segments go with it, unless ``move_segments_to``
        names the collection that takes them over (their vectors move too)."""
        ...
    async def put_import(self, rec: dict) -> dict: ...
    async def get_import(self, import_id: str) -> Optional[dict]: ...
    async def list_imports(self, limit: int = 100) -> list[dict]: ...

    # segments and vectors
    async def replace_segments(self, video_id: str, collection_id: Optional[str],
                               segments: Sequence[Segment], meta: dict[str, Any]) -> list[int]: ...
    async def replace_rollups(self, video_id: str, collection_id: Optional[str],
                              segments: Sequence[Segment], meta: dict[str, Any]) -> list[int]:
        """Replace a video's summaries (segments above level 0) and their vectors, keeping
        its steps. Returns the new segments' ids."""
        ...
    async def put_embeddings(self, segment_ids: Sequence[int], kind: str, model: str,
                             vectors: Sequence[Sequence[float]]) -> None: ...
    async def search_bm25(self, q: SearchQuery, limit: int) -> list[Hit]: ...
    async def search_vector(self, q: SearchQuery, vector: Sequence[float], *, kind: str,
                            model: str, limit: int) -> list[Hit]: ...
    async def get_segments(self, segment_ids: Sequence[int]) -> list[StoredSegment]: ...
    async def list_segments(self, video_id: str, *, level: Optional[int] = None,
                            start: Optional[float] = None, end: Optional[float] = None) -> list[StoredSegment]: ...
    async def list_videos(self, collection_id: Optional[str] = None) -> list[dict]: ...
    async def delete_video(self, video_id: str) -> None: ...
    async def set_video_meta(self, video_id: str, meta: dict) -> None:
        """Replace the fields search filters on for an indexed video."""
        raise NotImplementedError
    async def embedding_models(self, collection_id: Optional[str] = None,
                               video_ids: Optional[Sequence[str]] = None) -> list[str]: ...

    # annotations: text and data attached to a video, a time span or a point in
    # it, grouped in named layers. They outlive a reindex of the video.
    async def replace_annotations(self, video_id: str, collection_id: Optional[str], layer: str,
                                  rows: Sequence[dict], source: Optional[dict] = None) -> int:
        """Replace one layer of one video with ``rows`` (from
        :func:`clean_annotations`). Returns how many were written."""
        ...
    async def list_annotations(self, video_id: str, *, layer: Optional[str] = None,
                               start: Optional[float] = None, end: Optional[float] = None,
                               limit: int = 1000) -> list[dict]: ...
    async def annotation_layers(self, collection_id: Optional[str] = None,
                                video_id: Optional[str] = None) -> list[dict]:
        """Each layer with its annotations, videos, and ``stale_videos``: videos
        whose rows a later run could not replace (see :meth:`mark_stale`)."""
        ...
    async def mark_stale(self, video_id: str, layer: str, stale: dict) -> int:
        """Say on one video's rows of a layer that a later run tried to replace them
        and could not: ``stale`` (the run, its manifest version, why) goes in each
        row's source. The next replace_annotations clears it. Returns rows marked."""
        ...
    async def sample_annotations(self, layer: str, *, collection_id: Optional[str] = None,
                                 video_id: Optional[str] = None, limit: int = 25) -> list[dict]:
        """A few of a layer's annotations, to see what the layer holds."""
        ...
    async def delete_annotations(self, video_id: str, layer: Optional[str] = None) -> int: ...
    async def search_annotations(self, q: SearchQuery, limit: int) -> list[Hit]:
        """Keyword search over annotation text. Hits are the segments (at
        ``q.level``) that the matching annotations fall in, best first."""
        ...


LAYER_NAME = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
MAX_ANNOTATIONS_PER_CALL = 5000
MAX_ANNOTATION_TEXT = 4000
MAX_ANNOTATION_JSON = 4000

# How an annotation ``a`` and a segment ``s`` relate in SQL. An annotation with
# no start is about the whole video. One whose end equals its start is a point
# in time: it belongs to the segment that contains it.
ANNOTATION_IN_SEGMENT = (
    "(a.start_s IS NULL"
    " OR (a.start_s < s.end_s AND a.end_s > s.start_s)"
    " OR (a.start_s = a.end_s AND a.start_s >= s.start_s AND a.start_s < s.end_s))")


def check_layer(layer: Any) -> str:
    if not isinstance(layer, str) or not LAYER_NAME.match(layer):
        raise ValueError("layer must be 1-64 characters: letters, digits, '_', '.', '-'")
    return layer


def _json_field(value: Any, name: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    if len(json.dumps(value)) > MAX_ANNOTATION_JSON:
        raise ValueError(f"{name} is larger than {MAX_ANNOTATION_JSON} characters of JSON")
    return value


def clean_annotations(rows: Any) -> list[dict]:
    """Validate annotation rows from a caller. Each row is ``{start?, end?,
    text?, data?}``: no ``start`` means the whole video, a ``start`` with no
    ``end`` means a point in time. A row needs ``text`` or ``data``."""
    if not isinstance(rows, list):
        raise ValueError("annotations must be a list")
    if len(rows) > MAX_ANNOTATIONS_PER_CALL:
        raise ValueError(f"at most {MAX_ANNOTATIONS_PER_CALL} annotations per call")
    out = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"annotation {i} must be an object")
        start, end = row.get("start"), row.get("end")
        try:
            start = None if start is None else float(start)
            end = None if end is None else float(end)
        except (TypeError, ValueError):
            raise ValueError(f"annotation {i}: start and end must be numbers of seconds")
        if start is None and end is not None:
            raise ValueError(f"annotation {i}: end needs a start")
        if start is not None:
            if start != start or start < 0:      # NaN or negative
                raise ValueError(f"annotation {i}: start must be 0 or more")
            end = start if end is None else end
            if end != end or end < start:
                raise ValueError(f"annotation {i}: end is before start")
        text = row.get("text")
        if text is not None and not isinstance(text, str):
            raise ValueError(f"annotation {i}: text must be a string")
        text = (text or "").strip()
        if len(text) > MAX_ANNOTATION_TEXT:
            raise ValueError(f"annotation {i}: text is longer than {MAX_ANNOTATION_TEXT} characters")
        try:
            data = _json_field(row.get("data"), "data")
        except ValueError as exc:
            raise ValueError(f"annotation {i}: {exc}")
        if not text and not data:
            raise ValueError(f"annotation {i} needs text or data")
        out.append({"start": start, "end": end, "text": text, "data": data})
    return out


def clean_source(source: Any) -> dict:
    """Who or what wrote a set of annotations (free-form, e.g. ``{"origin":
    "dataset"}`` or ``{"model": ..., "prompt_version": ...}``)."""
    return _json_field(source, "source")


def annotation_view(row: dict) -> dict:
    """An annotation as callers see it. ``kind`` says what it is attached to."""
    start, end = row.get("start"), row.get("end")
    kind = "video" if start is None else "point" if end == start else "span"
    return {"type": "annotation", "id": row["id"], "video_id": row["video_id"], "layer": row["layer"],
            "kind": kind, "start": start, "end": None if kind != "span" else end,
            "text": row.get("text") or None, "data": row.get("data") or {},
            "source": row.get("source") or {}, "created_at": row.get("created_at")}


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def bm25_text(seg: Segment) -> str:
    parts = [seg.label or "", seg.caption or "", str((seg.extra or {}).get("on_screen_text") or ""),
             seg.transcript or ""]
    return "\n".join(p for p in parts if p)


def query_terms(text: str) -> list[str]:
    toks = [t.lower() for t in _TOKEN.findall(text or "")]
    terms = [t for t in toks if t not in _STOP and len(t) > 1]
    seen: list[str] = []
    for t in terms or toks:
        if t not in seen:
            seen.append(t)
    return seen[:32]


def check_meta_filter(meta_filter: Optional[dict]) -> list[tuple[str, str]]:
    out = []
    for k, v in (meta_filter or {}).items():
        if not _META_KEY.match(str(k)):
            raise ValueError(f"invalid metadata filter key {k!r}")
        if isinstance(v, (dict, list)):
            raise ValueError(f"metadata filter values must be scalars (got {type(v).__name__} for {k!r})")
        out.append((str(k), "true" if v is True else "false" if v is False else str(v)))
    return out
