"""Public scope: what a caller sees when it acts for someone who is not an admin.

A request that sends ``X-Ambient-Scope: public`` reads only public collections
and their videos, and can't change the library. The Studio sends it for members;
admins and direct API clients leave it out and see everything.

On the full key the header narrows one request and is not a credential:
whoever holds that key can leave it out. The read key (``API_KEY_READ``) is the
credential form: every request made with it is in the public scope.
"""
from __future__ import annotations

import re
from typing import Optional

from fastapi import Request

from ambient.server.errors import APIError, bad_request, not_found

SCOPE_HEADER = "x-ambient-scope"

VISIBILITIES = ("private", "public")

# (method, route path) pairs a public-scope caller may use. Anything else that
# these routers serve is refused, so a new route is closed until it is listed.
_ALLOWED = {
    ("GET", "/v1/index/capabilities"),
    ("GET", "/v1/collections"),
    ("GET", "/v1/collections/{collection_id}"),
    ("GET", "/v1/collections/{collection_id}/videos"),
    ("GET", "/v1/collections/{collection_id}/tables/files"),
    ("GET", "/v1/collections/{collection_id}/tables/files/{name}"),
    ("GET", "/v1/moments"),
    ("GET", "/v1/moments/frames"),
    ("GET", "/v1/files"),
    ("GET", "/v1/files/{file_id}"),
    ("GET", "/v1/files/{file_id}/content"),
    ("GET", "/v1/files/{file_id}/url"),
    ("GET", "/v1/files/{file_id}/thumbnail"),
    ("GET", "/v1/files/{file_id}/segments"),
    ("GET", "/v1/files/{file_id}/transcript"),
    ("GET", "/v1/files/{file_id}/annotations"),
    ("GET", "/v1/collections/{collection_id}/annotation_layers"),
    ("GET", "/v1/collections/{collection_id}/details"),
    ("GET", "/v1/files/{file_id}/details"),
    ("POST", "/v1/search"),
    ("POST", "/v1/sessions"),
    ("GET", "/v1/sessions/{session_id}"),
    ("POST", "/v1/sessions/{session_id}/events"),
    ("GET", "/v1/sessions/{session_id}/events"),
    ("GET", "/v1/sessions/{session_id}/events/stream"),
}


def public_only(request: Request) -> bool:
    # The read key and member keys (ambient/server/auth.py) are always in the
    # public scope, whatever the header says.
    state = getattr(request, "state", None)
    if getattr(state, "read_only", False) or getattr(state, "owner", None):
        return True
    value = (request.headers.get(SCOPE_HEADER) or "").strip().lower()
    if value and value != "public":
        # An unknown value must not fall back to seeing everything.
        raise bad_request(f"{SCOPE_HEADER} must be 'public' when set")
    return value == "public"


def owner_of(request: Request) -> Optional[str]:
    """The user a request acts for, or None for an admin (or the read key).
    Set only by a member key that matches that user (ambient/server/auth.py),
    so it cannot be claimed with a header alone."""
    return getattr(getattr(request, "state", None), "owner", None)


# Videos looked up per query when checking a long list.
_CHECK_BATCH = 5000


async def public_video_ids(request: Request, video_ids: list[str]) -> None:
    """404 for the first video that is not in a public collection: what a user
    (an owner) may name in a job, whatever scope the request is in. Long lists
    are looked up a batch at a time, not one video at a time."""
    public = await public_collection_ids(request)
    store = request.app.state.store
    batched = getattr(store, "collections_of", None)
    for i in range(0, len(video_ids), _CHECK_BATCH):
        chunk = video_ids[i:i + _CHECK_BATCH]
        if batched is not None:
            found = await batched(chunk)
        else:
            found = {v: (rec or {}).get("collection_id") for v in chunk
                     if (rec := await store.get_file(v)) is not None}
        for video_id in chunk:
            if video_id not in found or found[video_id] not in public:
                raise not_found("video", video_id)


def is_public(collection: Optional[dict]) -> bool:
    return (collection or {}).get("visibility") == "public"


async def require_scope_allows(request: Request) -> None:
    """Router dependency: refuse routes a public-scope caller may not use, and
    sessions of another user to a caller acting for one (X-Ambient-Owner)."""
    owner = owner_of(request)
    session_id = request.path_params.get("session_id")
    if session_id and (owner or public_only(request)):
        # A member's session is reachable by that member and by admins only:
        # not by another member, and not by the read key or the public scope.
        record = await request.app.state.store.get_session(session_id)
        # (Both None: a session nobody owns, reached in the public scope as before.)
        if record is None or (record.get("owner") or None) != owner:
            raise not_found("session", session_id)
    if not public_only(request):
        return
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    # A member also reaches their own jobs (filtered to them in routes/jobs.py).
    member_route = bool(owner) and isinstance(path, str) and path.startswith("/v1/jobs")
    if (request.method, path) not in _ALLOWED and not member_route:
        raise APIError(403, "forbidden", "this route is not available in the public scope")
    session_id = request.path_params.get("session_id")
    if session_id:
        # A session is reachable only while what it covers is public.
        record = await request.app.state.store.get_session(session_id)
        if record is None:
            raise not_found("session", session_id)
        try:
            await check_session(request, record)
        except APIError:
            raise not_found("session", session_id)


async def _collection(request: Request, collection_id: Optional[str]) -> Optional[dict]:
    index = getattr(request.app.state, "index", None)
    if index is None or not collection_id:
        return None
    return await index.get_collection(collection_id)


async def public_collection_ids(request: Request) -> set[str]:
    index = getattr(request.app.state, "index", None)
    if index is None:
        return set()
    return {c["id"] for c in await index.list_collections() if is_public(c)}


def check_collection(request: Request, collection: dict) -> None:
    """404 when a public-scope caller asks for a private collection, the same
    answer as for one that doesn't exist."""
    if public_only(request) and not is_public(collection):
        raise not_found("collection", collection.get("id") or "")


async def check_file(request: Request, file_id: str, rec: Optional[dict] = None) -> None:
    """404 when a public-scope caller asks for a video outside a public
    collection. Pass ``rec`` when the file row is already loaded."""
    if not public_only(request):
        return
    if rec is None:
        rec = await request.app.state.store.get_file(file_id)
    if rec is None or not is_public(await _collection(request, rec.get("collection_id"))):
        raise not_found("file", file_id)


async def check_files(request: Request, file_ids: list[str]) -> None:
    if not public_only(request):
        return
    public = await public_collection_ids(request)
    store = request.app.state.store
    for file_id in file_ids:
        rec = await store.get_file(file_id)
        if rec is None or rec.get("collection_id") not in public:
            raise not_found("file", file_id)


async def check_session(request: Request, record: dict, public: Optional[bool] = None) -> None:
    """A public-scope caller may only use a session over public videos.
    `public=True` holds any caller to that (a user's session)."""
    if public and not public_only(request):
        if record.get("collection_id"):
            if not is_public(await _collection(request, record["collection_id"])):
                raise not_found("collection", record["collection_id"])
        else:
            await public_video_ids(request, list(record.get("video_ids") or [record.get("video_id") or ""]))
        return
    if not (public_only(request) if public is None else public):
        return
    if record.get("collection_id"):
        col = await _collection(request, record["collection_id"])
        check_collection(request, col or {"id": record["collection_id"]})
    elif record.get("video_ids"):
        await check_files(request, record["video_ids"])
    else:
        await check_file(request, record.get("video_id") or "")
