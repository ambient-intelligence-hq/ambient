"""Video index REST API: collections, imports, search, moments.

See docs/video-index-api.md. Moment ids contain '@', so they travel as query
or body values, never as path segments.
"""
from __future__ import annotations

import asyncio
import json
import logging
import statistics
import time
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from ambient.index import media
from ambient.index.registry import (COLLECTION_INDEX_KEYS, DEFAULT_COLLECTION, capabilities, check_index_values,
                                    collection_index, resolve_collection)
from ambient.index.search import SearchError
from ambient.index.store.base import (annotation_view, check_layer, clean_annotations, clean_source,
                                      new_id, now)
from ambient.index.types import SearchQuery, error_text, parse_moment_id
from ambient.index.tables import TablesError
from ambient.server import media_urls, spend, tables, thumbnails, usage_log
from ambient.server.file_cleanup import purge_file
from ambient.server.import_sources import check_import_source
from ambient.server.auth import require_api_key
from ambient.server.errors import APIError, bad_request, conflict, not_found
from ambient.server.indexing import metadata_summary
from ambient.server.scope import (VISIBILITIES, check_collection, check_file, check_files, is_public,
                                  public_only, require_scope_allows)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", dependencies=[Depends(require_api_key), Depends(require_scope_allows)])


def _broker(request: Request):
    return getattr(request.app.state, "broker", None)

_PINNED = ("segmenter", "segment_seconds", "embedding_provider", "embedding_model", "embedding_dimensions")


def _index(request: Request):
    idx = getattr(request.app.state, "index", None)
    if idx is None:
        raise APIError(503, "index_disabled", "the video index is disabled (INDEX_ENABLED=false)")
    return idx


def _clean_index(body_index: Any) -> dict:
    if body_index is None:
        return {}
    if not isinstance(body_index, dict):
        raise bad_request("index must be an object")
    unknown = [k for k in body_index if k not in COLLECTION_INDEX_KEYS]
    if unknown:
        raise bad_request(f"unknown index settings: {', '.join(unknown)}",
                          {"allowed": list(COLLECTION_INDEX_KEYS)})
    problem = check_index_values(body_index)
    if problem:
        raise bad_request(problem)
    return {k: v for k, v in body_index.items()}


# What a collection says about itself: shown to people browsing it.
_TEXT_DETAILS = {"description": 2000, "licence": 300, "attribution": 300, "source_url": 500}
_MAX_SAMPLE_QUESTIONS, _MAX_QUESTION_CHARS = 10, 300


def _clean_details(body: dict) -> dict:
    """The visibility and descriptive fields present in ``body``, validated."""
    out: dict[str, Any] = {}
    if "visibility" in body:
        if body["visibility"] not in VISIBILITIES:
            raise bad_request(f"visibility must be one of {', '.join(VISIBILITIES)}")
        out["visibility"] = body["visibility"]
    for key, limit in _TEXT_DETAILS.items():
        if key not in body:
            continue
        value = body[key]
        if value is None:
            value = ""
        if not isinstance(value, str) or len(value) > limit:
            raise bad_request(f"{key} must be text of at most {limit} characters")
        out[key] = value.strip()
    url = out.get("source_url")
    if url and not url.startswith(("https://", "http://")):
        raise bad_request("source_url must start with https:// or http://")
    if "sample_questions" in body:
        qs = body["sample_questions"] or []
        if (not isinstance(qs, list) or len(qs) > _MAX_SAMPLE_QUESTIONS
                or not all(isinstance(q, str) and len(q) <= _MAX_QUESTION_CHARS for q in qs)):
            raise bad_request(f"sample_questions must be a list of at most {_MAX_SAMPLE_QUESTIONS} "
                              f"questions of at most {_MAX_QUESTION_CHARS} characters")
        out["sample_questions"] = [q.strip() for q in qs if q.strip()]
    return out


def _details_view(rec: dict) -> dict:
    return {"visibility": "public" if is_public(rec) else "private",
            **{k: rec.get(k) or "" for k in _TEXT_DETAILS},
            "sample_questions": rec.get("sample_questions") or []}


async def _collection_view(request: Request, rec: dict) -> dict:
    store = request.app.state.store
    by_status = await store.count_files_by_status("collection_id", rec["id"])
    videos = await _index(request).list_videos(rec["id"])
    return {
        "type": "collection", "id": rec["id"], "name": rec.get("name"),
        **_details_view(rec),
        "index": collection_index(rec),
        "counts": {"files": sum(by_status.values()), "indexed": by_status.get("ready", 0),
                   "failed": by_status.get("failed", 0),
                   "pending": by_status.get("pending", 0) + by_status.get("processing", 0),
                   "duration_s": round(sum(v.get("duration_s") or 0 for v in videos), 1)},
        "created_at": rec.get("created_at"), "updated_at": rec.get("updated_at"),
    }


# ------------------------------------------------------------- collections
@router.post("/collections", status_code=201)
async def create_collection(request: Request, body: dict[str, Any] = Body(...)) -> dict:
    idx = _index(request)
    name = (body.get("name") or "").strip()
    if not name:
        raise bad_request("name is required")
    if await idx.get_collection(name):
        raise conflict(f"a collection named {name!r} already exists")
    ts = now()
    rec = {"id": new_id("col"), "name": name, "index": _clean_index(body.get("index")),
           "has_credentials": bool(body.get("credentials")), **_clean_details(body),
           "created_at": ts, "updated_at": ts}
    await idx.put_collection(rec)
    return await _collection_view(request, rec)


