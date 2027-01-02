"""Anthropic Managed Agents protocol, backed by the Ambient video-agent engine.

This router makes the server speak the same HTTP surface the Anthropic Python
SDK (`client.beta.agents` / `client.beta.sessions`) talks to, so the SDK can
drive our video agent directly:

    agent = client.beta.agents.create(model=..., name=..., tools=[...])
    env   = client.beta.environments.create(name=...)
    sess  = client.beta.sessions.create(
                agent=agent.id, environment_id=env.id,
                metadata={"video_id": "..."})        # video lives here
    client.beta.sessions.events.send(sess.id, events=[{...user.message...}])
    for ev in client.beta.sessions.events.stream(sess.id):
        ...

Mapping to the engine:
  - Agent      -> per-session model (and optional system override). Persisted in
                  the store (agents table).
  - Environment-> a stub; the local sandbox needs no container config. Persisted
                  in the store (environments table).
  - Session    -> a SessionRunner (boots the sandbox for the video).
  - events.send-> runner.submit_user_message (starts a run).
  - events.stream -> the runner's event stream, reshaped into Managed Agents
                  session events.

The SDK constructs responses leniently (missing fields -> None), so responses
return only the fields a client realistically reads, kept JSON-serializable.

Note on auth: the SDK sends `x-api-key`; `require_api_key` also accepts bearer.
The `?beta=true` query param the SDK appends is ignored by FastAPI routing.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from sse_starlette.sse import EventSourceResponse
from starlette.datastructures import UploadFile as StarletteUploadFile

from ambient.config import settings, self_video_analysis_enabled
from ambient.server.auth import require_api_key
from ambient.server.scope import (check_file, check_session, is_public, owner_of, public_collection_ids,
                                  public_only, require_scope_allows)
from ambient.server.endpoints import check_base_url
from ambient.server.file_cleanup import purge_file
from ambient.server.errors import APIError, bad_request, conflict, not_found
from ambient.server import concurrency, media_urls, run_caps, spend, usage_log
from ambient.server import relay as relays
from ambient.server.runner import SandboxNotReady, SessionRunner, _empty_usage
from ambient.server.sandbox import SandboxLimits
from ambient.server.store import _new_id, _now
from ambient.server.import_sources import check_import_source
from ambient.server.video_store import content_video_id_of, create_youtube_video, store_video_file
import logging

log = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", dependencies=[Depends(require_api_key), Depends(require_scope_allows)])

# Stable IDs for the auto-seeded default agent/environment. Sessions fall back to
# these when the client omits `agent` / `environment_id`, so callers can skip the
# agents.create / environments.create steps entirely.
DEFAULT_AGENT_ID = "ambient_v1"
DEFAULT_FAST_AGENT_ID = "ambient_fast"
DEFAULT_ENV_ID = "default"

# Ambient's tools are built in, so an agent's `tools` only carries a marker that
# selects the session mode. No marker means agent mode (the tool loop).
AGENT_MODE_TOOL = "video_agent_20260825"
FAST_MODE_TOOL = "video_fast_20260825"
_AGENT_MODE_PREFIXES = ("video_agent_", "agent_toolset_")  # agent_toolset_* is legacy
_FAST_MODE_PREFIXES = ("video_fast_",)
_MODES = ("agent", "fast")


async def seed_defaults(store) -> None:
    """Ensure the built-in agents + default environment exist in the store.

    Called once at server startup. The built-in agents (`ambient_v1`,
    `ambient_fast`) are the engine's configured defaults (Studio's "Vanilla"), so
    their model + system prompt are re-synced from settings on every start:
    otherwise an .env change (AGENT_MODEL / LLM_MODEL) never reaches new sessions,
    which copy the model from the stored agent while the endpoint is read from the
    current settings (a model/endpoint mismatch). Custom agents are untouched.
    The environment is get-then-put so an API edit to it is never clobbered.
    """
    builtins = [
        {
            "id": DEFAULT_AGENT_ID,
            "name": settings.default_agent_name,
            "description": "Default video-analysis agent — agent mode (tool loop).",
            "model": settings.agent_model,
            "system": settings.default_agent_system,
            "tools": [{"type": AGENT_MODE_TOOL}],
        },
        {
            "id": DEFAULT_FAST_AGENT_ID,
            "name": "Video Analyst (Fast)",
            "description": "Fast mode — single dense-frame vision pass, no tools.",
            # Fast mode is a single call on the vision model directly.
            "model": settings.llm_model,
            "system": settings.default_agent_system,
            "tools": [{"type": FAST_MODE_TOOL}],
        },
    ]
    for spec in builtins:
        now = _now()
        existing = await store.get_agent(spec["id"])
        if existing is None:
            await store.put_agent({
                **spec,
                "version": 1,
                "skills": [],
                "mcp_servers": [],
                "metadata": {},
                "created_at": now,
                "updated_at": now,
            })
        elif (existing.get("model"), existing.get("system")) != (spec["model"], spec["system"]):
            log.info(
                "Re-syncing built-in agent %s: model %s -> %s",
                spec["id"], existing.get("model"), spec["model"],
            )
            await store.put_agent({
                **existing,
                "model": spec["model"],
                "system": spec["system"],
                "version": int(existing.get("version") or 1) + 1,
                "updated_at": now,
            })
    if await store.get_environment(DEFAULT_ENV_ID) is None:
        now = _now()
        await store.put_environment({
            "id": DEFAULT_ENV_ID,
            "name": "default",
            "metadata": {},
            "created_at": now,
            "updated_at": now,
        })


# --------------------------------------------------------------------------
# Agents
# --------------------------------------------------------------------------

def _model_id(model: Any) -> str:
    # `model` may be a plain string or a {"id": "...", ...} model_config object.
    if isinstance(model, dict):
        return model.get("id") or settings.agent_model
    return model or settings.agent_model


def _agent_resource(rec: dict) -> dict:
    return {
        "type": "agent",
        "id": rec["id"],
        "version": rec["version"],
        "name": rec.get("name"),
        "description": rec.get("description"),
        "model": {"id": _model_id(rec.get("model")), "speed": None},
        "system": rec.get("system"),
        "tools": rec.get("tools") or [],
        # Not part of the Managed Agents shape; the SDK keeps extra fields, so
        # `agent.mode` shows which track sessions on this agent will run.
        "mode": _mode_from_agent(rec, {}),
        "skills": rec.get("skills") or [],
        "mcp_servers": rec.get("mcp_servers") or [],
        "metadata": rec.get("metadata") or {},
        "multiagent": None,
        "created_at": rec["created_at"],
        "updated_at": rec["updated_at"],
    }


@router.post("/agents")
async def create_agent(request: Request, body: dict[str, Any] = Body(...)) -> dict:
    now = _now()
    tools = body.get("tools") or []
    _validate_mode_tools(tools)
    # Model is optional: a definition may override only the endpoint or system
    # prompt. Fall back to the engine's default model for the agent's mode, the
    # same pairing as the built-in agents (fast mode is one call on the vision model).
    mode = _mode_from_tools(tools) or "agent"
    model = body.get("model") or (settings.llm_model if mode == "fast" else settings.agent_model)
    base_url = check_base_url(body.get("base_url"))
    rec = {
        "id": _new_id("agt"),
        "version": 1,
        "name": body.get("name"),
        "description": body.get("description"),
        "model": model,
        "system": body.get("system"),
        # Optional per-agent LLM endpoint override (Studio agent definitions).
        # None -> the runner falls back to the engine's global settings.
        "base_url": base_url,
        "api_key": body.get("api_key"),
        "tools": tools,
        "skills": body.get("skills") or [],
        "mcp_servers": body.get("mcp_servers") or [],
        "metadata": body.get("metadata") or {},
        "created_at": now,
        "updated_at": now,
    }
    await request.app.state.store.put_agent(rec)
    return _agent_resource(rec)


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: str, request: Request) -> dict:
    rec = await request.app.state.store.get_agent(agent_id)
    if rec is None:
        raise not_found("agent", agent_id)
    return _agent_resource(rec)


@router.get("/agents")
async def list_agents(request: Request) -> dict:
    recs = await request.app.state.store.list_agents()
    return {"data": [_agent_resource(r) for r in recs], "has_more": False}


# --------------------------------------------------------------------------
# Environments (stub — the local sandbox needs no container config)
# --------------------------------------------------------------------------

def _environment_resource(rec: dict) -> dict:
    return {
        "type": "environment",
        "id": rec["id"],
        "name": rec.get("name"),
        "metadata": rec.get("metadata") or {},
        "created_at": rec["created_at"],
        "updated_at": rec["updated_at"],
    }


@router.post("/environments")
async def create_environment(request: Request, body: dict[str, Any] = Body(default={})) -> dict:
    now = _now()
    rec = {
        "id": _new_id("env"),
        "name": body.get("name"),
        "metadata": body.get("metadata") or {},
        "created_at": now,
        "updated_at": now,
    }
    await request.app.state.store.put_environment(rec)
    return _environment_resource(rec)


@router.get("/environments/{environment_id}")
async def get_environment(environment_id: str, request: Request) -> dict:
    rec = await request.app.state.store.get_environment(environment_id)
    if rec is None:
        raise not_found("environment", environment_id)
    return _environment_resource(rec)


# --------------------------------------------------------------------------
# Files (SDK Files API) — upload a video and get a file id to mount on a session
# --------------------------------------------------------------------------

def _file_metadata(rec: dict, *, include_description: bool = False) -> dict:
    # The file id is the video_id, so a {"type":"file","file_id":...} session
    # resource resolves straight back to the video.
    meta = {
        "type": "file",
        "id": rec["video_id"],
        "filename": rec["filename"],
        "mime_type": rec["mime_type"],
        "size_bytes": rec["size_bytes"],
        "created_at": rec["created_at"],
        "downloadable": False,
        "source_type": rec.get("source_type"),
        "source_status": rec.get("source_status"),
        # Background ingestion state (None for inprocess/no-R2 uploads).
        "description_status": rec.get("description_status"),
        # Video index (see docs/video-index-api.md).
        "collection_id": rec.get("collection_id"),
        "metadata": rec.get("metadata") or {},
        "duration": rec.get("duration"),
        "index_status": rec.get("index_status"),
        "index_stages": rec.get("index_stages") or {},
        "index_error": rec.get("index_error"),
        "index_warnings": rec.get("index_warnings") or [],
        "segments_count": rec.get("segments_count"),
    }
    if include_description:
        meta["summary"] = rec.get("summary")
        meta["index_config"] = rec.get("index_config")
        meta["index_timings"] = rec.get("index_timings")
        meta["description"] = rec.get("description")
        meta["description_error"] = rec.get("description_error")
        meta["source_error"] = rec.get("source_error")
        if rec.get("youtube"):
            meta["youtube"] = rec.get("youtube")
    return meta


async def _read_upload_form(request: Request):
    """Parse the multipart body, refusing one past MAX_UPLOAD_MB (413) as it
    arrives: by its Content-Length when the client sends one, and by counting
    bytes otherwise, so an oversized upload is never stored in full."""
    limit = max(0, int(settings.max_upload_mb or 0)) * 1024 * 1024
    too_big = APIError(413, "upload_too_large",
                       f"uploads are limited to {settings.max_upload_mb} MB on this server")
    if not limit:
        return await request.form()
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise too_big
    seen = 0

    async def receive():
        nonlocal seen
        message = await request.receive()
        if message.get("type") == "http.request":
            seen += len(message.get("body") or b"")
            if seen > limit:
                raise too_big
        return message

    return await Request(request.scope, receive).form()


@router.post("/files")
async def upload_file(request: Request) -> dict:
    await spend.require_imports_allowed(getattr(request.app.state, "broker", None))
    form = await _read_upload_form(request)
    try:
        upload = next((v for v in form.values() if isinstance(v, StarletteUploadFile)), None)
        if upload is None:
            raise bad_request("multipart form must include a file part")
        # The form parser has put the file part on disk; hash it from there in
        # chunks instead of loading it into memory.
        content_id, size = await asyncio.to_thread(content_video_id_of, upload.file)
        if not size:
            raise bad_request("uploaded file is empty")
        # Content-addressed video_id: if the same bytes were ingested before, reuse
        # that row (and its ready/in-flight description) instead of re-writing the
        # file, re-uploading to R2, resetting status, or re-enqueueing ingestion.
        index_fields = await _index_fields_from_request(request, {k: form.get(k) for k in ("collection_id", "metadata", "index")})
        video_id = content_id
        col = index_fields.get("collection_id")
        if col and col != "default":
            # A video belongs to one collection: the same bytes in another collection
            # are a separate video, indexed with that collection's recipe.
            import hashlib
            video_id = "vid_" + hashlib.sha256(f"{col}|{video_id}".encode()).hexdigest()[:16]
        existing = await request.app.state.store.get_file(video_id)
        if existing is not None:
            log.info("Reusing existing file %s for duplicate upload", existing["video_id"])
            new_meta = index_fields.get("metadata")
            if (new_meta and new_meta != existing.get("metadata")) or existing.get("index_status") == "failed":
                # Same bytes, new metadata or a failed index: re-index with what was sent now.
                existing = await request.app.state.store.update_file(video_id, lambda r: {**r, **index_fields})
                await request.app.state.ingest.enqueue(video_id, job="index")
            return _file_metadata(existing)
        meta = await asyncio.to_thread(store_video_file, upload.file, upload.filename, upload.content_type,
                                       video_id=video_id)
        meta.update(index_fields)
        # Kick off background description ingestion. With the e2b backend the
        # ephemeral ingest sandbox fetches the source from S3/R2, so it needs the R2
        # copy. With the host backend the worker describes the local file directly
        # (see IngestWorker._run_job), so no S3 is needed — previously uploads without
        # S3 got no background job and the first question waited on a live description.
        ingest = bool(meta.get("r2_key")) or settings.sandbox_backend != "e2b"
        if ingest:
            meta.update(
                {
                    "description": None,
                    "description_status": "pending",
                    "description_error": None,
                    "description_attempts": 0,
                }
            )
        await request.app.state.store.put_file(meta)
        if ingest:
            log.info(f"Enqueuing video {meta['video_id']} for description ingestion")
            await request.app.state.ingest.enqueue(meta["video_id"])
        if meta.get("index_status") == "pending":
            await request.app.state.ingest.enqueue(meta["video_id"], job="index")
        return _file_metadata(meta)
    finally:
        # The file part lives in a temp file; give it back as soon as we're done.
        await form.close()


@router.post("/files/import")
async def import_file(request: Request, body: dict[str, Any] = Body(...)) -> dict:
    await spend.require_imports_allowed(getattr(request.app.state, "broker", None))
    uri = body.get("uri")
    if isinstance(uri, str) and uri.strip() and not uri.startswith(("http://", "https://")):
        # Any connector URI (file://, s3://, hf://, lerobot://): a one-source bulk import.
        runner = getattr(request.app.state, "imports", None)
        if runner is None:
            raise bad_request("the video index is disabled; only YouTube URLs can be imported")
        check_import_source(uri.strip())
        try:
            rec = await runner.start({k: body.get(k) for k in ("uri", "collection_id", "metadata", "index",
                                                                "options", "glob", "limit", "dry_run",
                                                                "max_cost_usd")})
        except LookupError:
            raise not_found("collection", str(body.get("collection_id")))
        except ValueError as exc:
            raise bad_request(str(exc))
        return await runner.view(rec)
    if isinstance(uri, str) and uri.strip() and not body.get("url"):
        body = {**body, "url": uri}
    if not settings.youtube_import_enabled:
        raise bad_request("YouTube URL imports are disabled")
    raw_source_type = body.get("source_type") or "youtube"
    if not isinstance(raw_source_type, str):
        raise bad_request("source_type must be a string")
    source_type = raw_source_type.lower()
    if source_type != "youtube":
        raise bad_request("only source_type='youtube' is supported")
    url = body.get("url")
    if not isinstance(url, str) or not url.strip():
        raise bad_request("url is required")
    try:
        meta = create_youtube_video(url.strip(), filename=body.get("filename"))
    except ValueError as exc:
        raise bad_request(str(exc))

    # Content-addressed video_id (keyed on the YouTube URL): reuse a prior import
    # of the same video rather than re-preparing the source and description —
    # UNLESS that prior import failed, in which case reset it and retry (otherwise
    # a one-off failure, e.g. a stale yt-dlp, would be permanently stuck).
    existing = await request.app.state.store.get_file(meta["video_id"])
    if existing is not None:
        failed = (
            existing.get("source_status") == "failed"
            or existing.get("description_status") == "failed"
        )
        if not failed:
            log.info("Reusing existing file %s for duplicate YouTube import", meta["video_id"])
            return _file_metadata(existing)

        def _reset_for_retry(row: dict) -> dict:
            row["source_status"] = "pending"
            row["source_error"] = None
            row["source_attempts"] = 0
            row["description_status"] = "pending"
            row["description_error"] = None
            row["description_attempts"] = 0
            return row

        await request.app.state.store.update_file(meta["video_id"], _reset_for_retry)
        await request.app.state.ingest.enqueue(meta["video_id"])
        log.info("Retrying previously-failed YouTube import %s", meta["video_id"])
        rec = await request.app.state.store.get_file(meta["video_id"])
        return _file_metadata(rec or meta)

    meta.update(await _index_fields_from_request(request, body))
    await request.app.state.store.put_file(meta)
    log.info("Enqueuing YouTube import %s for source preparation", meta["video_id"])
    await request.app.state.ingest.enqueue(meta["video_id"])
    return _file_metadata(meta)


@router.get("/files/{file_id}")
async def get_file(file_id: str, request: Request) -> dict:
    rec = await request.app.state.store.get_file(file_id)
    if rec is None:
        raise not_found("file", file_id)
    await check_file(request, file_id, rec)
    return _file_metadata(rec, include_description=True)


@router.get("/files")
async def list_files(request: Request, collection_id: Optional[str] = Query(None),
                     index_status: Optional[str] = Query(None),
                     limit: int = Query(1000, ge=1, le=100000)) -> dict:
    store = request.app.state.store
    if collection_id or index_status:
        recs = await store.find_files(collection_id=collection_id, index_status=index_status, limit=limit)
    else:
        recs = await store.list_files(limit)
    if public_only(request):
        public = await public_collection_ids(request)
        recs = [r for r in recs if r.get("collection_id") in public]
    return {"data": [_file_metadata(r) for r in recs], "has_more": False}


async def _index_fields_from_request(request: Request, fields: dict) -> dict:
    """collection_id / metadata / index overrides for a new file, validated.
    Form fields arrive as strings, so metadata and index may be JSON text."""
    index = getattr(request.app.state, "index", None)
    if index is None:
        md = fields.get("metadata")
        return {"metadata": md} if isinstance(md, dict) and md else {}
    from ambient.index.registry import INGEST_OVERRIDE_KEYS, check_index_values, resolve_collection

    def _obj(name: str):
        v = fields.get(name)
        if v in (None, ""):
            return None
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except json.JSONDecodeError:
                raise bad_request(f"{name} must be a JSON object")
        if not isinstance(v, dict):
            raise bad_request(f"{name} must be an object")
        return v

    metadata, override = _obj("metadata") or {}, _obj("index") or {}
    bad = [k for k in override if k not in INGEST_OVERRIDE_KEYS]
    if bad:
        raise bad_request(f"index overrides not allowed per file: {', '.join(bad)}",
                          {"allowed": list(INGEST_OVERRIDE_KEYS)})
    problem = check_index_values(override)
    if problem:
        raise bad_request(problem)
    collection = await resolve_collection(index, fields.get("collection_id") or None)
    if collection is None:
        raise not_found("collection", str(fields.get("collection_id")))
    return {"collection_id": collection["id"], "metadata": metadata, "index_override": override or None,
            "index_status": "pending", "index_attempts": 0, "index_fetch_waits": 0, "index_stages": {}, "index_error": None}


@router.delete("/files/{file_id}")
async def delete_file(file_id: str, request: Request) -> dict:
    rec = await request.app.state.store.delete_file(file_id)
    if rec is None:
        raise not_found("file", file_id)
    # The row is gone; take its index entries and stored copies with it.
    await purge_file(getattr(request.app.state, "index", None), {"video_id": file_id, **rec})
    return {"type": "file_deleted", "id": file_id}


def _resolve_local_video(rec: dict) -> Optional[str]:
    """Local file backing a video record, if present on this host.

    Prefers the exact `local_path` the store wrote; falls back to the range-proxy
    convention (`VIDEO_FOLDER/<video_id><ext>`) so a record without local_path
    (or a stale one) still resolves when the file is where the media tools look.
    """
    lp = rec.get("local_path")
    if lp and os.path.exists(lp):
        return lp
    ext = os.path.splitext(rec.get("local_path") or rec.get("r2_key") or "")[1] or ".mp4"
    cand = os.path.join(settings.video_folder, f"{rec['video_id']}{ext}")
    return cand if os.path.exists(cand) else None


_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


@router.get("/files/{file_id}/url")
async def file_url(file_id: str, request: Request) -> dict:
    """Where to fetch this video's bytes without going through this server: a
    public or signed object-storage URL. ``url`` is null when the video only
    exists on this host; use ``/files/{id}/content`` then."""
    rec = await request.app.state.store.get_file(file_id)
    if rec is None:
        raise not_found("file", file_id)
    await check_file(request, file_id, rec)
    index = getattr(request.app.state, "index", None)
    collection = await index.get_collection(rec["collection_id"]) if index and rec.get("collection_id") else None
    try:
        out = await media_urls.url_for(rec, collection_public=is_public(collection))
    except Exception as exc:  # noqa: BLE001 - storage misconfigured: the caller can still use /content
        log.warning("could not make a media URL for %s: %s", file_id, exc)
        out = {"url": None, "kind": "content", "expires_at": None}
    return {"id": file_id, "mime_type": rec.get("mime_type") or "video/mp4", **out}


@router.get("/files/{file_id}/content")
async def file_content(
    file_id: str,
    request: Request,
    range: Optional[str] = Header(default=None),
):
    """Stream the raw video bytes for Studio's player, with HTTP Range support so
    the browser can seek. Serves the host-local file; 404 when the source only
    lives on S3 / hasn't been ingested locally (e.g. a pending youtube import):
    `/files/{id}/url` gives a URL for those.
    """
    from fastapi.responses import Response, StreamingResponse
    import mimetypes

    rec = await request.app.state.store.get_file(file_id)
    if rec is None:
        raise not_found("file", file_id)
    await check_file(request, file_id, rec)
    path = _resolve_local_video(rec)
    if path is None:
        if media_urls.object_key(rec):
            raise APIError(404, "not_on_this_host",
                           f"video {file_id} is in object storage; get its address from /v1/files/{file_id}/url")
        from ambient.server import sources
        try:
            path = await sources.ensure_local(request.app.state.store, file_id)
        except sources.SourceMissing as exc:
            raise APIError(404, "source_missing", str(exc)) from None
        except sources.FetchFailed as exc:
            raise APIError(503, "source_unavailable", str(exc)) from None
        if path is None:
            raise not_found("file content", file_id)

    file_size = os.path.getsize(path)
    mime = rec.get("mime_type") or mimetypes.guess_type(path)[0] or "video/mp4"

    start, end = 0, file_size - 1
    status = 200
    headers = {"Accept-Ranges": "bytes", "Content-Type": mime}
    if range:
        m = _RANGE_RE.fullmatch(range.strip())
        if m:
            g1, g2 = m.group(1), m.group(2)
            if g1:
                start = int(g1)
                end = int(g2) if g2 else file_size - 1
            elif g2:  # suffix range: last N bytes
                start = max(0, file_size - int(g2))
            start, end = max(0, start), min(end, file_size - 1)
            if start > end:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    length = end - start + 1
    headers["Content-Length"] = str(length)

    def _iter():
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                data = f.read(min(512 * 1024, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    return StreamingResponse(_iter(), status_code=status, headers=headers, media_type=mime)


# --------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------

async def _resolve_agent_ref(agent: Any, store) -> Optional[dict]:
    """`agent` is the agent id string, or {"id": ..., "version": ...}."""
    agent_id = agent.get("id") if isinstance(agent, dict) else agent
    if not agent_id:
        return None
    return await store.get_agent(agent_id)


async def _multi_scope_from_request(body: dict, store) -> tuple[Optional[str], list[str]]:
    """(collection_id, video_ids) for collection / multi-file sessions.

    A {"type": "collection", "collection_id": ...} resource (or metadata
    collection_id) scopes the session to that collection's indexed videos.
    Several {"type": "file"} resources scope it to those videos."""
    from ambient.index.runtime import _STATE
    meta = body.get("metadata") or {}
    col_ref = meta.get("collection_id")
    file_ids: list[str] = []
    for r in body.get("resources") or []:
        if not isinstance(r, dict):
            continue
        if r.get("type") == "collection":
            col_ref = r.get("collection_id") or r.get("id") or r.get("name")
        elif r.get("type") == "file" and r.get("file_id"):
            file_ids.append(r["file_id"])
    if col_ref:
        index = _STATE.get("index")
        if index is None:
            raise bad_request("collection sessions need the video index (INDEX_ENABLED=true)")
        col = await index.get_collection(col_ref)
        if col is None:
            raise not_found("collection", col_ref)
        files = await store.find_files(collection_id=col["id"], limit=100000)
        return col["id"], [f["video_id"] for f in files]
    if len(file_ids) > 1:
        return None, file_ids
    return None, file_ids


async def _video_id_from_request(body: dict, store) -> Optional[str]:
    """Where the video lives in the Managed Agents shape.

    Preferred: session metadata {"video_id": "..."}. Also accept a session
    resource — either a Files API mount {"type":"file","file_id":...} (resolved
    via the uploaded-files store) or a resource carrying video_id/id/name.
    """
    meta = body.get("metadata") or {}
    if meta.get("video_id"):
        return meta["video_id"]
    for r in body.get("resources") or []:
        if not isinstance(r, dict):
            continue
        if r.get("type") == "file" and r.get("file_id"):
            rec = await store.get_file(r["file_id"])
            return rec["video_id"] if rec else r["file_id"]
        vid = r.get("video_id") or r.get("id") or r.get("name")
        if vid:
            return vid
    return None


def _session_resource(record: dict) -> dict:
    sb = record.get("sandbox") or {}
    return {
        "type": "session",
        "id": record["session_id"],
        "status": _session_status(record.get("status")),
        "agent": record.get("ma_agent") or {"type": "agent", "id": None, "version": None},
        "environment_id": record.get("environment_id"),
        "title": record.get("title"),
        "metadata": record.get("metadata") or {},
        # Extra field (kept by the SDK): the track this session runs, "agent" or "fast".
        "mode": record.get("mode"),
        "resources": record.get("ma_resources") or [],
        "outcome_evaluations": [],
        "vault_ids": [],
        "stats": {},
        "usage": record.get("usage") or {},
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
        "sandbox": {"backend": sb.get("backend"), "status": sb.get("status"), "id": sb.get("id")},
    }


def _session_status(ambient_status: Optional[str]) -> str:
    # Map our lifecycle onto the Managed Agents session status literals.
    return {
        "created": "pending",
        "starting": "pending",
        "ready": "idle",
        "running": "running",
        "failed": "terminated",
        "terminated": "terminated",
    }.get(ambient_status or "", "idle")


def _mode_from_tools(tools: Any) -> Optional[str]:
    """'agent' / 'fast' from the first mode marker in `tools`, or None if there is none."""
    for t in tools or []:
        typ = t.get("type") if isinstance(t, dict) else None
        if not isinstance(typ, str):
            continue
        if typ.startswith(_AGENT_MODE_PREFIXES):
            return "agent"
        if typ.startswith(_FAST_MODE_PREFIXES):
            return "fast"
    return None


def _validate_mode_tools(tools: Any) -> None:
    """Reject anything in agents.create `tools` other than one mode marker.

    Without this, a typo'd marker (or an Anthropic tool type Ambient doesn't run)
    was silently dropped and the agent quietly ran in the wrong mode.
    """
    if not isinstance(tools, list):
        raise bad_request("agent.tools must be a list")
    hint = (f"Ambient's video tools are built in; pass tools=[{{'type': '{AGENT_MODE_TOOL}'}}] "
            f"for agent mode (the default when tools is omitted) or "
            f"tools=[{{'type': '{FAST_MODE_TOOL}'}}] for fast mode")
    modes = set()
    for t in tools:
        typ = t.get("type") if isinstance(t, dict) else None
        mode = _mode_from_tools([t])
        if mode is None:
            raise bad_request(f"unsupported agent tool type {typ!r}. {hint}")
        modes.add(mode)
    if len(modes) > 1:
        raise bad_request(f"agent.tools selects both agent and fast mode; pass only one. {hint}")


def _mode_from_agent(agent_rec: dict, metadata: dict) -> str:
    """Select the track: 'agent' (tool loop) vs 'fast' (single dense-frame call).

    An explicit metadata.mode wins; otherwise it's read from the agent's mode
    marker in `tools` (`video_agent_*` / legacy `agent_toolset_*` -> agent,
    `video_fast_*` -> fast). No marker means agent mode.
    """
    m = (metadata or {}).get("mode")
    if m in _MODES:
        return m
    return _mode_from_tools(agent_rec.get("tools")) or "agent"


async def build_session_record(body: dict, store, owner: Optional[str] = None) -> dict:
    """`owner`: the user the session is for (a member key). Their session is
    theirs alone, and runs on their own relay when MEMBER_SESSIONS_NEED_RELAY is
    on or the caller asks for it (agent steps of their jobs do); else on the
    server's key, under the daily cap."""
    agent_rec = await _resolve_agent_ref(body.get("agent") or DEFAULT_AGENT_ID, store)
    if agent_rec is None:
        raise bad_request("session.agent must reference an existing agent (call agents.create first)")
    # Checked again here: the allow-list may have changed since the agent was made.
    check_base_url(agent_rec.get("base_url"))
    environment_id = body.get("environment_id") or DEFAULT_ENV_ID
    
    collection_id, video_ids = await _multi_scope_from_request(body, store)
    if collection_id or len(video_ids) > 1:
        video_id = None
    else:
        video_id = video_ids[0] if video_ids else await _video_id_from_request(body, store)
    if not video_id and not collection_id and not video_ids:
        raise bad_request("video_id is required: pass metadata={'video_id': '...'}, a file resource, "
                          "several file resources, or a {'type': 'collection'} resource")

    model = _model_id(agent_rec.get("model"))
    session_id = _new_id("ses")
    now = _now()
    # Callers may override via metadata.max_turns_per_run. Studio sends only
    # video_id + mode, so it inherits settings.max_turns_per_run.
    meta = body.get("metadata") or {}
    if meta.get("mode") is not None and meta["mode"] not in _MODES:
        raise bad_request(f"metadata.mode must be 'agent' or 'fast', got {meta['mode']!r}")
    relay_id = meta.get("relay_id")
    if owner:
        if relay_id is not None and relay_id != owner:
            raise APIError(403, "forbidden", "a user's sessions go through their own relay only")
        if settings.member_sessions_need_relay:
            relay_id = owner
    if relay_id is not None:
        # The session's model calls go through this user's relay, on their key,
        # with the model they chose (metadata.model; else the agent's).
        try:
            relay_id = relays.check_relay_id(relay_id)
        except ValueError as exc:
            raise bad_request(f"metadata.relay_id: {exc}")
        if meta.get("model") is not None:
            if not isinstance(meta["model"], str) or not meta["model"].strip() or len(meta["model"]) > 200:
                raise bad_request("metadata.model must be a model name")
            model = meta["model"].strip()
        _check_relayed_model(model)
    elif meta.get("model") is not None:
        raise bad_request("metadata.model is for sessions on a relay (metadata.relay_id); "
                          "otherwise the agent's model is used")
    try:
        max_turns = int(meta.get("max_turns_per_run") or settings.max_turns_per_run)
    except (TypeError, ValueError):
        max_turns = settings.max_turns_per_run
    # Per-run caps (metadata.max_tool_calls_per_run / max_input_tokens_per_run /
    # max_seconds_per_run; 0 disables one). Omitted -> the engine defaults at run
    # time. A public-scope caller's runs are also held to run_caps.public_ceiling().
    run_budget = {}
    for key in ("max_tool_calls_per_run", "max_input_tokens_per_run", "max_seconds_per_run"):
        if meta.get(key) is not None:
            try:
                run_budget[key] = max(0, int(meta[key]))
            except (TypeError, ValueError):
                raise bad_request(f"metadata.{key} must be an integer, got {meta[key]!r}")

    backend = settings.sandbox_backend
    limits_dict = {
        "cpu_seconds": settings.sandbox_cpu_seconds,
        "memory_mb": settings.sandbox_memory_mb,
        "wall_seconds": settings.sandbox_wall_seconds,
    }
    ma_agent = {"type": "agent", "id": agent_rec["id"], "version": agent_rec["version"]}
    mode = _mode_from_agent(agent_rec, meta)
    multi = bool(collection_id) or len(video_ids) > 1
    if multi and mode != "agent":
        raise bad_request("collection and multi-video sessions support mode='agent' only")
    return {
        "session_id": session_id,
        "status": "created",
        "video_id": video_id,
        "collection_id": collection_id,
        "video_ids": video_ids if multi else None,
        "model": model,
        "mode": mode,
        "agent_system": agent_rec.get("system"),
        # On a relay the user's provider and key are used, never the agent's.
        "base_url": None if relay_id else agent_rec.get("base_url"),
        "api_key": None if relay_id else agent_rec.get("api_key"),
        "relay_id": relay_id,
        "owner": owner,
        "title": body.get("title"),
        "metadata": body.get("metadata") or {},
        "permission_policy": {"type": "always_allow", "tools": None},
        "sandbox": {"backend": backend, "id": None, "status": "starting",
                    "boot_ms": None, "limits": limits_dict, "region": None},
        "quota": {},
        "usage": _empty_usage(),
        "max_turns_per_run": max_turns,
        "run_budget": run_budget,
        "subtitle_path": None,
        # Managed-Agents echo-back fields:
        "environment_id": environment_id,
        "ma_agent": ma_agent,
        "ma_resources": body.get("resources") or [],
        "created_at": now,
        "updated_at": now,
    }


