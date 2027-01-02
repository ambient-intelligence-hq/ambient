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
import errno
import logging
import os
import shutil
import time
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


class FetchFailed(RuntimeError):
    """The file could not be fetched this time, for a reason that can pass: no room
    on the disk yet, or a download that stalled or went too slowly. Try again later."""


class DiskFull(FetchFailed):
    """There is not enough disk for a video, even after removing every file that can
    be fetched again (counting what downloads in progress still have to write)."""


class FetchTimeout(FetchFailed):
    """A download from object storage went too slowly and was stopped."""


# Room to ask for when a download's size is not known in advance.
UNKNOWN_SIZE = 512 * 1024 * 1024
# A download from object storage slower than this on average is stopped (and the job
# tried again later), so a stalled fetch does not hold an index slot for many minutes.
# A read that gets no bytes at all fails sooner, on the client's read timeout.
FETCH_MIN_BYTES_PER_S = 1_000_000
FETCH_MIN_S = 300.0
_CHUNK = 8 * 1024 * 1024
_clock = time.monotonic          # patched in tests

# Downloads in progress on this host: video id -> [bytes expected, bytes written]. Room
# is made against the disk's free space less what these still have to write, so
# downloads that start together do not each count the same free space.
_inflight: dict[str, list[int]] = {}
_room = asyncio.Lock()


def _still_to_write() -> int:
    return sum(max(0, expected - written) for expected, written in list(_inflight.values()))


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


def _bucket_size(rec: dict) -> Optional[int]:
    """The size of the video's copy in object storage, or None if it cannot be read."""
    try:
        client = get_s3_client()
        size = client.s3.head_object(Bucket=client.bucket, Key=media_urls.object_key(rec)).get("ContentLength")
        return int(size) if size else None
    except Exception:  # noqa: BLE001 - the download itself will say what is wrong
        return None


def _from_bucket(rec: dict, size: Optional[int] = None) -> str:
    """Download the video's copy in object storage into the cache. The ``.part`` file
    is removed if the download fails, and the download is stopped if it goes slower
    than FETCH_MIN_BYTES_PER_S on average."""
    vid, key = rec["video_id"], media_urls.object_key(rec)
    os.makedirs(settings.video_folder, exist_ok=True)
    dest = os.path.join(settings.video_folder, f"{vid}{os.path.splitext(key)[1] or '.mp4'}")
    if os.path.islink(dest):
        os.remove(dest)          # a link to a file that is gone
    part = dest + ".part"
    limit = max(FETCH_MIN_S, (size or UNKNOWN_SIZE) / FETCH_MIN_BYTES_PER_S)
    deadline = _clock() + limit
    client = get_s3_client()
    body = None
    try:
        body = client.s3.get_object(Bucket=client.bucket, Key=key)["Body"]
        with open(part, "wb") as f:
            for chunk in body.iter_chunks(_CHUNK):
                f.write(chunk)
                if vid in _inflight:
                    _inflight[vid][1] += len(chunk)
                if _clock() > deadline:
                    raise FetchTimeout(f"the download of {vid} from object storage took longer than "
                                       f"{limit:.0f} s; it will be tried again")
        os.replace(part, dest)
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise
    finally:
        if body is not None:
            try:
                body.close()
            except Exception:  # noqa: BLE001
                pass
    return dest