@router.get("/collections")
async def list_collections(request: Request,
                           visibility: Optional[str] = Query(None, pattern="^(private|public)$")) -> dict:
    idx = _index(request)
    if public_only(request):
        visibility = "public"
    cols = [c for c in await idx.list_collections()
            if visibility is None or is_public(c) == (visibility == "public")]
    return {"data": [await _collection_view(request, c) for c in cols], "has_more": False}


async def _get_collection_or_404(request: Request, collection_id: str) -> dict:
    rec = await _index(request).get_collection(collection_id)
    if rec is None:
        raise not_found("collection", collection_id)
    check_collection(request, rec)
    return rec


@router.get("/collections/{collection_id}")
async def get_collection(collection_id: str, request: Request) -> dict:
    rec = await _get_collection_or_404(request, collection_id)
    view = await _collection_view(request, rec)
    files = await request.app.state.store.find_files(collection_id=rec["id"], limit=100000)
    view["stage_timings"] = _stage_timings(files)
    return view


def _stage_timings(files: list[dict]) -> dict[str, Any]:
    """Median seconds per pipeline timing key over the collection's indexed videos."""
    per_key: dict[str, list[float]] = {}
    for f in files:
        if f.get("index_status") != "ready":
            continue
        for k, v in (f.get("index_timings") or {}).items():
            if isinstance(v, (int, float)):
                per_key.setdefault(k, []).append(float(v))
    n = sum(1 for f in files if f.get("index_status") == "ready" and f.get("index_timings"))
    return {"videos": n, "median_s": {k: round(statistics.median(v), 2) for k, v in sorted(per_key.items())}}


@router.patch("/collections/{collection_id}")
async def update_collection(collection_id: str, request: Request, body: dict[str, Any] = Body(...)) -> dict:
    idx = _index(request)
    rec = await _get_collection_or_404(request, collection_id)
    details = _clean_details(body)
    new_index = {**(rec.get("index") or {}), **_clean_index(body.get("index"))}
    before, after = collection_index(rec), collection_index({**rec, "index": new_index})
    changed = [k for k in _PINNED if before.get(k) != after.get(k)]
    files = await request.app.state.store.find_files(collection_id=rec["id"])
    if changed and files and not body.get("reindex"):
        raise conflict(f"changing {', '.join(changed)} needs a re-index of {len(files)} files; "
                       "send \"reindex\": true", {"changed": changed})
    if body.get("name"):
        rec["name"] = body["name"].strip()
    rec.update(details)
    rec["index"] = new_index
    rec["updated_at"] = now()
    await idx.put_collection(rec)
    if changed and files and body.get("reindex"):
        await _reindex(request, rec, None)
    return await _collection_view(request, rec)


@router.delete("/collections/{collection_id}")
async def delete_collection(collection_id: str, request: Request,
                            delete_files: bool = Query(False)) -> dict:
    idx = _index(request)
    rec = await _get_collection_or_404(request, collection_id)
    if rec["id"] == DEFAULT_COLLECTION:
        raise bad_request("the default collection cannot be deleted")
    store = request.app.state.store
    files = await store.find_files(collection_id=rec["id"], limit=100000)
    await tables.remove(rec)
    if delete_files:
        await idx.delete_collection(rec["id"])
        for f in files:
            gone = await store.delete_file(f["video_id"])
            if gone is not None:
                await purge_file(idx, {"video_id": f["video_id"], **gone})
        return {"type": "collection_deleted", "id": rec["id"], "files": len(files),
                "files_deleted": True, "reindexed": False}
    # Keep the videos: they move to the default collection. When both collections
    # embed with the same model the index entries move with them and nothing is
    # redone. Otherwise the vectors would not match the default collection's
    # queries, so those videos are indexed again.
    default = await idx.get_collection(DEFAULT_COLLECTION)
    same_model = _embedding_recipe(rec) == _embedding_recipe(default)
    await idx.delete_collection(rec["id"], move_segments_to=DEFAULT_COLLECTION if same_model else None)
    for f in files:
        if same_model:
            await store.update_file(f["video_id"], lambda r: {**r, "collection_id": DEFAULT_COLLECTION})
        else:
            await store.update_file(f["video_id"], lambda r: {**r, "collection_id": DEFAULT_COLLECTION,
                                                               "index_status": "pending", "index_attempts": 0, "index_fetch_waits": 0})
            await request.app.state.ingest.enqueue(f["video_id"], job="index")
    return {"type": "collection_deleted", "id": rec["id"], "files": len(files),
            "files_deleted": False, "reindexed": bool(files) and not same_model}


def _embedding_recipe(collection: Optional[dict]) -> dict:
    return {k: v for k, v in collection_index(collection).items() if k.startswith("embedding_")}


async def _reindex(request: Request, rec: dict, file_ids: Optional[list[str]], only: Optional[str] = None) -> dict:
    await spend.require_imports_allowed(_broker(request))
    store, ingest = request.app.state.store, request.app.state.ingest
    files = await store.find_files(collection_id=rec["id"], limit=100000)
    if file_ids:
        files = [f for f in files if f["video_id"] in set(file_ids)]
    if only == "summaries":
        # Only the summaries are written again, from the steps already stored.
        ready = [f for f in files if f.get("index_status") == "ready"]
        for f in ready:
            await ingest.enqueue(f["video_id"], job="summaries")
        return {"type": "summaries", "collection_id": rec["id"], "queued": len(ready)}
    if only is not None:
        raise APIError(400, "bad_request", '"only" can be "summaries"')
    for f in files:
        await store.update_file(f["video_id"], lambda r: {**r, "index_status": "pending", "index_attempts": 0, "index_fetch_waits": 0,
                                                           "index_error": None, "index_stages": {}})
        await ingest.enqueue(f["video_id"], job="index")
    return {"type": "reindex", "collection_id": rec["id"], "queued": len(files)}


