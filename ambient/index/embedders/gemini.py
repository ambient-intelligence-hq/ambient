"""Gemini native ``batchEmbedContents`` (Gemini API / AI Studio key)."""
from __future__ import annotations

import asyncio
import logging
from typing import Optional, Sequence

import aiohttp

from ambient.index.embedders.base import l2_normalize, model_info, split_data_url
from ambient.index.types import MMDoc

log = logging.getLogger(__name__)
_RETRY = {408, 429, 500, 502, 503, 504}


class GeminiEmbedder:
    def __init__(self, *, model: str, api_key: str,
                 base_url: str = "https://generativelanguage.googleapis.com/v1beta",
                 dimensions: Optional[int] = None, batch_size: int = 8) -> None:
        self.model = model if model.startswith("models/") else f"models/{model}"
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.dimensions = dimensions
        self.batch_size = max(1, batch_size)
        self.info = model_info(model, dimensions)

    def _request(self, parts: list[dict]) -> dict:
        req = {"model": self.model, "content": {"parts": parts}}
        if self.dimensions:
            req["outputDimensionality"] = int(self.dimensions)
        return req

    async def embed_documents(self, docs: Sequence[MMDoc]) -> list[list[float]]:
        reqs = []
        for d in docs:
            parts: list[dict] = []
            if d.text and d.text.strip():
                parts.append({"text": d.text})
            if self.info.takes_images:
                for f in d.frames or []:
                    if f.frame_url and f.frame_url.startswith("data:"):
                        mime, data = split_data_url(f.frame_url)
                        parts.append({"inline_data": {"mime_type": mime, "data": data}})
            reqs.append(self._request(parts or [{"text": " "}]))
        return await self._embed(reqs)

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        return await self._embed([self._request([{"text": t or " "}]) for t in texts])

    async def _embed(self, reqs: list[dict]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(reqs), self.batch_size):
            out.extend(await self._call(reqs[i:i + self.batch_size]))
        return out

    async def _call(self, batch: list[dict]) -> list[list[float]]:
        url = f"{self.base_url}/{self.model}:batchEmbedContents"
        delay = 2.0
        for attempt in range(1, 5):
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as s:
                    async with s.post(url, json={"requests": batch},
                                      headers={"x-goog-api-key": self.api_key}) as r:
                        if r.status != 200:
                            text = await r.text()
                            if r.status in _RETRY and attempt < 4:
                                log.warning("gemini embeddings -> %s; retrying", r.status)
                                await asyncio.sleep(delay); delay *= 2
                                continue
                            raise RuntimeError(f"gemini embedding failed ({r.status}): {text[:500]}")
                        data = await r.json()
            except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, asyncio.TimeoutError):
                if attempt < 4:
                    await asyncio.sleep(delay); delay *= 2
                    continue
                raise
            return [l2_normalize(e["values"]) for e in data.get("embeddings", [])]
        raise RuntimeError("unreachable")