def _check_relayed_model(model: str) -> None:
    try:
        relays.check_session_model(model)
    except ValueError as exc:
        raise bad_request(str(exc))


async def _require_allowed(broker: Any, record: dict) -> None:
    """The daily cap guards the server's account: a session on a relay spends
    the user's, so only the pause switch applies to it."""
    if record.get("relay_id"):
        await spend.require_not_paused(broker)
    else:
        await spend.require_runs_allowed(broker)


@router.post("/sessions", status_code=201)
async def create_session(request: Request, body: dict[str, Any] = Body(...)) -> dict:
    store = request.app.state.store
    broker = request.app.state.broker
    owner = owner_of(request)
    if (body.get("metadata") or {}).get("relay_id") is not None and not owner and public_only(request):
        # A relay spends its user's money: only that user (their member key) or
        # an admin may send a session's calls to it, never the read key or the
        # public scope, which speak for no one in particular.
        raise APIError(403, "forbidden", "only a relay's own user, or an admin, can send a session to it")
    record = await build_session_record(body, store, owner=owner)
    # A user's session covers public videos only, whatever scope the request is in.
    await check_session(request, record, public=True if owner else None)
    await _require_allowed(broker, record)
    await store.create_session(record)

    runner = SessionRunner(
        session_id=record["session_id"],
        video_id=record["video_id"],
        collection_id=record.get("collection_id"),
        video_ids=record.get("video_ids"),
        model=record["model"],
        max_turns_per_run=record["max_turns_per_run"],
        run_budget=record.get("run_budget"),
        backend=record["sandbox"]["backend"],
        limits=SandboxLimits(**record["sandbox"]["limits"]),
        store=store,
        broker=broker,
        mode=record.get("mode", "agent"),
        system=record.get("agent_system"),
        base_url=record.get("base_url"),
        api_key=record.get("api_key"),
        relay_id=record.get("relay_id"),
        relay_charge=_job_charge(record),
        # A job step's session can be stopped from any worker (job probes).
        stoppable=bool((record.get("metadata") or {}).get("job_step")),
    )
    request.app.state.runners[record["session_id"]] = runner

    async def _boot() -> None:
        try:
            # Agent mode needs the per-session e2b box up front (its clip/frame
            # tools run in it). Fast mode does NOT boot here: if the vision provider
            # accepts the whole video as a URL it never needs a box, so we defer and
            # boot lazily only when the media plan falls back to frame extraction
            # (runner._ensure_media_box). inprocess needs no box (host range proxy).
            if record.get("mode") != "fast" and settings.sandbox_backend == "e2b":
                await runner.start_sandbox()
            await store.update_session(record["session_id"], lambda r: {
                **r, "status": "ready",
                "sandbox": {**(r.get("sandbox") or {}), "id": runner.sandbox_id, "status": "ready"},
            })
        except Exception:
            pass

    asyncio.create_task(_boot(), name=f"sandbox-boot-{record["session_id"]}")
    return _session_resource(record)


