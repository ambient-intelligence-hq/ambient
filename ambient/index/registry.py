"""Factories for every pluggable piece, keyed by provider name, plus the
resolution of an ingest's ``IndexConfig`` (override -> collection -> settings)."""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

from ambient.config import settings
from ambient.index.types import IndexConfig

log = logging.getLogger(__name__)

DEFAULT_COLLECTION = "default"

# Collection-level keys a caller may set, and which of them an ingest may override.
COLLECTION_INDEX_KEYS = ("segmenter", "segment_seconds", "segment_max_seconds", "segment_instruction", "segment_thinking",
                         "segment_fields", "segment_task", "segment_task_fields", "segment_votes", "segment_return",
                         "transcribe", "embedding_provider", "embedding_model",
                         "embedding_dimensions", "embedding_input", "embedding_frames_only",
                         "rerank_provider", "rerank_model")
SEGMENTERS = ("fixed", "shots", "vlm", "tempora_modal", "tempora_glm")
SEGMENT_VOTES = (1, 3)
MAX_TASK_FIELDS = 4
_FIELD = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
EMBEDDING_INPUTS = ("frames", "text")
INGEST_OVERRIDE_KEYS = ("segmenter", "segment_seconds", "segment_max_seconds", "segment_instruction", "segment_thinking",
                        "segment_fields", "segment_task", "segment_task_fields", "segment_votes", "segment_return",
                        "transcribe")


def check_index_values(index: dict[str, Any]) -> Optional[str]:
    """Why these index settings (a collection's, or one file's overrides) cannot be used, or None."""
    from ambient.index.task_line import TASK_MODES
    seg = index.get("segmenter")
    if seg is not None and seg not in SEGMENTERS:
        return f"index.segmenter must be one of {', '.join(SEGMENTERS)}"
    task = index.get("segment_task")
    if task is not None and task not in TASK_MODES:
        return f"index.segment_task must be one of {', '.join(TASK_MODES)}"
    votes = index.get("segment_votes")
    if votes is not None and (isinstance(votes, bool) or not isinstance(votes, (int, float))
                              or votes not in SEGMENT_VOTES):
        return f"index.segment_votes must be one of {', '.join(map(str, SEGMENT_VOTES))}"
    tf = index.get("segment_task_fields")
    if tf is not None and (not isinstance(tf, (list, tuple)) or not 1 <= len(tf) <= MAX_TASK_FIELDS
                           or not all(isinstance(f, str) and _FIELD.fullmatch(f) for f in tf)):
        return (f"index.segment_task_fields must be a list of 1 to {MAX_TASK_FIELDS} metadata field names "
                "(letters, digits, _ . -)")
    if index.get("segment_return") is not None and not isinstance(index["segment_return"], bool):
        return "index.segment_return must be true or false"
    ei = index.get("embedding_input")
    if ei is not None and ei not in EMBEDDING_INPUTS:
        return (f"index.embedding_input must be one of {', '.join(EMBEDDING_INPUTS)} "
                "(video input is not supported yet)")
    return None


def embedding_provider() -> str:
    return (settings.embedding_provider or settings.embedding_client or "openai").lower()


def default_index_settings() -> dict[str, Any]:
    return {
        "segmenter": settings.segmenter,
        "segment_seconds": settings.segment_seconds,
        "segment_max_seconds": settings.segment_max_seconds,
        "segment_instruction": settings.segmenter_instruction,
        "segment_thinking": settings.segmenter_thinking,
        "segment_fields": ["label", "caption", "on_screen_text"],
        "segment_task": None,           # None = the segmenter's default (see task_line.mode_for)
        "segment_task_fields": None,    # None = the video's own task
        "segment_votes": 1,
        "segment_return": True,
        "transcribe": settings.transcriber != "none",
        "embedding_provider": embedding_provider(),
        "embedding_model": settings.embedding_model,
        "embedding_dimensions": settings.embedding_dimension or None,
        "embedding_input": settings.embedding_input,
        "embedding_frames_only": settings.embedding_frames_only,
        "rerank_provider": settings.rerank_provider,
        "rerank_model": settings.rerank_model,
    }


def collection_index(collection: Optional[dict]) -> dict[str, Any]:
    merged = default_index_settings()
    for k, v in ((collection or {}).get("index") or {}).items():
        if k in COLLECTION_INDEX_KEYS and v is not None:
            merged[k] = v
    return merged


