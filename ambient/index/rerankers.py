"""Rerankers over fused search candidates.

``http``: the Cohere-style ``POST /rerank`` shape shared by Cohere, Jina, Voyage,
vLLM and TEI. ``llm``: listwise reranking through the LLM gateway (text only).
"""
from __future__ import annotations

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

