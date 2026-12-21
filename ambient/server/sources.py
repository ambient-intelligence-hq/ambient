"""Where a video's source file is, and getting it back onto this host.

A video's file in ``VIDEO_FOLDER`` is a cache: the record says where the video
came from (``r2_key`` in object storage, or ``source_uri`` at the place it was
imported from), so a host that does not have the file (another replica, a new
container after a redeploy, a file evicted to make room) fetches it again.

``ensure_local`` is called where work on a video starts: an index job, a
session's first run, Studio's player. Readers below that keep reading the local
file, or range-read object storage as before.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Optional

from ambient.config import settings
from ambient.index import media
from ambient.index.connectors import build_connector, materialize
from ambient.index.types import SourceRef
from ambient.server import media_urls
from ambient.utils.s3 import get_s3_client

log = logging.getLogger(__name__)

# Sources a video can be fetched from again. A "file" source is a path on the
# host that imported it, which another host does not have.
_REFETCHABLE = ("hf", "s3", "r2", "gs")
_locks: dict[str, asyncio.Lock] = {}


class SourceMissing(RuntimeError):
    """The video's file is not on this host and there is nowhere to fetch it from."""


def _bucket() -> Optional[str]:
    try:
        return get_s3_client().bucket or None
    except Exception:  # noqa: BLE001 - no storage configured
        return None


def origin(rec: dict) -> Optional[str]:
    """Where a video's file can be fetched from: "bucket", "source" or None."""
    if media_urls.object_key(rec) and _bucket():
        return "bucket"
    if rec.get("source_uri") and rec.get("source_type") in _REFETCHABLE:
        return "source"
    return None


def missing_message(video_id: str, rec: Optional[dict]) -> str:
    where = (rec or {}).get("source_uri") or "an upload"
    return (f"the source file of {video_id} is not on this server and cannot be fetched again "
            f"(it came from {where}, and no copy is in object storage). Import or upload it again.")


def _from_bucket(rec: dict) -> str:
    key = media_urls.object_key(rec)
    os.makedirs(settings.video_folder, exist_ok=True)
    dest = os.path.join(settings.video_folder, f"{rec['video_id']}{os.path.splitext(key)[1] or '.mp4'}")
    if os.path.islink(dest):
        os.remove(dest)          # a link to a file that is gone
    client = get_s3_client()
    client.s3.download_file(client.bucket, key, dest + ".part")
    os.replace(dest + ".part", dest)
    return dest


async def _from_source(rec: dict) -> str:
    span = rec.get("source_span")
    ref = SourceRef(uri=rec["source_uri"], source_type=rec["source_type"],
                    span=(float(span[0]), float(span[1])) if span else None,
                    filename=rec.get("filename"), meta=dict(rec.get("metadata") or {}))
    return await materialize(await build_connector(rec["source_uri"]).open(ref), rec["video_id"])


async def ensure_local(store: Any, video_id: str, *, whole: bool = True) -> Optional[str]:
    """The video's file on this host, fetched from its origin if it is not here.

    ``whole=False`` is for readers that can range-read object storage (the
    agent's media tools): a video kept there is left there, and None is returned.
    Raises SourceMissing when the file is gone and nothing can bring it back."""
    local = media.local_source(video_id)
    if local:
        return local
    rec = await store.get_file(video_id)
    if rec is None:
        return None
    where = origin(rec)
    if where is None:
        raise SourceMissing(missing_message(video_id, rec))
    if where == "bucket" and not whole:
        return None
    async with _locks.setdefault(video_id, asyncio.Lock()):
        local = media.local_source(video_id)
        if local:
            return local
        try:
            path = await asyncio.to_thread(_from_bucket, rec) if where == "bucket" else await _from_source(rec)
        except Exception as exc:  # noqa: BLE001 - say what could not be fetched
            raise SourceMissing(f"could not fetch the source file of {video_id} from "
                                f"{'object storage' if where == 'bucket' else rec['source_uri']}: "
                                f"{type(exc).__name__}: {str(exc)[:300]}") from exc
        finally:
            _locks.pop(video_id, None)
    log.info("source of %s fetched again from %s", video_id, where)
    await trim_cache(store, keep={video_id})
    return path


def _cached() -> list[tuple[float, int, str, str]]:
    """(last used, bytes, video id, path) for each video file in the cache."""
    out = []
    try:
        names = os.listdir(settings.video_folder)
    except OSError:
        return out
    for name in names:
        vid, ext = os.path.splitext(name)
        path = os.path.join(settings.video_folder, name)
        if not vid.startswith("vid_") or ext.lower() not in media._LOCAL_EXTS or os.path.islink(path):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        out.append((max(st.st_atime, st.st_mtime), st.st_size, vid, path))
    return out


async def trim_cache(store: Any, keep: set[str] = frozenset()) -> int:
    """Keep the video cache under VIDEO_CACHE_MAX_GB (0 = no limit): remove the
    files used longest ago, but only ones that can be fetched again and are not
    being indexed. Returns how many were removed."""
    limit = float(settings.video_cache_max_gb or 0) * 1e9
    if limit <= 0:
        return 0
    files = await asyncio.to_thread(_cached)
    total, removed = sum(f[1] for f in files), 0
    for _, size, vid, path in sorted(files):
        if total <= limit:
            break
        if vid in keep:
            continue
        rec = await store.get_file(vid)
        if rec is None or origin(rec) is None or rec.get("index_status") in ("pending", "processing"):
            continue
        try:
            os.remove(path)
        except OSError:
            continue
        total -= size
        removed += 1
    if removed:
        log.info("video cache: removed %d file(s) to stay under %.1f GB", removed, limit / 1e9)
    return removed