def capabilities() -> dict[str, Any]:
    """What this engine is configured to run, so a UI offers only working choices.
    Endpoints and keys are engine-wide settings; only names and flags are returned."""
    from ambient.index.embedders.base import _catalog, model_info
    from ambient.index.segmenters import DEFAULT_INSTRUCTION
    segmenters = [
        {"id": "fixed", "available": True, "provides_captions": False},
        {"id": "shots", "available": True, "provides_captions": False},
        {"id": "vlm", "available": bool(settings.segmenter_base_url and settings.segmenter_model),
         "provides_captions": True, "model": settings.segmenter_model},
        {"id": "tempora_modal", "available": bool(settings.segmenter_base_url), "provides_captions": True},
    ]
    for seg in segmenters:
        if not seg["available"]:
            seg["reason"] = "SEGMENTER_BASE_URL and SEGMENTER_MODEL are not set" if seg["id"] == "vlm" \
                else "SEGMENTER_BASE_URL is not set"
    from ambient.index.segmenters import tempora_glm
    from ambient.index.task_line import TASK_MODES, mode_for
    why_not = tempora_glm.available()
    # It always sends the wording it was trained with, and can vote over several answers.
    segmenters.append({"id": "tempora_glm", "available": why_not is None, "provides_captions": True,
                       "model": settings.tempora_glm_model, "fixed_instruction": True,
                       "fields": ["label", "caption"], "votes": list(SEGMENT_VOTES), "can_report_return": True,
                       **({"reason": why_not} if why_not else {})})
    for seg in segmenters:
        seg["default_task"] = mode_for(seg["id"], None)
    default_model = settings.embedding_model
    info = model_info(default_model, settings.embedding_dimension or None)
    stt_ready = settings.transcriber != "none" and bool(settings.stt_api_key or settings.openai_api_key)
    rerank = (settings.rerank_provider or "").lower()
    return {
        "segmenters": segmenters,
        "segment_task_modes": list(TASK_MODES),
        "default_instruction": settings.segmenter_instruction or DEFAULT_INSTRUCTION,
        "embedding": {
            "provider": embedding_provider(), "model": default_model, "dimensions": info.dims,
            "takes_images": info.takes_images, "inputs": list(EMBEDDING_INPUTS),
            # Other models this engine knows the capabilities of; they are reachable only
            # through the same provider and key as the default.
            "known_models": [{"model": name, "dims": spec.get("dims"),
                              "takes_images": "image" in (spec.get("modalities") or [])}
                             for name, spec in sorted(_catalog().items())],
        },
        "caption": {"model": settings.caption_model},
        "transcribe": {"available": stt_ready, "model": settings.stt_model if stt_ready else None},
        "rerank": {"available": rerank not in ("", "none", "off"), "provider": rerank or None,
                   "model": settings.rerank_model if rerank not in ("", "none", "off") else None},
        "collection_keys": list(COLLECTION_INDEX_KEYS), "ingest_override_keys": list(INGEST_OVERRIDE_KEYS),
        "index_concurrency": settings.index_concurrency,  # videos indexed at once per worker
    }


def resolve_index_config(collection: Optional[dict], override: Optional[dict] = None) -> IndexConfig:
    merged = collection_index(collection)
    for k, v in (override or {}).items():
        if k in INGEST_OVERRIDE_KEYS and v is not None:
            merged[k] = v
    return IndexConfig.from_dict(merged)


# ------------------------------------------------------------------ builders
def build_segmenter(cfg: IndexConfig):
    from ambient.index.segmenters import FixedSegmenter, ShotSegmenter, VLMSegmenter
    name = (cfg.segmenter or "fixed").lower()
    if name == "fixed":
        return FixedSegmenter(cfg.segment_seconds)
    if name == "shots":
        return ShotSegmenter(max_s=cfg.segment_seconds)
    if name in ("vlm", "tempora"):
        return VLMSegmenter(model=settings.segmenter_model, base_url=settings.segmenter_base_url,
                            api_key=settings.segmenter_api_key, input=settings.segmenter_input,
                            fps=settings.segmenter_fps, window_s=settings.segmenter_window_s,
                            overlap_s=settings.segmenter_overlap_s, max_dim=settings.segmenter_max_dim)
    if name == "tempora_modal":
        from ambient.index.segmenters.tempora import TemporaModalSegmenter
        return TemporaModalSegmenter(base_url=settings.segmenter_base_url or "", api_key=settings.segmenter_api_key,
                                     window_s=settings.segmenter_window_s, overlap_s=settings.segmenter_overlap_s,
                                     concurrency=settings.segmenter_concurrency)
    if name == "tempora_glm":
        from ambient.index.segmenters.tempora_glm import TemporaGLMSegmenter
        return TemporaGLMSegmenter(model=settings.tempora_glm_model or "", api_key=settings.tempora_glm_api_key or "",
                                   base_url=settings.tempora_glm_base_url, votes=cfg.segment_votes,
                                   concurrency=settings.tempora_glm_concurrency,
                                   decode_concurrency=settings.tempora_glm_decode_concurrency,
                                   describe="caption" in cfg.segment_fields, report_return=cfg.segment_return)
    raise ValueError(f"unknown segmenter {cfg.segmenter!r} ({' | '.join(SEGMENTERS)})")


def build_captioner():
    from ambient.index.captioner import LLMCaptioner
    return LLMCaptioner(model=settings.caption_model, base_url=settings.caption_base_url,
                        api_key=settings.caption_api_key,
                        frames_per_segment=settings.caption_frames_per_segment,
                        batch_size=settings.caption_batch_size, max_dim=settings.caption_max_dim,
                        concurrency=settings.caption_concurrency, span_s=settings.rollup_span_s)