@router.get("/sessions")
async def list_sessions(request: Request, limit: int = Query(50)) -> dict:
    """List sessions (newest first) so Studio can show real, server-side history
    across browsers/reinstalls instead of localStorage. Not part of the Managed
    Agents SDK surface; Studio-facing."""
    owner = owner_of(request)
    # A user (X-Ambient-Owner) lists only their own sessions.
    recs = await request.app.state.store.list_sessions(limit=limit, **({"owner": owner} if owner else {}))
    return {"data": [_session_resource(r) for r in recs], "has_more": False}


@router.get("/sessions/{session_id}")
async def get_session(session_id: str, request: Request) -> dict:
    record = await request.app.state.store.get_session(session_id)
    if record is None:
        raise not_found("session", session_id)
    return _session_resource(record)


# --------------------------------------------------------------------------
# Events: send (input) + stream (output)
# --------------------------------------------------------------------------

def _extract_user_text(event: dict) -> Optional[str]:
    """Pull plain text out of a Managed Agents input event (a user.message)."""
    if not isinstance(event, dict):
        return None
    content = event.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(p for p in parts if p).strip() or None
    # Some shapes nest under message: {"message": {"content": ...}}
    msg = event.get("message")
    if isinstance(msg, dict):
        return _extract_user_text(msg)
    return None