@router.post("/collections/{collection_id}/reindex")
async def reindex_collection(collection_id: str, request: Request,
                             body: Optional[dict[str, Any]] = Body(None)) -> dict:
    rec = await _get_collection_or_404(request, collection_id)
    return await _reindex(request, rec, (body or {}).get("file_ids"), (body or {}).get("only"))


@router.get("/collections/{collection_id}/videos")
async def collection_videos(collection_id: str, request: Request,
                            index_status: Optional[str] = Query(None, description="e.g. failed, ready, pending"),
                            q: Optional[str] = Query(None, description="substring of the filename or a metadata value"),
                            sort: str = Query("created", pattern="^(created|name)$"),
                            offset: int = Query(0, ge=0), limit: int = Query(100000, ge=1, le=100000)) -> dict:
    """The collection's videos with their index state, newest first (or by name).
    ``meta.<key>=<value>`` query parameters keep videos whose metadata matches
    exactly (e.g. ``meta.camera=cam_high``). ``facets`` summarises metadata values
    over all the collection's videos, unfiltered."""
    rec = await _get_collection_or_404(request, collection_id)
    store = request.app.state.store
    files = await store.find_files(collection_id=rec["id"], limit=100000)
    facets = metadata_summary([f.get("metadata") or {} for f in files])
    if index_status:
        wanted = {"pending", "processing"} if index_status == "indexing" else {index_status}
        files = [f for f in files if (f.get("index_status") or "none") in wanted]
    meta_eq = {k[5:]: v for k, v in request.query_params.items() if k.startswith("meta.") and len(k) > 5}
    if meta_eq:
        files = [f for f in files
                 if all(str((f.get("metadata") or {}).get(k)) == v for k, v in meta_eq.items())]
    if q:
        needle = q.lower()
        files = [f for f in files if needle in (f.get("filename") or "").lower()
                 or any(needle in str(v).lower() for v in (f.get("metadata") or {}).values())]
    if sort == "name":
        files.sort(key=lambda f: (f.get("filename") or "", f["video_id"]))
    total = len(files)
    page = files[offset:offset + limit]
    return {"data": [{"video_id": f["video_id"], "filename": f.get("filename"), "duration_s": f.get("duration"),
                      "metadata": f.get("metadata") or {}, "index_status": f.get("index_status"),
                      "index_stages": f.get("index_stages") or {}, "index_error": f.get("index_error"),
                      "index_warnings": f.get("index_warnings") or [],
                      "index_seconds": (f.get("index_timings") or {}).get("total"),
                      "segments_count": f.get("segments_count"), "import_id": f.get("import_id"),
                      "created_at": f.get("created_at")} for f in page],
            "total": total, "offset": offset, "has_more": offset + len(page) < total, "facets": facets}


# ------------------------------------------------------------------ imports
def _clean_hf_token(body: dict) -> None:
    """An import's own Hugging Face token (``hf_token``): optional, for hf://
    sources only. Used to list and download the source, never stored with the
    import; without it the engine's HF_TOKEN, if any, is used."""
    token = body.get("hf_token")
    if token is None or token == "":
        body.pop("hf_token", None)
        return
    if not isinstance(token, str) or not token.strip() or len(token.strip()) > 256 \
            or any(c.isspace() for c in token.strip()):
        raise bad_request("hf_token must be a Hugging Face access token")
    uri = body.get("uri")
    if not isinstance(uri, str) or not uri.strip().lower().startswith("hf://"):
        raise bad_request("hf_token is only for Hugging Face sources (hf://)")
    body["hf_token"] = token.strip()


async def _check_hf_token(body: dict) -> None:
    """Ask Hugging Face whose token ``hf_token`` is, so a wrong or expired token
    is named as such: for a gated dataset the Hub otherwise answers only that
    the dataset is gated."""
    token = body.get("hf_token")
    if not token:
        return
    try:
        from huggingface_hub import HfApi
    except ImportError:
        return  # no Hub client here; the import itself will say so
    try:
        await asyncio.to_thread(HfApi().whoami, token=token)
    except Exception as exc:  # noqa: BLE001
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (401, 403):
            raise APIError(400, "hf_token_refused", "Hugging Face refused the token: check that it is "
                           "a current token with read access", {"token_given": True}) from None
        # The check could not be made (network, rate limit): the import's own
        # requests will answer for the token.
        log.info("could not check a Hugging Face token: %s", type(exc).__name__)


@router.post("/imports", status_code=201)
async def create_import(request: Request, body: dict[str, Any] = Body(...)) -> dict:
    runner = request.app.state.imports
    if runner is None:
        raise APIError(503, "index_disabled", "the video index is disabled")
    if not isinstance(body.get("uri"), str) or not body["uri"].strip():
        raise bad_request("uri is required (file://, s3://, r2://, gs://, hf://, lerobot://)")
    if body.get("index") is not None:
        bad = [k for k in body["index"] if k.startswith("embedding_")]
        if bad:
            raise bad_request("the embedding model is set per collection, not per import", {"keys": bad})
        _clean_index(body["index"])
    if body.get("metadata") is not None and not isinstance(body["metadata"], dict):
        raise bad_request("metadata must be an object")
    check_import_source(body["uri"].strip())
    _clean_hf_token(body)
    await _check_hf_token(body)
    if not body.get("dry_run"):
        await spend.require_imports_allowed(_broker(request))
    try:
        rec = await runner.start(body)
    except LookupError:
        raise not_found("collection", str(body.get("collection_id")))
    except ValueError as exc:
        raise bad_request(str(exc))
    return await runner.view(rec)


