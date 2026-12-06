from __future__ import annotations

import json
import logging
import math
from functools import lru_cache
from typing import Optional, Protocol, Sequence

from ambient.config import settings
from ambient.index.types import EmbeddingModelInfo, MMDoc

log = logging.getLogger(__name__)


class Embedder(Protocol):
    info: EmbeddingModelInfo

    async def embed_documents(self, docs: Sequence[MMDoc]) -> list[list[float]]: ...

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]: ...


@lru_cache(maxsize=1)
def _catalog() -> dict:
    try:
        with open(settings.embedding_models_file) as f:
            return {k: v for k, v in json.load(f).items() if not k.startswith("_")}
    except Exception as exc:  # noqa: BLE001
        log.warning("could not read %s: %s", settings.embedding_models_file, exc)
        return {}


def model_info(model: str, dims: Optional[int] = None) -> EmbeddingModelInfo:
    """Capabilities for ``model`` from embedding_models.json (exact, then substring).
    Unknown models are treated as text-only with a warning."""
    cat = _catalog()
    entry = cat.get(model)
    if entry is None:
        m = model.lower()
        for key in sorted(cat, key=len, reverse=True):
            if key.lower() in m:
                entry = cat[key]
                break
    if entry is None:
        log.warning("embedding model %r not in embedding_models.json; treating it as text-only", model)
        entry = {"dims": dims or 0, "modalities": ["text"]}
    return EmbeddingModelInfo(
        model=model, dims=int(dims or entry.get("dims") or 0),
        modalities=frozenset(entry.get("modalities") or ["text"]),
        interleaved=bool(entry.get("interleaved", False)),
        max_tokens=int(entry.get("max_tokens") or 8192),
        max_frames=entry.get("max_frames"), max_video_s=entry.get("max_video_s"),
        query_prompt=entry.get("query_prompt"), document_prompt=entry.get("document_prompt"),
    )


def l2_normalize(v: Sequence[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [float(x) / n for x in v]


def split_data_url(url: str) -> tuple[str, str]:
    """('image/jpeg', '<base64>') from a data URL."""
    head, _, data = url.partition(",")
    mime = head[5:].split(";")[0] if head.startswith("data:") else "image/jpeg"
    return mime or "image/jpeg", data
