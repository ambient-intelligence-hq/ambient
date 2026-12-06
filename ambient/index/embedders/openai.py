"""OpenAI-compatible ``/embeddings`` (OpenAI, OpenRouter, vLLM, TEI, gateways).

Multimodal documents use OpenRouter's shape: one input item per document,
``{"content": [{"type": "text", ...}, {"type": "image_url", ...}, ...]}``,
which yields one joint vector per item.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional, Sequence

import aiohttp

from ambient.index.embedders.base import l2_normalize, model_info
from ambient.index.types import MMDoc
from ambient.llm import _record_usage

log = logging.getLogger(__name__)
_RETRY = {408, 429, 500, 502, 503, 504, 529}


class OpenAICompatibleEmbedder:
    def __init__(self, *, model: str, base_url: str, api_key: Optional[str],
                 dimensions: Optional[int] = None, batch_size: int = 8) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or ""
        self.dimensions = dimensions
        self.batch_size = max(1, batch_size)
        self.info = model_info(model, dimensions)

    def _doc_input(self, d: MMDoc):
        text = (self.info.document_prompt or "") + (d.text or "")
        if self.info.takes_images and d.frames:
            parts = []
            if text.strip():
                parts.append({"type": "text", "text": text})
            for f in d.frames:
                if f.frame_url:
                    parts.append({"type": "image_url", "image_url": {"url": f.frame_url}})
            return {"content": parts}
        return text or " "

    async def embed_documents(self, docs: Sequence[MMDoc]) -> list[list[float]]:
        return await self._embed([self._doc_input(d) for d in docs])

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        q = self.info.query_prompt or ""
        return await self._embed([(q + t) or " " for t in texts])

    async def _embed(self, inputs: list) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(inputs), self.batch_size):
            out.extend(await self._call(inputs[i:i + self.batch_size]))
        return out

    async def _call(self, batch: list) -> list[list[float]]:
        # OpenRouter rejects a batch that mixes plain strings with {"content": [...]}
        # items (400 invalid_union), so wrap strings when any item is multimodal.
        if any(isinstance(x, dict) for x in batch):
            batch = [x if isinstance(x, dict) else {"content": [{"type": "text", "text": x}]} for x in batch]
        body = {"model": self.model, "input": batch, "encoding_format": "float"}
        if self.dimensions:
            body["dimensions"] = int(self.dimensions)
        delay = 2.0
        for attempt in range(1, 5):
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as s:
                    async with s.post(f"{self.base_url}/embeddings", json=body,
                                      headers={"Authorization": f"Bearer {self.api_key}"}) as r:
                        if r.status != 200:
                            text = await r.text()
                            if r.status in _RETRY and attempt < 4:
                                log.warning("embeddings %s -> %s; retrying", self.model, r.status)
                                await asyncio.sleep(delay); delay *= 2
                                continue
                            raise RuntimeError(f"embedding call failed ({r.status}): {text[:500]}")
                        data = await r.json()
            except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, asyncio.TimeoutError):
                if attempt < 4:
                    await asyncio.sleep(delay); delay *= 2
                    continue
                raise
            if "data" not in data:
                raise RuntimeError(f"embedding response without data: {str(data)[:300]}")
            _record_usage(self.model, data.get("usage"))
            rows = sorted(data["data"], key=lambda r: r.get("index", 0))
            return [l2_normalize(r["embedding"]) for r in rows]
        raise RuntimeError("unreachable")