@router.post("/imports/estimate")
async def estimate_import(request: Request, body: dict[str, Any] = Body(...)) -> dict:
    """Preview an import without saving anything: what the source holds (count,
    detected format, metadata values) and what indexing it would cost. ``index`` may
    carry any collection setting, so a recipe can be priced before its collection exists.
    Without a ``uri`` (uploads, YouTube links) pass ``durations`` to price those videos."""
    runner = request.app.state.imports
    if runner is None:
        raise APIError(503, "index_disabled", "the video index is disabled")
    has_uri = isinstance(body.get("uri"), str) and body["uri"].strip()
    if not has_uri and body.get("videos") is not None:
        videos, total = body.get("videos"), body.get("total_seconds")
        if not isinstance(videos, int) or isinstance(videos, bool) or not 0 <= videos <= 5_000_000:
            raise bad_request("videos must be a whole number from 0 to 5000000")
        if total is not None and (not isinstance(total, (int, float)) or isinstance(total, bool) or total < 0):
            raise bad_request("total_seconds must be a number of seconds")
    elif not has_uri and not isinstance(body.get("durations"), list):
        raise bad_request("uri (file://, s3://, r2://, gs://, hf://, lerobot://), durations "
                          "(seconds per video, null where unknown), or videos and total_seconds is required")
    elif not has_uri and len(body["durations"]) > 10000:
        raise bad_request("at most 10000 durations; for more, send videos and total_seconds")
    if has_uri:
        # A preview lists the source too, so it follows the same rule as an import.
        check_import_source(body["uri"].strip())
    _clean_hf_token(body)
    await _check_hf_token(body)
    _clean_index(body.get("index"))
    try:
        return await asyncio.wait_for(runner.preview(body), PREVIEW_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        raise APIError(504, "preview_timeout",
                       f"reading this source took over {PREVIEW_TIMEOUT_SECONDS:g} s, so there is no preview. "
                       "Narrow it to a folder or a file pattern, or start the import: it lists the "
                       "whole source in the background.") from None
    except LookupError:
        raise not_found("collection", str(body.get("collection_id")))
    except ValueError as exc:
        raise bad_request(str(exc))
    except (FileNotFoundError, PermissionError) as exc:
        raise bad_request(f"could not read the source: {error_text(exc)}")
    except ModuleNotFoundError as exc:
        # An optional package for this kind of source is not installed here.
        raise bad_request(
            f"this engine cannot read that source: the Python package "
            f"'{exc.name}' is not installed (install the 'index' extra)")
    except Exception as exc:
        hub = _hub_error(exc, token_given=bool(body.get("hf_token")))
        if hub:
            raise hub from exc
        raise


# Longer than a preview's own listing budget (indexing.PREVIEW_SECONDS), for
# the requests that come before and after the listing.
PREVIEW_TIMEOUT_SECONDS = 45.0


def _hub_error(exc: Exception, token_given: bool = False) -> Optional[APIError]:
    """A Hugging Face error as an answer the form can show, or None. The codes
    ``hf_gated``, ``hf_not_found`` and ``hf_token_refused`` tell a form that an
    import's own token (``hf_token``) may help."""
    try:
        from huggingface_hub.errors import (GatedRepoError, HfHubHTTPError,
                                            RepositoryNotFoundError, RevisionNotFoundError)
    except ImportError:
        return None
    details = {"token_given": token_given}
    if isinstance(exc, GatedRepoError):
        if token_given:
            return APIError(400, "hf_gated", "this Hugging Face dataset is gated and the token's account has "
                            "no access yet: accept the dataset's terms on huggingface.co with that account "
                            "(some datasets also wait for the owner's approval)", details)
        return APIError(400, "hf_gated", "this Hugging Face dataset is gated: accept its terms on "
                        "huggingface.co, then add a Hugging Face token from that account to this import "
                        "(or set HF_TOKEN on the engine)", details)
    if isinstance(exc, RepositoryNotFoundError):
        if token_given:
            return APIError(400, "hf_not_found", "no such Hugging Face dataset, or the token's account "
                            "cannot see it", details)
        return APIError(400, "hf_not_found", "no such Hugging Face dataset, or it is private: a Hugging "
                        "Face token from an account that can see it may help", details)
    if isinstance(exc, RevisionNotFoundError):
        return bad_request("that revision of the Hugging Face dataset does not exist")
    if isinstance(exc, HfHubHTTPError):
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (401, 403) and token_given:
            return APIError(400, "hf_token_refused", "Hugging Face refused the token: check that it is "
                            "a current token with read access", details)
        why = ("it is limiting requests; set HF_TOKEN on the engine for a higher limit" if status == 429
               else error_text(exc)[:300])
        return APIError(502, "source_error", f"Hugging Face did not answer: {why}")
    return None


@router.get("/index/capabilities")
async def index_capabilities(request: Request) -> dict:
    """What this engine can index and search with, for building recipe forms."""
    _index(request)
    return capabilities()


@router.get("/imports")
async def list_imports(request: Request) -> dict:
    runner = request.app.state.imports
    recs = await _index(request).list_imports()
    return {"data": [await runner.view(r) for r in recs], "has_more": False}


@router.get("/imports/{import_id}")
async def get_import(import_id: str, request: Request) -> dict:
    rec = await _index(request).get_import(import_id)
    if rec is None:
        raise not_found("import", import_id)
    return await request.app.state.imports.view(rec)


@router.post("/imports/{import_id}/cancel")
async def cancel_import(import_id: str, request: Request) -> dict:
    idx = _index(request)
    rec = await idx.get_import(import_id)
    if rec is None:
        raise not_found("import", import_id)
    if rec.get("status") in ("running", "estimated"):
        rec["status"] = "cancelled"
        rec["updated_at"] = now()
        await idx.put_import(rec)
    return await request.app.state.imports.view(rec)


# ------------------------------------------------------------------- search
def _search_error(exc: SearchError) -> APIError:
    status = 404 if exc.code == "not_found" else 409 if exc.code == "index_not_ready" else 400
    return APIError(status, exc.code, str(exc))


@router.post("/search")
async def search(request: Request, body: dict[str, Any] = Body(...)) -> dict:
    service = request.app.state.search
    if service is None:
        raise APIError(503, "index_disabled", "the video index is disabled")
    text = body.get("query")
    if not isinstance(text, str) or not text.strip():
        raise bad_request("query is required")
    video_ids = body.get("video_ids")
    time_range = body.get("time_range")
    if time_range is not None and (not video_ids or len(video_ids) != 1):
        raise bad_request("time_range needs exactly one video in video_ids")
    try:
        k = max(1, min(100, int(body.get("k") or 10)))
        level = int(body.get("level") or 0)
    except (TypeError, ValueError):
        raise bad_request("k and level must be integers")
    store = request.app.state.store
    collection_id = body.get("collection_id")
    pending = 0
    if collection_id:
        col = await _get_collection_or_404(request, collection_id)
        collection_id = col["id"]
        by = await store.count_files_by_status("collection_id", collection_id)
        pending = by.get("pending", 0) + by.get("processing", 0)
    elif video_ids and len(video_ids) == 1:
        rec = await store.get_file(video_ids[0])
        if rec is not None and rec.get("index_status") not in ("ready", None):
            raise APIError(409, "index_not_ready", f"video {video_ids[0]} is {rec.get('index_status')}")
    if video_ids:
        if not isinstance(video_ids, list) or not all(isinstance(v, str) for v in video_ids):
            raise bad_request("video_ids must be a list of video ids")
        await check_files(request, video_ids)
    group_by = body.get("group_by")
    if isinstance(group_by, str):
        group_by = [group_by]
    if group_by is not None and (not isinstance(group_by, list) or not all(isinstance(g, str) for g in group_by)):
        raise bad_request("group_by must be a metadata key or a list of keys")
    # Reranking is the one paid step in search: skip it while runs are refused.
    rerank = body.get("rerank")
    if rerank is not False and not await spend.paid_search_allowed(_broker(request)):
        rerank = False
    layers = body.get("annotation_layers")
    if isinstance(layers, str):
        layers = [layers]
    if layers is not None:
        try:
            layers = [check_layer(x) for x in layers] if isinstance(layers, list) else check_layer(layers)
        except ValueError as exc:
            raise bad_request(f"annotation_layers: {exc}")
    q = SearchQuery(text=text, collection_id=collection_id, video_ids=video_ids,
                    annotation_layers=tuple(layers) if layers else None,
                    time_range=tuple(time_range) if time_range else None, meta_filter=body.get("filter"),
                    k=k, level=level, rerank=rerank,
                    group_by=tuple(group_by) if group_by else None)
    who, started = usage_log.caller(request), time.monotonic()

    async def log_search(status: str, found: Optional[list] = None, cost: float = 0.0) -> None:
        await usage_log.record(store, mode="search", query=text, caller=who, collection_id=collection_id,
                               result_ids=[m.moment_id for m in found] if found is not None else None,
                               latency_ms=(time.monotonic() - started) * 1000, cost_usd=cost, status=status)

    try:
        moments = await service.search(q)
    except SearchError as exc:
        await log_search("error")
        raise _search_error(exc)
    except ValueError as exc:
        await log_search("error")
        raise bad_request(str(exc))
    rerank_cost = sum(float((m.why or {}).get("rerank_cost_usd") or 0) for m in moments)
    await spend.add(_broker(request), rerank_cost)
    await log_search("ok", moments, rerank_cost)
    return {"data": [_moment_out(m) for m in moments], "has_more": False, "pending_files": pending}


def _moment_out(m) -> dict:
    """A moment as the API returns it, with where its still image is served."""
    d = m.to_dict()
    d["thumbnail_url"] = f"/v1/files/{m.video_id}/thumbnail?t={thumbnails.thumb_time(m.start, m.end)}"
    return d


# ------------------------------------------------------------------ moments
@router.get("/moments")
async def get_moment(request: Request, id: str = Query(...)) -> dict:
    try:
        await check_file(request, parse_moment_id(id)[0])
        return await request.app.state.search.get_moment(id)
    except SearchError as exc:
        raise _search_error(exc)
    except ValueError as exc:
        raise bad_request(str(exc))


@router.get("/moments/frames")
async def moment_frames(request: Request, id: str = Query(...), n: int = Query(8, ge=1, le=32),
                        max_dim: int = Query(768, ge=64, le=1536)) -> dict:
    try:
        video_id, start, end = parse_moment_id(id)
    except ValueError as exc:
        raise bad_request(str(exc))
    rec = await request.app.state.store.get_file(video_id)
    await check_file(request, video_id, rec)
    # The same frames are asked for again each time a result is opened: keep a
    # few answers, and let the browser keep its copy.
    key = (video_id, round(start, 1), round(end, 1), n, max_dim)
    out = _frames_cache.get(key)
    if out is None:
        frames = await media.sample_frames(video_id, start, end, n, max_dim=max_dim,
                                           duration=(rec or {}).get("duration"))
        out = [{"t": f.timestamp, "url": f.frame_url} for f in frames]
        if out:
            _frames_cache[key] = out
            while len(_frames_cache) > _FRAMES_CACHE_MAX:
                _frames_cache.pop(next(iter(_frames_cache)))
    return JSONResponse({"moment_id": id, "frames": out},
                        headers={"Cache-Control": "private, max-age=3600"})


_frames_cache: dict[tuple, list] = {}
_FRAMES_CACHE_MAX = 32


@router.get("/files/{file_id}/thumbnail")
async def file_thumbnail(file_id: str, request: Request, t: Optional[float] = Query(None, ge=0)):
    """A still image of the video: its poster, or the frame at ``t`` seconds.

    Indexing writes the poster and one image per segment; those are served with
    no ffmpeg work. Another timestamp is rendered once and kept, for callers
    with full access only: in the public scope only the poster and the
    per-segment images exist."""
    rec = await request.app.state.store.get_file(file_id)
    if rec is None:
        raise not_found("file", file_id)
    await check_file(request, file_id, rec)
    # Thumbnails don't need the index: without one there are no segment images
    # to snap to, and the frame is rendered.
    index = getattr(request.app.state, "index", None)
    duration = rec.get("duration")
    at = thumbnails.poster_time(duration) if t is None else round(t, 1)
    if not await thumbnails._exists(file_id, at):
        # Not stored under that exact time: use the segment image next to it
        # (clients round times their own way) before rendering a new one.
        allowed = {thumbnails.poster_time(duration)}
        if index is not None:
            allowed.update(thumbnails.thumb_time(s.start, s.end)
                           for s in await index.list_segments(file_id, level=0))
        near = min(allowed, key=lambda a: abs(a - at))
        if abs(near - at) <= 0.11:
            at = near
        elif public_only(request):
            raise not_found("thumbnail", f"{file_id}@{at}")
    try:
        got = await thumbnails.get(file_id, at, duration)
    except Exception as exc:  # noqa: BLE001 - no source on this host, or no frame there
        log.info("no thumbnail for %s@%s: %s", file_id, at, exc)
        raise not_found("thumbnail", f"{file_id}@{at}")
    if "path" in got:
        return FileResponse(got["path"], media_type="image/jpeg",
                            headers={"Cache-Control": "private, max-age=86400"})
    collection = (await index.get_collection(rec["collection_id"])
                  if index is not None and rec.get("collection_id") else None)
    url = media_urls.public_url(got["key"]) if is_public(collection) else None
    if not url:
        url, _ = await media_urls.signed_url(got["key"])
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "private, max-age=600"})


