"""Rerankers over fused search candidates.

``http``: the Cohere-style ``POST /rerank`` shape shared by Cohere, Jina, Voyage,
vLLM and TEI. ``llm``: listwise reranking through the LLM gateway (text only).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional, Protocol, Sequence

import aiohttp

from ambient.index import llm
from ambient.index.types import Moment

log = logging.getLogger(__name__)


class Reranker(Protocol):
    needs_media: bool

    async def rerank(self, query: str, candidates: Sequence[Moment], top_n: int) -> list[Moment]: ...


def moment_text(m: Moment) -> str:
    parts = [m.label or "", m.caption or ""]
    if m.transcript_snippet:
        parts.append(f"Speech: {m.transcript_snippet}")
    return " | ".join(p for p in parts if p)


def _apply(candidates: Sequence[Moment], scored: list[tuple[int, float]], top_n: int) -> list[Moment]:
    seen, out = set(), []
    for idx, score in sorted(scored, key=lambda x: -x[1]):
        if 0 <= idx < len(candidates) and idx not in seen:
            seen.add(idx)
            m = candidates[idx]
            m.why["rerank_score"] = round(float(score), 4)
            out.append(m)
    out.extend(m for i, m in enumerate(candidates) if i not in seen)  # unscored keep fused order
    return out[:top_n] if top_n else out


class HTTPReranker:
    needs_media = False

    def __init__(self, *, model: str, base_url: str, api_key: Optional[str]) -> None:
        self.model, self.base_url, self.api_key = model, base_url.rstrip("/"), api_key or ""

    async def rerank(self, query: str, candidates: Sequence[Moment], top_n: int) -> list[Moment]:
        if not candidates:
            return []
        body = {"model": self.model, "query": query, "documents": [moment_text(m) for m in candidates],
                "top_n": len(candidates)}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
            async with s.post(f"{self.base_url}/rerank", json=body,
                              headers={"Authorization": f"Bearer {self.api_key}"}) as r:
                if r.status != 200:
                    raise RuntimeError(f"rerank failed ({r.status}): {(await r.text())[:300]}")
                data = await r.json()
        rows = data.get("results") or data.get("data") or []
        return _apply(candidates, [(int(x["index"]), float(x.get("relevance_score", x.get("score", 0))))
                                   for x in rows], top_n)


_LLM_SYSTEM = (
    "You rank video moments by how well they match a search query. Each candidate has an "
    "index, a label and a caption. Reply with JSON only: "
    '{"ranking": [{"index": <int>, "score": <0-1>}]} listing the relevant candidates best first.'
)


_DECISION_LEVELS = ["Unrelated to the query",
                    "Related objects or a neighbouring step, but not the queried action",
                    "Clearly shows the queried action"]


class DecisionsReranker:
    """OpenRouter's Decisions API (``POST /api/alpha/decisions``, e.g.
    google/gemini-decision-1): one call per candidate, its frames as top-level
    image parts of ``state``, scored on a 3-level rubric (expected level).

    Frames match the embedding stage: ``embedding_fps``, capped at
    ``embedding_max_frames``, ``embedding_max_dim`` px."""
    needs_media = True

    def __init__(self, *, model: str, base_url: Optional[str], api_key: Optional[str],
                 concurrency: int = 32, frames: bool = True) -> None:
        from ambient.config import settings
        self.model = model or "google/gemini-decision-1"
        self.url = (base_url or "https://openrouter.ai/api/v1").rstrip("/").removesuffix("/v1") + "/alpha/decisions"
        self.api_key, self.sem, self.frames = api_key or "", asyncio.Semaphore(concurrency), frames
        self.fps, self.max_frames, self.max_dim = (settings.embedding_fps, settings.embedding_max_frames,
                                                   settings.embedding_max_dim)

    async def _state(self, query: str, m: Moment) -> list[dict]:
        state = [{"type": "text", "text": f"Search query: {query}\n\nCandidate video moment "
                                          f"({m.end - m.start:.1f}s). Description: {moment_text(m) or 'none'}"}]
        if self.frames:
            from ambient.index import media
            n = max(1, min(self.max_frames, int((m.end - m.start) * self.fps) + 1))
            frames = await media.sample_frames(m.video_id, m.start, m.end, n, max_dim=self.max_dim)
            state += llm.frame_parts(frames, label=False)
        return state

    async def _score(self, session: aiohttp.ClientSession, query: str, m: Moment) -> tuple[float, float]:
        state = await self._state(query, m)   # frame decode runs outside the API slot
        async with self.sem:
            body = {"model": self.model, "state": state,
                    "questions": {"match": {"type": "score", "criteria": _DECISION_LEVELS,
                                            "instructions": "How well does this video moment match the search query?"}}}
            for attempt in range(3):
                async with session.post(self.url, json=body,
                                        headers={"Authorization": f"Bearer {self.api_key}"}) as r:
                    if r.status == 200:
                        d = await r.json()
                        return float(d["answers"]["match"]["score"]), float((d.get("usage") or {}).get("cost") or 0)
                    text = await r.text()
                    if r.status not in (408, 429, 500, 502, 503, 504) or attempt == 2:
                        raise RuntimeError(f"decisions failed ({r.status}): {text[:300]}")
                await asyncio.sleep(2 * (attempt + 1))
        raise RuntimeError("unreachable")

    async def rerank(self, query: str, candidates: Sequence[Moment], top_n: int) -> list[Moment]:
        if not candidates:
            return []
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as s:
            res = await asyncio.gather(*(self._score(s, query, m) for m in candidates), return_exceptions=True)
        scored, cost = [], 0.0
        for i, r in enumerate(res):
            if isinstance(r, BaseException):
                log.warning("decisions rerank: candidate %d failed: %s", i, r)
                continue
            scored.append((i, r[0]))
            cost += r[1]
        out = _apply(candidates, scored, top_n)
        if out:
            out[0].why["rerank_cost_usd"] = round(cost, 6)   # whole call's cost, for evals
        return out


class LLMReranker:
    needs_media = False

    def __init__(self, *, model: Optional[str] = None, base_url: Optional[str] = None,
                 api_key: Optional[str] = None) -> None:
        self.model, self.base_url, self.api_key = model, base_url, api_key

    async def rerank(self, query: str, candidates: Sequence[Moment], top_n: int) -> list[Moment]:
        if not candidates:
            return []
        lines = [f"[{i}] {moment_text(m)[:400]}" for i, m in enumerate(candidates)]
        data = await llm.chat_json(system=_LLM_SYSTEM, content=f"Query: {query}\n\n" + "\n".join(lines),
                                   model=self.model, base_url=self.base_url, api_key=self.api_key,
                                   max_tokens=2000)
        rows = data.get("ranking") if isinstance(data, dict) else data
        scored = []
        for x in rows or []:
            try:
                scored.append((int(x["index"]), float(x.get("score", 0.5))))
            except (KeyError, TypeError, ValueError):
                continue
        return _apply(candidates, scored, top_n)