def build_transcriber(enabled: bool = True):
    from ambient.index.transcriber import NoTranscriber, OpenAITranscriber
    if not enabled or settings.transcriber == "none":
        return NoTranscriber()
    key = settings.stt_api_key or settings.openai_api_key
    return OpenAITranscriber(model=settings.stt_model, base_url=settings.stt_base_url, api_key=key)


_EMBEDDERS: dict[tuple, Any] = {}


def build_embedder(provider: Optional[str] = None, model: Optional[str] = None,
                   dimensions: Optional[int] = None):
    provider = (provider or embedding_provider()).lower()
    model = model or settings.embedding_model
    key = (provider, model, dimensions)
    if key in _EMBEDDERS:
        return _EMBEDDERS[key]
    base = settings.embedding_base_url or settings.embedding_service_base_url
    api_key = settings.embedding_api_key or settings.embedding_service_api_key
    if provider in ("openai", "openrouter", "vllm", "tei"):
        from ambient.index.embedders.openai import OpenAICompatibleEmbedder
        emb = OpenAICompatibleEmbedder(model=model, base_url=base, api_key=api_key, dimensions=dimensions,
                                       batch_size=settings.embedding_batch_size)
    elif provider in ("gemini", "google"):
        from ambient.index.embedders.gemini import GeminiEmbedder
        emb = GeminiEmbedder(model=model, api_key=api_key, base_url=base, dimensions=dimensions,
                             batch_size=settings.embedding_batch_size)
    elif provider == "local":
        from ambient.index.embedders.local import LocalEmbedder
        emb = LocalEmbedder(model=model, dimensions=dimensions, batch_size=settings.embedding_batch_size)
    elif provider == "hash":
        from ambient.index.embedders.hash import HashEmbedder
        emb = HashEmbedder(dimensions=dimensions)
    else:
        raise ValueError(f"unknown embedding provider {provider!r} (openai | gemini | local | hash)")
    _EMBEDDERS[key] = emb
    return emb


def embedder_for(index_settings: dict[str, Any]):
    return build_embedder(index_settings.get("embedding_provider"), index_settings.get("embedding_model"),
                          index_settings.get("embedding_dimensions"))


def build_reranker(provider: Optional[str] = None, model: Optional[str] = None):
    provider = (provider or settings.rerank_provider or "").lower()
    if provider in ("", "none", "off"):
        return None
    from ambient.index.rerankers import HTTPReranker, LLMReranker
    if provider in ("http", "cohere", "jina", "voyage", "tei", "vllm"):
        return HTTPReranker(model=model or settings.rerank_model or "", base_url=settings.rerank_base_url or "",
                            api_key=settings.rerank_api_key)
    if provider == "llm":
        return LLMReranker(model=model or settings.rerank_model, base_url=settings.rerank_base_url,
                           api_key=settings.rerank_api_key)
    if provider in ("decisions", "decisions_text"):
        from ambient.index.rerankers import DecisionsReranker
        return DecisionsReranker(model=model or settings.rerank_model or "", base_url=settings.rerank_base_url,
                                 api_key=settings.rerank_api_key, frames=provider == "decisions")
    raise ValueError(f"unknown rerank provider {provider!r} (http | llm | decisions | decisions_text | none)")


async def build_index(backend: Optional[str] = None):
    """The SegmentIndex: Postgres (pgvector) on the server, SQLite locally.
    ``auto`` uses Postgres when the vector extension can be enabled, else SQLite."""
    backend = (backend or settings.index_backend or "auto").lower()
    if backend in ("postgres", "auto"):
        from ambient.index.store.postgres import PostgresSegmentIndex
        idx = PostgresSegmentIndex(settings.database_url)
        try:
            await idx.connect()
            log.info("index backend: postgres (keyword search: %s)", idx.bm25)
            return idx
        except Exception as exc:  # noqa: BLE001
            await idx.close()
            if backend == "postgres":
                raise
            log.warning("index: Postgres unavailable for the index (%s); falling back to SQLite at %s",
                        str(exc).splitlines()[0][:200], settings.index_sqlite_path)
    from ambient.index.store.sqlite import SqliteSegmentIndex
    idx = SqliteSegmentIndex(settings.index_sqlite_path)
    await idx.connect()
    log.info("index backend: sqlite (%s)", settings.index_sqlite_path)
    return idx


async def ensure_default_collection(index) -> dict:
    from ambient.index.store.base import now
    rec = await index.get_collection(DEFAULT_COLLECTION)
    if rec is None:
        ts = now()
        rec = await index.put_collection({"id": DEFAULT_COLLECTION, "name": DEFAULT_COLLECTION, "index": {},
                                          "created_at": ts, "updated_at": ts})
    return rec


async def resolve_collection(index, id_or_name: Optional[str]) -> Optional[dict]:
    if not id_or_name:
        return await ensure_default_collection(index)
    return await index.get_collection(id_or_name)