@router.get("/files/{file_id}/segments")
async def file_segments(file_id: str, request: Request, level: Optional[int] = Query(None),
                        start: Optional[float] = Query(None), end: Optional[float] = Query(None)) -> dict:
    await check_file(request, file_id)
    segs = await _index(request).list_segments(file_id, level=level, start=start, end=end)
    return {"data": [{**s.to_dict(), "moment_id": f"{s.video_id}@{s.start:.1f}-{s.end:.1f}"} for s in segs],
            "has_more": False}


@router.get("/files/{file_id}/transcript")
async def file_transcript(file_id: str, request: Request, start: Optional[float] = Query(None),
                          end: Optional[float] = Query(None)) -> dict:
    await check_file(request, file_id)
    segs = await _index(request).list_segments(file_id, level=0, start=start, end=end)
    return {"video_id": file_id, "segments": [{"start": s.start, "end": s.end, "text": s.transcript}
                                              for s in segs if s.transcript]}


# -------------------------------------------------------------- annotations
# Text and data attached to a whole video, a time span or a point in it, kept
# in named layers (e.g. "dataset" for what a dataset ships with, or one layer
# per labelling pass). Search uses the text and returns it on each moment.
async def _file_or_404(request: Request, file_id: str) -> dict:
    rec = await request.app.state.store.get_file(file_id)
    if rec is None:
        raise not_found("file", file_id)
    await check_file(request, file_id, rec)
    return rec