def _job_charge(record: dict) -> Optional[dict]:
    """For a job step's session on a relay: the run item its model calls are for
    (metadata.job_charge, set by the jobs engine), so an answer that comes after
    the session gave up on it is still charged to that run. The owner is the
    session's own, never the caller's say."""
    charge = (record.get("metadata") or {}).get("job_charge")
    if not record.get("relay_id") or not isinstance(charge, dict):
        return None
    run_id, item_id = charge.get("run_id"), charge.get("item_id")
    if not isinstance(run_id, str) or not isinstance(item_id, str):
        return None
    return {"run_id": run_id[:100], "item_id": item_id[:200], "owner": record.get("owner") or ""}


async def _get_or_rehydrate_runner(session_id: str, request: Request) -> Optional[SessionRunner]:
    """Return this worker's cached runner, or rebuild one from the store.

    A worker that didn't create the session (or that restarted) has no runner in
    memory. We reconstruct it from the persisted session record + `messages`, and
    reattach to the live sandbox (e2b reconnect by id; no-op for inprocess).
    Caller must already hold the ownership lease.
    """
    runner = request.app.state.runners.get(session_id)
    if runner is not None:
        return runner
    store = request.app.state.store
    record = await store.get_session(session_id)
    if record is None:
        return None
    messages = await store.get_messages(session_id)
    sandbox = record.get("sandbox") or {}
    runner = SessionRunner(
        session_id=session_id,
        video_id=record["video_id"],
        collection_id=record.get("collection_id"),
        video_ids=record.get("video_ids"),
        model=record["model"],
        max_turns_per_run=record["max_turns_per_run"],
        run_budget=record.get("run_budget"),
        backend=sandbox.get("backend") or settings.sandbox_backend,
        limits=SandboxLimits(**(sandbox.get("limits") or {})),
        store=store,
        broker=request.app.state.broker,
        messages=messages or None,
        mode=record.get("mode", "agent"),
        system=record.get("agent_system"),
        base_url=record.get("base_url"),
        api_key=record.get("api_key"),
        relay_id=record.get("relay_id"),
        relay_charge=_job_charge(record),
        # A job step's session can be stopped from any worker (job probes).
        stoppable=bool((record.get("metadata") or {}).get("job_step")),
    )
    await runner.attach_sandbox(sandbox)
    request.app.state.runners[session_id] = runner
    return runner


