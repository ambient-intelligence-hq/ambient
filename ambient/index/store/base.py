"""SegmentIndex: storage plus the two primitive searches (BM25, vector).

Fusion, span merging and reranking live in ``SearchService`` so every backend
behaves the same. The index also owns collections and imports, so local mode
(SQLite, no server) has them too.
"""
from __future__ import annotations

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