@router.get("/files/{file_id}/annotations")
async def list_file_annotations(file_id: str, request: Request, layer: Optional[str] = Query(None),
                                start: Optional[float] = Query(None), end: Optional[float] = Query(None),
                                limit: int = Query(1000, ge=1, le=5000)) -> dict:
    await _file_or_404(request, file_id)
    idx = _index(request)
    rows = await idx.list_annotations(file_id, layer=layer, start=start, end=end, limit=limit + 1)
    return {"data": [annotation_view(r) for r in rows[:limit]], "has_more": len(rows) > limit,
            "layers": await idx.annotation_layers(video_id=file_id)}


@router.put("/files/{file_id}/annotations/{layer}")
async def put_file_annotations(file_id: str, layer: str, request: Request,
                               body: dict[str, Any] = Body(...)) -> dict:
    """Replace one layer of one video. Sending an empty list clears it."""
    rec = await _file_or_404(request, file_id)
    try:
        check_layer(layer)
        rows = clean_annotations(body.get("annotations"))
        source = clean_source(body.get("source"))
    except ValueError as exc:
        raise bad_request(str(exc))
    n = await _index(request).replace_annotations(file_id, rec.get("collection_id"), layer, rows, source)
    await tables.mark_changed(getattr(request.app.state, "broker", None), rec.get("collection_id"))
    return {"type": "annotation_layer", "video_id": file_id, "layer": layer, "annotations": n}