@router.post("/sessions/{session_id}/events")
async def send_events(session_id: str, request: Request, body: dict[str, Any] = Body(...)) -> dict:
    store = request.app.state.store
    broker = request.app.state.broker
    session_record = await store.get_session(session_id)
    if session_record is None:
        raise not_found("session", session_id)

    events = body.get("events")
    output_structure = body.get("output_structure")
    if not isinstance(events, list) or not events:
        raise bad_request("body.events must be a non-empty list")

    text = None
    for ev in events:
        text = _extract_user_text(ev) or text

    if not text:
        raise bad_request("no user text found in events[].content")
    await _require_allowed(broker, session_record)
    if session_record.get("relay_id") and not await relays.connected(broker, session_record["relay_id"]):
        raise _needs_relay(session_record["relay_id"])

    # Claim run ownership across all workers. A held lease means a run is already
    # in flight (here or on another worker). The runner releases it when the run
    # completes.
    if not await broker.claim(session_id):
        raise conflict("a run is already in flight for this session")
    try:
        log.info(f"Sending user message for session {session_id}")
        # Server-wide and per-user run limits (429 when full). The runner gives
        # the slots back when the run ends.
        await concurrency.acquire(broker, session_id, concurrency.user_id_of(session_record))
        runner = await _get_or_rehydrate_runner(session_id, request)
        if runner is None:
            raise not_found("session", session_id)
        record = await store.append_event(session_id, "user.message", {"content": text})
        # A public-scope caller can lower the session's caps but not raise them.
        ceiling = run_caps.public_ceiling() if public_only(request) or session_record.get("owner") else None
        runner.run_caller = usage_log.caller(request, session_record)
        await runner.submit_user_message(text, output_structure=output_structure,
                                         caps_ceiling=ceiling)
    except SandboxNotReady:
        # Creator worker is still booting the sandbox; release and let the client retry.
        await concurrency.release(broker, session_id)
        await broker.release(session_id)
        raise conflict("session sandbox is still starting; retry shortly")
    except relays.NeedsRelay:
        await concurrency.release(broker, session_id)
        await broker.release(session_id)
        raise _needs_relay(session_record["relay_id"])
    except Exception:
        await concurrency.release(broker, session_id)
        await broker.release(session_id)
        raise
    return {"event_id": record["event_id"], "seq": record["seq"], "accepted_at": record["ts"]}