def _no_space(exc: BaseException) -> bool:
    """Whether running out of disk is what ``exc`` (or what caused it) was."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _passing(exc: BaseException) -> bool:
    """Whether a failed download from object storage may work if tried again: a read
    or connection that timed out, or a response cut off part way."""
    try:
        from botocore.exceptions import HTTPClientError
    except ImportError:  # pragma: no cover - boto is a dependency
        return False
    return isinstance(exc, HTTPClientError)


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
        size = await asyncio.to_thread(_bucket_size, rec) if where == "bucket" else None
        need = size or rec.get("size_bytes") or UNKNOWN_SIZE
        place = "object storage" if where == "bucket" else rec["source_uri"]
        try:
            async with _room:                  # one download at a time decides what room is left
                await make_room(store, need, keep={video_id})
                _inflight[video_id] = [need, 0]
            path = await asyncio.to_thread(_from_bucket, rec, size) if where == "bucket" else await _from_source(rec)
        except FetchFailed:
            raise
        except Exception as exc:  # noqa: BLE001 - say what could not be fetched
            if _no_space(exc):
                raise DiskFull(f"the disk filled while fetching {video_id} from {place}; "
                               f"it will be tried again") from exc
            if where == "bucket" and _passing(exc):
                raise FetchFailed(f"could not fetch {video_id} from object storage this time "
                                  f"({type(exc).__name__}: {str(exc)[:200]}); it will be tried again") from exc
            raise SourceMissing(f"could not fetch the source file of {video_id} from {place}: "
                                f"{type(exc).__name__}: {str(exc)[:300]}") from exc
        finally:
            _inflight.pop(video_id, None)
            _locks.pop(video_id, None)
    log.info("source of %s fetched again from %s", video_id, where)
    if not rec.get("size_bytes") and hasattr(store, "update_file"):
        # Known sizes let the next fetch of this video ask for the room it needs.
        try:
            real = os.path.getsize(path)
            await store.update_file(video_id, lambda r: {**r, "size_bytes": r.get("size_bytes") or real})
        except Exception:  # noqa: BLE001 - only a hint for next time
            pass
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


def _drop_stray_parts() -> int:
    """Remove ``.part`` files no download on this host is writing (left by a crash or a
    redeploy in the middle of one). Returns how many were removed."""
    removed = 0
    try:
        names = os.listdir(settings.video_folder)
    except OSError:
        return 0
    for name in names:
        if name.startswith("vid_") and name.endswith(".part"):
            vid = os.path.splitext(os.path.splitext(name)[0])[0]
            if vid not in _inflight:
                try:
                    os.remove(os.path.join(settings.video_folder, name))
                    removed += 1
                except OSError:
                    pass
    return removed


def _free_bytes() -> Optional[int]:
    try:
        os.makedirs(settings.video_folder, exist_ok=True)
        return shutil.disk_usage(settings.video_folder).free
    except OSError:
        return None


async def make_room(store: Any, need: int = 0, keep: set[str] = frozenset()) -> int:
    """Make room for a download of ``need`` bytes before it starts: remove the
    video files used longest ago until the volume has ``need`` plus
    VIDEO_CACHE_MIN_FREE_GB free, not counting what downloads in progress still
    have to write, and the files stay under VIDEO_CACHE_MAX_GB
    (if set). Only files that can be fetched again are removed, never one being
    indexed or in ``keep``. Raises DiskFull when the download still cannot fit.
    Returns how many files were removed."""
    floor = float(settings.video_cache_min_free_gb or 0) * 1e9
    cap = float(settings.video_cache_max_gb or 0) * 1e9
    await asyncio.to_thread(_drop_stray_parts)
    free = await asyncio.to_thread(_free_bytes)
    if free is not None:
        free -= _still_to_write()          # room already promised to downloads in progress
    files = await asyncio.to_thread(_cached)
    total, removed = sum(f[1] for f in files), 0

    def short() -> bool:
        return ((free is not None and free < need + floor)
                or (cap > 0 and total + need > cap))

    for _, size, vid, path in sorted(files):
        if not short():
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
        if free is not None:
            free += size
        removed += 1
    if removed:
        log.info("video cache: removed %d file(s) to make room for %.2f GB", removed, need / 1e9)
    if need and free is not None and free < need:
        raise DiskFull(f"not enough disk for a {need / 1e9:.2f} GB video: {free / 1e9:.2f} GB free on the "
                       f"volume of {settings.video_folder} after removing every video that can be fetched "
                       f"again. Make the volume bigger, or remove videos with no other copy.")
    return removed


def _hub_repo(uri: str) -> Optional[str]:
    """``org/name`` of a ``hf://datasets/org/name/...`` source, else None."""
    if not uri.startswith("hf://datasets/"):
        return None
    parts = uri[len("hf://datasets/"):].split("/")
    return "/".join(parts[:2]).split("@")[0] if len(parts) >= 2 else None


def drop_hub_cache(uri: str) -> int:
    """Remove a Hub dataset's files from the Hub download cache once an import is
    done with them. Whole videos were already moved into VIDEO_FOLDER; what is left
    is metadata and packed files (LeRobot v3) that episodes were cut from, which
    can be downloaded again. Returns the bytes freed."""
    repo = _hub_repo(uri)
    if not repo:
        return 0
    try:
        from huggingface_hub import scan_cache_dir
        info = scan_cache_dir()
        hashes = [r.commit_hash for c in info.repos if c.repo_type == "dataset" and c.repo_id == repo
                  for r in c.revisions]
        if not hashes:
            return 0
        strategy = info.delete_revisions(*hashes)
        strategy.execute()
        log.info("Hub cache: removed %s (%.2f GB)", repo, strategy.expected_freed_size / 1e9)
        return int(strategy.expected_freed_size)
    except Exception:  # noqa: BLE001 - a cache we cannot clear is not an import failure
        log.exception("could not clear the Hub cache of %s", repo)
        return 0


async def trim_cache(store: Any, keep: set[str] = frozenset()) -> int:
    """Bring the cache back under its limits without a download in view."""
    return await make_room(store, 0, keep)