@router.delete("/files/{file_id}/annotations/{layer}")
async def delete_file_annotations(file_id: str, layer: str, request: Request) -> dict:
    rec = await _file_or_404(request, file_id)
    n = await _index(request).delete_annotations(file_id, layer)
    await tables.mark_changed(getattr(request.app.state, "broker", None), rec.get("collection_id"))
    return {"type": "annotation_layer_deleted", "video_id": file_id, "layer": layer, "annotations": n}


_DETAIL_SAMPLE_ROWS = 25
_DETAIL_MAX_LAYERS = 100


def _short(value: Any, limit: int = 200) -> Any:
    """A value small enough to show as an example."""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "…"
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
        return value if len(text) <= limit else text[:limit] + "…"
    return value


def _type_name(value: Any) -> str:
    return ("null" if value is None else "boolean" if isinstance(value, bool) else
            "number" if isinstance(value, (int, float)) else "string" if isinstance(value, str) else
            "array" if isinstance(value, list) else "object")


async def _index_layer_details(idx, *, collection_id: Optional[str] = None,
                               video_id: Optional[str] = None) -> list[dict]:
    """The index's own output as read-only layers (index/segments, ...): what a
    manifest or an agent's read_layer reads. For a collection, the fields and
    sample come from one of its indexed videos."""
    from ambient.index import layers
    videos = [video_id] if video_id else [v["video_id"] for v in (await idx.list_videos(collection_id))[:1]]
    count = 1 if video_id else len(await idx.list_videos(collection_id))
    out = []
    for vid in videos:
        for x in await layers.list_layers(idx, vid):
            if not x.get("read_only"):
                continue
            rows = await layers.read_layer(idx, vid, x["layer"], limit=_DETAIL_SAMPLE_ROWS)
            fields: dict[str, dict[str, Any]] = {}
            for r in rows:
                for k, v in r["data"].items():
                    f = fields.setdefault(k, {"name": k, "types": [], "rows": 0, "example": _short(v, 80)})
                    f["rows"] += 1
                    if _type_name(v) not in f["types"]:
                        f["types"].append(_type_name(v))
            first = rows[0] if rows else None
            out.append({"layer": x["layer"], "read_only": True, "about": x["about"], "videos": count,
                        "annotations": x["rows"] if video_id else None,
                        "rows_looked_at": len(rows), "kinds": {"span": len(rows)} if rows else {},
                        "with_text": sum(1 for r in rows if r["text"]),
                        "fields": sorted(fields.values(), key=lambda f: f["name"]),
                        "written_by": {"origin": "index"},
                        "sample": None if first is None else {
                            "video_id": vid, "kind": "span", "start": first["start"], "end": first["end"],
                            "text": _short(first["text"], 300),
                            "data": {k: _short(v) for k, v in first["data"].items()}}})
    return out


async def _layer_details(idx, *, collection_id: Optional[str] = None,
                         video_id: Optional[str] = None) -> list[dict]:
    """Each layer with what a few of its rows hold: how they are placed in time,
    the fields of their data and one row as an example. The index's own output
    (index/segments, ...) comes first, then the stored annotation layers."""
    out = await _index_layer_details(idx, collection_id=collection_id, video_id=video_id)
    for layer in (await idx.annotation_layers(collection_id=collection_id, video_id=video_id))[:_DETAIL_MAX_LAYERS]:
        rows = [annotation_view(r) for r in await idx.sample_annotations(
            layer["layer"], collection_id=collection_id, video_id=video_id, limit=_DETAIL_SAMPLE_ROWS)]
        fields: dict[str, dict[str, Any]] = {}
        for r in rows:
            for k, v in r["data"].items():
                f = fields.setdefault(k, {"name": k, "types": [], "rows": 0, "example": _short(v, 80)})
                f["rows"] += 1
                if _type_name(v) not in f["types"]:
                    f["types"].append(_type_name(v))
        kinds: dict[str, int] = {}
        for r in rows:
            kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
        sample = None
        if rows:
            first = rows[0]
            sample = {"video_id": first["video_id"], "kind": first["kind"], "start": first["start"],
                      "end": first["end"], "text": _short(first["text"], 300),
                      "data": {k: _short(v) for k, v in first["data"].items()}}
        written_by = {k: v for k, v in (rows[0]["source"] if rows else {}).items() if k != "stale"}
        entry = {**layer, "rows_looked_at": len(rows), "kinds": kinds,
                 "with_text": sum(1 for r in rows if r["text"]),
                 "fields": sorted(fields.values(), key=lambda f: f["name"]),
                 "written_by": written_by, "sample": sample}
        if layer.get("stale_videos"):
            # A later run could not replace these videos' rows: they are from an
            # earlier version. For one video, say which run and why.
            entry["stale_note"] = (f"{layer['stale_videos']} video(s) keep rows from an earlier version: a later "
                                   "run could not replace them (each row's source.stale says which run and why)")
            if video_id:
                entry["stale"] = next((r["source"]["stale"] for r in rows if r["source"].get("stale")), None)
        out.append(entry)
    return out