def _needs_relay(relay_id: str) -> APIError:
    return APIError(503, "needs_relay", f"no relay is connected for {relay_id}: this session's model calls "
                    "run on its user's own key, through their relay", {"relay_id": relay_id})


def _to_managed_events(ev: dict) -> list[dict]:
    """Map one Ambient runner event into zero or more Managed Agents session events.

    The Anthropic SDK's stream decoder only yields events whose SSE name (== the
    data `type` discriminator) is in its allowlist, and constructs each into a
    member of BetaManagedAgentsStreamSessionEvents. So we emit exactly those
    shapes:
        run.started            -> session.status_running
        agent.reasoning        -> agent.thinking (reasoning text attached)
        tool.scheduled         -> agent.tool_use
        tool.result            -> agent.tool_result
        tool.failed            -> agent.tool_result (is_error)
        span.model_request_end -> span.model_request_end (per-request token usage)
        error                  -> session.error
        run.completed          -> agent.message (the answer) + session.status_idle
        user.message           -> user.message
    Everything else (turn.*, tool.started/progress, per-token chunks,
    status_changed) is dropped — it has no SDK-visible counterpart.
    """
    etype = ev["type"]
    p = ev["payload"]
    ts = ev["ts"]

    if etype == "run.started":
        return [{"type": "session.status_running", "id": _new_id("evt"), "processed_at": ts}]

    if etype == "agent.reasoning":
        # `agent.thinking` is a progress signal in the SDK schema (no content
        # field), but the SDK's models allow extra fields, so we attach the
        # reasoning text as `content` for clients that want to render it.
        text = str(p.get("reasoning") or "")
        if not text:
            return []
        return [{
            "type": "agent.thinking",
            "id": _new_id("evt"),
            "content": [{"type": "text", "text": text}],
            "processed_at": ts,
        }]

    if etype == "span.model_request_end":
        usage = p.get("usage") or {}
        return [{
            "type": "span.model_request_end",
            "id": _new_id("evt"),
            "model_request_start_id": p.get("run_id") or _new_id("evt"),
            "is_error": False,
            "model_usage": {
                "input_tokens": int(usage.get("input_tokens") or 0),
                "output_tokens": int(usage.get("output_tokens") or 0),
                "cache_read_input_tokens": int(usage.get("cache_read_input_tokens") or 0),
                "cache_creation_input_tokens": int(usage.get("cache_creation_input_tokens") or 0),
            },
            # Extra (non-schema) fields for richer clients.
            "source": p.get("source"),
            "model": p.get("model"),
            "cost": p.get("cost"),
            "processed_at": ts,
        }]

    if etype == "error":
        return [{
            "type": "session.error",
            "id": _new_id("evt"),
            "error": {
                "type": "unknown_error",
                "code": p.get("code"),
                "message": str(p.get("message") or p.get("code") or "error"),
                "retry_status": {"type": "terminal"},
            },
            "processed_at": ts,
        }]

    if etype == "tool.scheduled":
        return [{
            "type": "agent.tool_use",
            "id": p.get("tool_use_id") or _new_id("evt"),
            "name": p.get("name"),
            "input": p.get("input") or {},
            "processed_at": ts,
        }]

    if etype == "tool.result":
        return [{
            "type": "agent.tool_result",
            "id": _new_id("evt"),
            "tool_use_id": p.get("tool_use_id"),
            "content": [{"type": "text", "text": str(p.get("analysis") or "")}],
            "is_error": False,
            # Extra (non-SDK) field: clip/frame media the tool produced, so Studio
            # can expand a tool chip into previews. The official SDK ignores it.
            "attachments": p.get("attachments") or [],
            "processed_at": ts,
        }]

    if etype == "tool.failed":
        return [{
            "type": "agent.tool_result",
            "id": _new_id("evt"),
            "tool_use_id": p.get("tool_use_id"),
            "content": [{"type": "text", "text": str((p.get("error") or {}).get("message", "tool failed"))}],
            "is_error": True,
            "processed_at": ts,
        }]

    if etype == "run.completed":
        out: list[dict] = []
        answer = p.get("answer")
        if answer:
            out.append({
                "type": "agent.message",
                "id": _new_id("evt"),
                "content": [{"type": "text", "text": answer}],
                "processed_at": ts,
            })
        stop = p.get("stop_reason")
        out.append({
            "type": "session.status_idle",
            "id": _new_id("evt"),
            "stop_reason": "end_turn" if stop in (None, "end_turn") else stop,
            # Extra (non-schema) field: cumulative session usage snapshot so the
            # client can render totals without a separate session fetch.
            "usage": p.get("usage") or {},
            "processed_at": ts,
        })
        return out

    if etype == "user.message":
        return [{
            "type": "user.message",
            "id": _new_id("evt"),
            "content": [{"type": "text", "text": str(p.get("content") or "")}],
            "processed_at": ts,
        }]

    if etype == "chat.completion.chunk":
        # Forward incremental reasoning + answer text so clients can render
        # token-by-token. (The official SDK ignores unknown event names; the demo
        # UI renders them.)
        content_delta = ""
        reasoning_delta = ""
        for ch in (p.get("choices") or []):
            d = ch.get("delta") or {}
            if isinstance(d.get("content"), str):
                content_delta += d["content"]
            r = d.get("reasoning") or d.get("reasoning_content")
            if isinstance(r, str):
                reasoning_delta += r
        out: list[dict] = []
        if reasoning_delta:
            out.append({"type": "agent.reasoning.delta", "id": _new_id("evt"),
                        "reasoning": reasoning_delta, "processed_at": ts})
        if content_delta:
            out.append({"type": "agent.message.delta", "id": _new_id("evt"),
                        "content": [{"type": "text", "text": content_delta}], "processed_at": ts})
        return out

    return []


