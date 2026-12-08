"""Still images for videos: one poster per video and one thumbnail per segment.

Indexing writes them once (``prewarm``); ``GET /files/{id}/thumbnail`` serves
them. One asked for that was never written (a video indexed before this
existed, an odd timestamp) is made then and kept, so each image costs ffmpeg at
most once. They live in object storage under ``thumbs/<video_id>/`` when a
bucket is configured, else under ``VIDEO_FOLDER/.thumbs/``.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import shutil
import time
from collections import OrderedDict
from typing import Any, Iterable, Optional

from ambient.config import settings
from ambient.index import media

log = logging.getLogger(__name__)

BASE_KEY = "thumbs"
# Object keys seen to exist -> when. Each worker keeps its own, and another
# worker may delete the object (re-import, delete), so an entry is believed
# only for a while.
_known: "OrderedDict[str, float]" = OrderedDict()
_KNOWN_MAX = 50_000
_KNOWN_SECONDS = 300.0


def thumb_time(start: float, end: float) -> float:
    """The moment shown for a span: just inside it, where the picture has settled."""
    return round(max(0.0, start) + min(0.5, max(0.0, end - start) / 2), 1)


def poster_time(duration: Optional[float]) -> float:
    return round(min(1.0, (duration or 10.0) * 0.1), 1)


def _name(t: float) -> str:
    return f"{int(round(max(0.0, t) * 10)):08d}.jpg"


def object_key(video_id: str, t: float) -> str:
    return f"{BASE_KEY}/{video_id}/{_name(t)}"


def _local_dir(video_id: str) -> str:
    return os.path.join(settings.video_folder, ".thumbs", video_id)


def _local_path(video_id: str, t: float) -> str:
    return os.path.join(_local_dir(video_id), _name(t))


def in_bucket() -> bool:
    return bool(settings.s3_bucket)


def _s3():
    from ambient.server import media_urls
    return media_urls._s3()


def _remember(key: str) -> None:
    _known[key] = time.monotonic()
    _known.move_to_end(key)
    while len(_known) > _KNOWN_MAX:
        _known.popitem(last=False)


async def render(video_id: str, t: float, duration: Optional[float] = None) -> bytes:
    """One JPEG frame at ``t`` (ffmpeg)."""
    frames = await media.sample_frames(video_id, t, t + 0.2, 1, max_dim=settings.thumbnail_max_dim,
                                       duration=duration)
    url = frames[0].frame_url if frames else ""
    if not url.startswith("data:") or "," not in url:
        raise RuntimeError(f"no frame at {t}s of {video_id}")
    return base64.b64decode(url.split(",", 1)[1])


def _put_object(key: str, data: bytes) -> None:
    c = _s3()
    c.s3.put_object(Bucket=c.bucket, Key=key, Body=data, ContentType="image/jpeg",
                    CacheControl="public, max-age=31536000, immutable")


def _write_local(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


async def _exists(video_id: str, t: float, fresh: bool = False) -> bool:
    """``fresh`` asks storage even when this worker remembers the object."""
    if not in_bucket():
        return os.path.exists(_local_path(video_id, t))
    key = object_key(video_id, t)
    seen = _known.get(key)
    if seen is not None and not fresh and time.monotonic() - seen < _KNOWN_SECONDS:
        return True
    _known.pop(key, None)
    if await asyncio.to_thread(lambda: _s3().object_exists(key)):
        _remember(key)
        return True
    return False


async def ensure(video_id: str, t: float, duration: Optional[float] = None, fresh: bool = False) -> bool:
    """Make sure the thumbnail at ``t`` is stored. True when this call made it."""
    if await _exists(video_id, t, fresh=fresh):
        return False
    data = await render(video_id, t, duration)
    if in_bucket():
        key = object_key(video_id, t)
        await asyncio.to_thread(_put_object, key, data)
        _remember(key)
    else:
        await asyncio.to_thread(_write_local, _local_path(video_id, t), data)
    return True


async def get(video_id: str, t: float, duration: Optional[float] = None) -> dict:
    """``{"key": ...}`` for one in object storage, else ``{"path": ...}`` on this host."""
    await ensure(video_id, t, duration)
    return {"key": object_key(video_id, t)} if in_bucket() else {"path": _local_path(video_id, t)}


async def prewarm(video_id: str, spans: Iterable[tuple[float, float]], duration: Optional[float]) -> int:
    """Write the poster and a thumbnail per span. Returns how many were written;
    a failure is logged and never raised (a missing one is made when asked for)."""
    times = [poster_time(duration)]
    for start, end in spans:
        t = thumb_time(start, end)
        if t not in times:
            times.append(t)
    times = times[: max(1, int(settings.thumbnail_max_per_video))]
    gate = asyncio.Semaphore(4)
    made = 0

    async def one(t: float) -> None:
        nonlocal made
        async with gate:
            try:
                # Indexing follows a delete or re-import, maybe done by another
                # worker: don't trust what this one remembers.
                new = await ensure(video_id, t, duration, fresh=True)
                made += int(new)
            except Exception as exc:  # noqa: BLE001 - thumbnails never fail indexing
                log.warning("thumbnail %s@%.1f failed: %s", video_id, t, exc)

    await asyncio.gather(*(one(t) for t in times))
    return made


def _remove_all(video_id: str) -> bool:
    removed = False
    d = _local_dir(video_id)
    if settings.video_folder and os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
        removed = True
    if in_bucket():
        c = _s3()
        prefix = f"{BASE_KEY}/{video_id}/"
        token: Any = None
        while True:
            kw = {"Bucket": c.bucket, "Prefix": prefix, **({"ContinuationToken": token} if token else {})}
            page = c.s3.list_objects_v2(**kw)
            keys = [{"Key": o["Key"]} for o in page.get("Contents") or []]
            if keys:
                c.s3.delete_objects(Bucket=c.bucket, Delete={"Objects": keys})
                removed = True
                for k in keys:
                    _known.pop(k["Key"], None)
            token = page.get("NextContinuationToken")
            if not token:
                break
    return removed


async def remove_all(video_id: str) -> bool:
    """Delete every thumbnail of a video (used when the video is deleted or re-indexed)."""
    try:
        return await asyncio.to_thread(_remove_all, video_id)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not remove thumbnails of %s: %s", video_id, exc)
        return False