@router.get("/collections/{collection_id}/details")
async def collection_details(collection_id: str, request: Request) -> dict:
    """What there is to know about a collection in one answer: what it is, how
    it was indexed, how long its videos are, the metadata they carry and every
    annotation layer with its fields and a sample row."""
    rec = await _get_collection_or_404(request, collection_id)
    view = await _collection_view(request, rec)
    files = await request.app.state.store.find_files(collection_id=rec["id"], limit=100000)
    lengths = sorted(float(f["duration"]) for f in files if f.get("duration"))
    return {"type": "dataset_details", "collection": view,
            "video_lengths_s": {"known": len(lengths), "shortest": lengths[0] if lengths else None,
                                "median": round(statistics.median(lengths), 1) if lengths else None,
                                "longest": lengths[-1] if lengths else None},
            "metadata": metadata_summary([f.get("metadata") or {} for f in files], max_values=5),
            "layers": await _layer_details(_index(request), collection_id=rec["id"]),
            # For a caller that queries the data itself: signed links to our table
            # files, and where a Hub source's own tables can be read in place.
            "tables": await asyncio.to_thread(
                tables.published, rec,
                await tables.changed_at(getattr(request.app.state, "broker", None), rec["id"]))}


@router.get("/files/{file_id}/details")
async def file_details(file_id: str, request: Request) -> dict:
    """The same for one video: what it is and the annotation layers it has."""
    f = await _file_or_404(request, file_id)
    return {"type": "dataset_details",
            "video": {"video_id": f["video_id"], "filename": f.get("filename"), "duration_s": f.get("duration"),
                      "collection_id": f.get("collection_id"), "metadata": f.get("metadata") or {},
                      "index_status": f.get("index_status"), "segments_count": f.get("segments_count")},
            "layers": await _layer_details(_index(request), video_id=file_id)}


@router.get("/collections/{collection_id}/annotation_layers")
async def collection_annotation_layers(collection_id: str, request: Request) -> dict:
    col = await _get_collection_or_404(request, collection_id)
    return {"data": await _index(request).annotation_layers(collection_id=col["id"]), "has_more": False}


# ------------------------------------------------------------------- tables
# A collection's videos' metadata and its datasets' own tables, queried with
# SQL (docs/video-index-api.md). Running SQL here is not open to the public
# scope; the table files are, for a public collection, so a browser can query
# them itself.
def _tables_error(exc: TablesError) -> APIError:
    status = {"no_tables": 404, "timeout": 408}.get(exc.code, 400)
    return APIError(status, exc.code, str(exc))


@router.get("/collections/{collection_id}/tables")
async def collection_tables(collection_id: str, request: Request) -> dict:
    col = await _get_collection_or_404(request, collection_id)
    try:
        out = await tables.describe(col)
    except TablesError as exc:
        raise _tables_error(exc)
    entry = col.get("tables") or {}
    return {"type": "tables", "collection_id": col["id"], "built_at": entry.get("built_at"),
            "size_bytes": entry.get("size_bytes"), "data": out["tables"]}


@router.get("/collections/{collection_id}/tables/files")
async def collection_table_files(collection_id: str, request: Request) -> dict:
    col = await _get_collection_or_404(request, collection_id)
    try:
        data = tables.files(col)
    except TablesError as exc:
        raise _tables_error(exc)
    entry = col.get("tables") or {}
    return {"type": "table_files", "collection_id": col["id"], "build_id": entry.get("build_id"),
            "built_at": entry.get("built_at"), "needs_rebuild": data is None, "data": data or []}


@router.get("/collections/{collection_id}/tables/files/{name}")
async def collection_table_file(collection_id: str, name: str, request: Request):
    """One table as a Parquet file. Answers byte-range requests."""
    col = await _get_collection_or_404(request, collection_id)
    try:
        path = await tables.file_path(col, name)
    except TablesError as exc:
        raise _tables_error(exc)
    # A build's files never change, and each build has its own id (callers put it in the URL).
    return FileResponse(path, media_type="application/vnd.apache.parquet",
                        headers={"cache-control": "private, max-age=86400"})


@router.post("/collections/{collection_id}/tables/query")
async def collection_tables_query(collection_id: str, request: Request,
                                  body: dict[str, Any] = Body(...)) -> dict:
    col = await _get_collection_or_404(request, collection_id)
    sql = body.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise bad_request("sql is required")
    if len(sql) > 20000:
        raise bad_request("sql is longer than 20000 characters")
    try:
        out = await tables.query(col, sql, body.get("max_rows"))
    except TablesError as exc:
        raise _tables_error(exc)
    except (TypeError, ValueError):
        raise bad_request("max_rows must be an integer")
    return {"type": "table_rows", "collection_id": col["id"], **out}


@router.post("/collections/{collection_id}/tables/rebuild")
async def collection_tables_rebuild(collection_id: str, request: Request) -> dict:
    col = await _get_collection_or_404(request, collection_id)
    entry = await tables.rebuild(_index(request), request.app.state.store, col["id"])
    if entry is None:
        raise APIError(503, "tables_unavailable", "collection tables need the `index` extra (duckdb)")
    return {"type": "tables_built", "collection_id": col["id"], **entry}