# Page size for replaying a session's durable event log over SSE. A run persists
# one event per streamed LLM chunk, so a single long run is tens of thousands of
# events — replay must page through the log, not read one fixed-size window.
_REPLAY_PAGE = 2000


async def _replay_anchor(store, session_id: str) -> int:
    """`after_seq` for a fresh (cursor-less) stream: just before the latest run's
    start, so the replay covers the current run only.

    Anchors on the latest `user.message` as well as `run.started`: the client
    sends its message (persisted synchronously) and *then* opens the stream, but
    the run task that emits `run.started` may not have run yet. Anchoring only on
    run.started would race and replay the *previous* run instead.

    This must look at the newest boundary in the whole log. It used to scan only
    the first 10,000 events, so once an earlier run exceeded that, a follow-up's
    stream anchored on turn 1 and replayed it before the new turn."""
    return max(0, await store.latest_run_start_seq(session_id) - 1)


async def _iter_event_log(store, session_id: str, after_seq: int, page_size: int = _REPLAY_PAGE):
    """Yield every persisted event after `after_seq`, in seq order, paging through
    the log. (A single page used to truncate any run longer than it: the replay
    stopped mid-run and fell into a live tail that never re-sends history, so a
    resumed run came back partial and the stream never closed.)"""
    cursor = after_seq
    while True:
        page = await store.list_events(session_id, after_seq=cursor, limit=page_size)
        for ev in page:
            yield ev
        if len(page) < page_size:
            return
        cursor = page[-1]["seq"]


