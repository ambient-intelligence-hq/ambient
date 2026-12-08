"""Where a browser should fetch a video's bytes from.

A video whose source is in object storage is served from there, not through
this server: a plain public URL when its collection is public and
``MEDIA_PUBLIC_BASE`` names a public bucket or CDN, else a signed URL that
expires. A video that only exists on this host has no URL; callers fall back
to ``GET /files/{id}/content``.
"""
from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any, Optional
from urllib.parse import quote

from ambient.config import settings

_client: Any = None


def _s3():
    global _client
    if _client is None:
        from ambient.utils.s3 import get_s3_client
        _client = get_s3_client()
    return _client


def object_key(rec: dict) -> Optional[str]:
    """The object-storage key of a video's source, if it was stored there."""
    return rec.get("r2_key") or None


def public_url(key: str) -> Optional[str]:
    base = (settings.media_public_base or "").strip().rstrip("/")
    return f"{base}/{quote(key)}" if base else None


async def signed_url(key: str, ttl: Optional[int] = None) -> tuple[str, str]:
    """(url, ISO expiry) for a private object."""
    ttl = int(ttl or settings.media_url_ttl_seconds)
    url = await asyncio.to_thread(lambda: _s3().get_presigned_url(key, expires_in=ttl))
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=ttl)
    return url, expires.strftime("%Y-%m-%dT%H:%M:%SZ")


async def url_for(rec: dict, *, collection_public: bool) -> dict:
    """``{"url", "kind", "expires_at"}``; ``url`` is None when only this host has the bytes."""
    key = object_key(rec)
    if not key:
        return {"url": None, "kind": "content", "expires_at": None}
    if collection_public:
        url = public_url(key)
        if url:
            return {"url": url, "kind": "public", "expires_at": None}
    url, expires = await signed_url(key)
    return {"url": url, "kind": "signed", "expires_at": expires}
