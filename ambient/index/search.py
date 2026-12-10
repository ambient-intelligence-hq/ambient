"""SearchService: filter -> (BM25 | joint vector | frames vector) -> RRF -> merge -> rerank."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any, Optional

from ambient.config import settings
from ambient.index.registry import build_reranker, collection_index, embedder_for
from ambient.index.store.base import annotation_view
from ambient.index.types import Moment, SearchQuery, StoredSegment, format_moment_id, parse_moment_id

log = logging.getLogger(__name__)

RRF_K = 60
CANDIDATES = 50
MERGE_GAP_S = 1.0
ANNOTATIONS_PER_MOMENT = 20


class SearchError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def rrf(rank_lists: dict[str, list[int]], k: int = RRF_K) -> list[tuple[int, float, dict[str, int]]]:
    """Reciprocal rank fusion. ``rank_lists`` maps a signal name to segment ids,
    best first. Returns (segment_id, score, {signal: rank}) best first."""
    scores: dict[int, float] = {}
    ranks: dict[int, dict[str, int]] = {}
    for name, ids in rank_lists.items():
        for r, sid in enumerate(ids, start=1):
            scores[sid] = scores.get(sid, 0.0) + 1.0 / (k + r)
            ranks.setdefault(sid, {})[name] = r
    return [(sid, s, ranks[sid]) for sid, s in sorted(scores.items(), key=lambda x: -x[1])]


def merge_moments(moments: list[Moment], gap: float = MERGE_GAP_S, max_len: Optional[float] = None) -> list[Moment]:
    """Merge overlapping or touching hits from the same video into one span,
    keeping the best score and that hit's label/caption (input is best first).
    A merged moment never grows past ``max_len`` (SEARCH_MERGE_MAX_S), so results
    stay close to segment length."""
    max_len = settings.search_merge_max_s if max_len is None else max_len
    out: list[Moment] = []
    for m in moments:
        target = None
        for o in out:
            if o.video_id != m.video_id:
                continue
            overlaps = m.start < o.end and m.end > o.start
            touches = m.start <= o.end + gap and m.end >= o.start - gap
            # Adjacent hits merge only when nearly as strong, so one good segment
            # doesn't swallow weak neighbours into a long, vague span.
            strong = m.score >= 0.8 * o.score
            if (overlaps or (touches and strong)) and max(o.end, m.end) - min(o.start, m.start) <= max_len:
                target = o
                break
        if target is None:
            out.append(m)
            continue
        target.start, target.end = min(target.start, m.start), max(target.end, m.end)
        target.segment_ids.extend(m.segment_ids)
        target.moment_id = format_moment_id(target.video_id, target.start, target.end)
        target.why.setdefault("merged", 1)
        target.why["merged"] += 1
    return out


def group_moments(moments: list[Moment], keys: tuple[str, ...]) -> list[Moment]:
    """Collapse moments that share the ``keys`` metadata values and overlap in
    time (input best first). The kept moment lists the others in ``why.also``,
    e.g. the same step seen from another camera."""
    out: list[Moment] = []
    for m in moments:
        gk = tuple(str(m.metadata.get(k)) for k in keys)
        if any(v == "None" for v in gk):
            out.append(m)
            continue
        dup = next((o for o in out if tuple(str(o.metadata.get(k)) for k in keys) == gk
                    and m.start < o.end and m.end > o.start), None)
        if dup is None:
            out.append(m)
        else:
            dup.why.setdefault("also", []).append(m.moment_id)
    return out


def _snippet(text: Optional[str], n: int = 240) -> Optional[str]:
    if not text:
        return None
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


class SearchService:
    def __init__(self, index) -> None:
        self.index = index

    async def _scope_settings(self, q: SearchQuery) -> dict[str, Any]:
        if not q.collection_id and not q.video_ids:
            raise SearchError("scope_required", "search needs a collection_id or video_ids")
        collection = None
        if q.collection_id:
            collection = await self.index.get_collection(q.collection_id)
            if collection is None:
                raise SearchError("not_found", f"collection {q.collection_id!r} not found")
        else:
            models = await self.index.embedding_models(video_ids=q.video_ids)
            if len(models) > 1:
                raise SearchError("mixed_embedding_models",
                                  f"these videos were embedded with different models ({', '.join(models)}); "
                                  "search one collection at a time")
            cols = set()
            for vid in q.video_ids or []:
                for s in await self.index.list_segments(vid, level=2):
                    if s.collection_id:
                        cols.add(s.collection_id)
            if len(cols) == 1:
                collection = await self.index.get_collection(cols.pop())
        return collection_index(collection)

    async def search(self, q: SearchQuery) -> list[Moment]:
        if not (q.text or "").strip():
            raise SearchError("bad_request", "query text is empty")
        if q.collection_id:
            col = await self.index.get_collection(q.collection_id)
            if col is None:
                raise SearchError("not_found", f"collection {q.collection_id!r} not found")
            q = replace(q, collection_id=col["id"])
        idx_settings = await self._scope_settings(q)
        embedder = embedder_for(idx_settings)
        model = embedder.info.model

        async def vector_hits() -> dict[str, list[int]]:
            [qv] = await embedder.embed_queries([q.text])
            joint, frames = await asyncio.gather(
                self.index.search_vector(q, qv, kind="joint", model=model, limit=CANDIDATES),
                self.index.search_vector(q, qv, kind="frames", model=model, limit=CANDIDATES)
                if idx_settings.get("embedding_frames_only") else _empty())
            out = {"joint": [h.segment_id for h in joint]}
            if frames:
                out["frames"] = [h.segment_id for h in frames]
            return out

        bm25, vec, ann = await asyncio.gather(self.index.search_bm25(q, CANDIDATES), vector_hits(),
                                              self.index.search_annotations(q, CANDIDATES))
        signals = {"bm25": [h.segment_id for h in bm25], **vec}
        if ann:
            signals["annotations"] = [h.segment_id for h in ann]
        fused = rrf(signals)
        top = fused[: max(q.k * (8 if q.group_by else 4), 20)]
        segs = {s.id: s for s in await self.index.get_segments([sid for sid, _, _ in top])}
        moments: list[Moment] = []
        for sid, score, ranks in top:
            s = segs.get(sid)
            if s is None:
                continue
            moments.append(self._moment(s, score, {f"{k}_rank": v for k, v in ranks.items()}))
        moments = merge_moments(moments)
        if q.group_by:
            moments = group_moments(moments, tuple(q.group_by))

        use_rerank = q.rerank if q.rerank is not None else bool(idx_settings.get("rerank_provider")
                                                                 or settings.rerank_provider)
        if use_rerank:
            reranker = build_reranker(idx_settings.get("rerank_provider"), idx_settings.get("rerank_model"))
            if reranker is not None:
                try:
                    moments = await reranker.rerank(q.text, moments[: settings.rerank_top_n], settings.rerank_top_n)
                except Exception as exc:  # noqa: BLE001 - fall back to fused order
                    log.warning("rerank failed, keeping fused order: %s", exc)
        moments = moments[: q.k]
        await self._attach_annotations(moments, q)
        return moments

    async def _attach_annotations(self, moments: list[Moment], q: SearchQuery) -> None:
        """Put on each moment the annotations that fall inside it."""
        has: dict[str, bool] = {}
        for m in moments:
            if m.video_id not in has:
                has[m.video_id] = bool(await self.index.annotation_layers(video_id=m.video_id))
            if not has[m.video_id]:
                continue
            rows = await self.index.list_annotations(m.video_id, start=m.start, end=m.end,
                                                     limit=ANNOTATIONS_PER_MOMENT * 5)
            if q.annotation_layers:
                rows = [r for r in rows if r["layer"] in q.annotation_layers]
            m.annotations = [annotation_view(r) for r in rows[:ANNOTATIONS_PER_MOMENT]]

    @staticmethod
    def _moment(s: StoredSegment, score: float, why: dict) -> Moment:
        return Moment(moment_id=format_moment_id(s.video_id, s.start, s.end), video_id=s.video_id,
                      start=s.start, end=s.end, score=round(score, 6), label=s.label, caption=s.caption,
                      transcript_snippet=_snippet(s.transcript), metadata=s.meta, why=dict(why),
                      collection_id=s.collection_id, segment_ids=[s.id])

    async def get_moment(self, moment_id: str) -> dict[str, Any]:
        video_id, start, end = parse_moment_id(moment_id)
        segs = await self.index.list_segments(video_id, level=0, start=start - 1e-3, end=end + 1e-3)
        allsegs = await self.index.list_segments(video_id, level=0)
        if not allsegs:
            raise SearchError("not_found", f"video {video_id!r} is not indexed")
        covered = [s for s in segs if s.end > start and s.start < end]
        before = [s for s in allsegs if s.end <= start + 1e-3]
        after = [s for s in allsegs if s.start >= end - 1e-3]
        meta = (covered or allsegs)[0].meta
        return {
            "type": "moment", "moment_id": format_moment_id(video_id, start, end), "video_id": video_id,
            "start": start, "end": end, "metadata": meta,
            "label": "; ".join(s.label for s in covered if s.label) or None,
            "caption": " ".join(s.caption for s in covered if s.caption) or None,
            "transcript": " ".join(s.transcript for s in covered if s.transcript) or None,
            "segments": [_seg_dict(s) for s in covered],
            "prev_moment_id": format_moment_id(video_id, before[-1].start, before[-1].end) if before else None,
            "next_moment_id": format_moment_id(video_id, after[0].start, after[0].end) if after else None,
        }


def _seg_dict(s: StoredSegment) -> dict[str, Any]:
    return {"start": s.start, "end": s.end, "level": s.level, "label": s.label, "caption": s.caption,
            "transcript": s.transcript, **({"on_screen_text": s.extra.get("on_screen_text")}
                                            if s.extra.get("on_screen_text") else {})}


async def _empty():
    return []
