"""Deterministic bag-of-words hashing embedder for tests and offline smoke runs.
Not semantic: it only rewards shared words."""
from __future__ import annotations

import hashlib
import re
from typing import Optional, Sequence

from ambient.index.embedders.base import l2_normalize, model_info
from ambient.index.types import MMDoc

_TOKEN = re.compile(r"[a-z0-9]+")


class HashEmbedder:
    def __init__(self, *, model: str = "hash", dimensions: Optional[int] = None) -> None:
        self.info = model_info("hash", dimensions or 64)
        self.dims = self.info.dims

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self.dims
        for tok in _TOKEN.findall((text or "").lower()):
            h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
            v[h % self.dims] += 1.0 if (h >> 8) % 2 else -1.0
        if not any(v):
            v[0] = 1.0
        return l2_normalize(v)

    async def embed_documents(self, docs: Sequence[MMDoc]) -> list[list[float]]:
        return [self._vec(d.text or "") for d in docs]

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]