@router.get("/sessions/{session_id}/events/stream")
async def stream_events(
    session_id: str,
    request: Request,
    after_seq: int = Query(0),
):
    store = request.app.state.store
    broker = request.app.state.broker
    record = await store.get_session(session_id)
    if record is None:
        raise not_found("session", session_id)

    async def gen():
        last_event_id = request.headers.get("last-event-id")
        replay_after = after_seq
        if last_event_id:
            try:
                replay_after = max(replay_after, int(last_event_id))
            except ValueError:
                pass

        # When the SDK opens a fresh stream (no cursor), scope the replay to the
        # latest run only — see _replay_anchor.
        if not last_event_id and after_seq == 0:
            replay_after = max(replay_after, await _replay_anchor(store, session_id))

        def emit(ev: dict):
            out = []
            for me in _to_managed_events(ev):
                out.append({"event": me["type"], "id": str(ev["seq"]), "data": json.dumps(me)})
            return out

        # Subscribe to the Redis fan-out *before* the catch-up replay so no live
        # event is lost in the gap; the seq dedupe below drops any overlap. This
        # is what lets a stream on one worker tail a run executing on another.
        sub = await broker.subscribe(session_id)
        try:
            seen_max = replay_after
            # Replay from the durable log, closing on run end (run-scoped). Pages
            # through the whole log: a run is often far longer than one page.
            async with contextlib.aclosing(_iter_event_log(store, session_id, replay_after)) as log_events:
                async for ev in log_events:
                    seen_max = max(seen_max, ev["seq"])
                    for frame in emit(ev):
                        yield frame
                    if ev["type"] == "run.completed":
                        return

            # Live tail from Redis pub/sub.
            while True:
                if await request.is_disconnected():
                    return
                ev = await sub.get(timeout=15)
                if ev is None:
                    continue
                if ev.get("__close__"):
                    return
                if ev["seq"] <= seen_max:
                    continue
                seen_max = ev["seq"]
                for frame in emit(ev):
                    yield frame
                if ev["type"] == "run.completed":
                    return
        finally:
            await sub.close()

    return EventSourceResponse(gen())


@router.get("/sessions/{session_id}/events")
async def list_events(
    session_id: str,
    request: Request,
    after_seq: int = Query(0),
    limit: int = Query(1000),
):
    store = request.app.state.store
    if await store.get_session(session_id) is None:
        raise not_found("session", session_id)
    raw = await store.list_events(session_id, after_seq=after_seq, limit=limit)
    data = []
    max_seq = after_seq
    for ev in raw:
        # Attach the raw event seq to each mapped event so pollers (Studio) can
        # page with `after_seq` and fetch only new events instead of re-reading
        # the whole (reasoning-heavy) log each tick.
        for me in _to_managed_events(ev):
            me["seq"] = ev["seq"]
            data.append(me)
        max_seq = max(max_seq, ev["seq"])
    return {"data": data, "has_more": len(raw) >= limit, "last_seq": max_seq}
