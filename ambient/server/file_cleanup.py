"""What goes with a video when its file row is deleted.

Removing the row alone left the video searchable and its copies on disk and in
object storage. ``purge_file`` removes the rest:

- its segments and vectors in the index, so search and the agent's tools stop
  returning it;
- the engine's own copy under ``VIDEO_FOLDER`` (a link made by an import is
  removed, the file it points at is not; nothing outside that folder is touched);
- the engine's copy in object storage (keys under ``S3_VIDEO_BASE_KEY`` only);
- its poster and thumbnails.

Each step is best-effort: a failure is logged and the rest still runs.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Optional

from ambient.config import settings

log = logging.getLogger(__name__)


def _inside_video_folder(path: str) -> bool:
    root = os.path.abspath(settings.video_folder or "")
    # abspath, not realpath: an import's link lives in the folder though its target doesn't.
    return bool(settings.video_folder) and os.path.abspath(path).startswith(root + os.sep)


def _remove_local(path: Optional[str]) -> bool:
    if not path or not os.path.lexists(path) or not _inside_video_folder(path):
        return False
    try:
        os.remove(path)
        return True
    except OSError as exc:
        log.warning("could not remove %s: %s", path, exc)
        return False


def _remove_object(key: Optional[str]) -> bool:
    base = (settings.s3_video_base_key or "").strip("/")
    if not key or not settings.s3_bucket or not base or not key.startswith(base + "/"):
        return False
    try:
        from ambient.utils.s3 import get_s3_client
        client = get_s3_client()
        client.s3.delete_object(Bucket=client.bucket, Key=key)
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("could not delete object %s: %s", key, exc)
        return False


async def purge_file(index: Any, rec: dict) -> dict:
    """Remove everything kept for a deleted file row. Returns what was removed."""
    video_id = rec.get("video_id") or rec.get("id")
    removed = {"index": False, "local": False, "object": False, "thumbnails": False}
    if index is not None and video_id:
        try:
            await index.delete_video(video_id)
            await index.delete_annotations(video_id)
            removed["index"] = True
        except Exception:  # noqa: BLE001
            log.exception("could not remove %s from the index", video_id)
    removed["local"] = _remove_local(rec.get("local_path"))
    if video_id:
        # A video fetched after it was recorded (an import that left it at its source,
        # or one fetched again after eviction) sits at VIDEO_FOLDER/<id>.<ext>.
        from ambient.index import media
        cached = media.local_source(video_id)
        if cached and cached != rec.get("local_path"):
            removed["local"] = _remove_local(cached) or removed["local"]
    removed["object"] = await asyncio.to_thread(_remove_object, rec.get("r2_key"))
    if video_id:
        from ambient.server import thumbnails
        removed["thumbnails"] = await thumbnails.remove_all(video_id)
    return removed
