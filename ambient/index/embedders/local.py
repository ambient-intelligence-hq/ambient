"""In-process embeddings with sentence-transformers (EmbeddingGemma 2 and other
open checkpoints). Optional dependency: ``pip install sentence-transformers``."""
from __future__ import annotations

import asyncio
import base64
import io
from typing import Optional, Sequence

from ambient.index.embedders.base import l2_normalize, model_info, split_data_url
from ambient.index.types import MMDoc


class LocalEmbedder:
    def __init__(self, *, model: str, dimensions: Optional[int] = None, batch_size: int = 8) -> None:
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError("EMBEDDING_PROVIDER=local needs `sentence-transformers` installed") from exc
        self._st = SentenceTransformer(model, truncate_dim=dimensions)
        self.info = model_info(model, dimensions or self._st.get_sentence_embedding_dimension())
        self.batch_size = batch_size

    def _doc(self, d: MMDoc):
        text = (self.info.document_prompt or "") + (d.text or "")
        if not (self.info.takes_images and d.frames):
            return text
        from PIL import Image
        images = []
        for f in d.frames:
            if f.frame_url and f.frame_url.startswith("data:"):
                _, data = split_data_url(f.frame_url)
                images.append(Image.open(io.BytesIO(base64.b64decode(data))).convert("RGB"))
        return {"text": text, "image": images} if images else text

    async def embed_documents(self, docs: Sequence[MMDoc]) -> list[list[float]]:
        items = [self._doc(d) for d in docs]
        vecs = await asyncio.to_thread(self._st.encode, items, batch_size=self.batch_size)
        return [l2_normalize(v) for v in vecs]

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        q = self.info.query_prompt or ""
        vecs = await asyncio.to_thread(self._st.encode, [q + t for t in texts], batch_size=self.batch_size)
        return [l2_normalize(v) for v in vecs]
