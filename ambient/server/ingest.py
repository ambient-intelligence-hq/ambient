"""Background video-description ingestion.

On upload the file lands in the `files` table with `description_status="pending"`
and its `video_id` is pushed onto a Redis stream. A per-worker consumer
(`IngestWorker`, started in the app lifespan) boots an *ephemeral* E2B media
sandbox, runs `get_video_description` against it (the sandbox pulls the video
from S3/R2 itself), and persists the text back onto the file row. This is the
notebook flow in `notebooks/test_tools.ipynb`, made durable and automatic.

Durability:
  * The stream + consumer group gives at-least-once delivery; a worker that dies
    mid-job leaves the message in the PEL, reclaimed by `XAUTOCLAIM`.
  * Normal failures self-re-enqueue with an attempt cap (`ingest_max_attempts`),
    so the PEL only ever handles crash-before-ack.
  * A leader-locked sweeper re-enqueues rows stuck in pending/processing past
    `ingest_stale_seconds` — covering the dual-write gap (row written but the
    XADD never landed) and orphaned `processing` rows.

`ensure_description()` is the read side used at session-readiness: it returns the
persisted description, waiting for an in-flight job, and computing live as a
fallback. It does not require the stream — a direct video id with no row just
computes live.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone

import redis.asyncio as aioredis
from redis.backoff import ExponentialBackoff
from redis.retry import Retry
from redis.exceptions import (
    ConnectionError as RedisConnectionError,
    ResponseError,
    TimeoutError as RedisTimeoutError,
)

from ambient.config import settings
from ambient.config import self_video_analysis_enabled
from ambient.server.store import Store

log = logging.getLogger(__name__)

_SWEEPER_LOCK = "ingest:sweeper:lock"


class SourcePreparationError(RuntimeError):
    """Raised when a file's remote source cannot be materialized."""


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _is_stale(updated_at: str | None, max_age_seconds: int) -> bool:
    """True if `updated_at` (ISO-8601 'Z') is older than max_age_seconds."""
    if not updated_at:
        return True
    try:
        ts = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    return datetime.now(timezone.utc) - ts > timedelta(seconds=max_age_seconds)


async def _generate_description(video_id: str, box: object | None) -> str:
    """Run get_video_description with `box` as the active media sandbox.

    Mirrors `ToolDispatcher.call_tool`: the box is published on the
    `current_media_box` ContextVar, then the (async) tool is driven to
    completion in a worker thread so its blocking sandbox/LLM work never stalls
    the event loop. `box=None` selects the inprocess (local ffmpeg) backend.
    """
    from ambient.tools.video_description import get_video_description
    from ambient.tools.video_backend import current_media_box

    token = current_media_box.set(box)
    try:
        log.info(f"Generating description for {video_id}")
        result = await asyncio.to_thread(
            lambda: asyncio.run(get_video_description(video_id))
        )
        log.info(f"Description generated for {video_id}")
    finally:
        current_media_box.reset(token)
    description = result[0] if isinstance(result, tuple) else result
    if not description:
        raise RuntimeError(f"empty description produced for {video_id!r}")
    return description


def _set_ready(description: str):
    def mut(rec: dict) -> dict:
        rec["description"] = description
        rec["description_status"] = "ready"
        rec["description_error"] = None
        return rec

    return mut


def _mark_source_ready(data: dict):
    """Mutator flipping the youtube source to ready after its S3 upload lands."""
    def mut(rec: dict) -> dict:
        rec["source_status"] = "ready"
        rec["source_error"] = None
        rec["source_updated_at"] = _now_iso()
        rec["r2_key"] = data.get("r2_key") or rec.get("r2_key")
        rec["size_bytes"] = data.get("size_bytes") or rec.get("size_bytes")
        rec["mime_type"] = "video/mp4"
        if data.get("s3_uri"):
            rec["s3_uri"] = data["s3_uri"]
        return rec

    return mut


def _set_tiles_status(status: str, error: str | None = None):
    """Mutator recording tile-precompute status (observability only).

    The S3 manifest is the source of truth for fetch_clip's fast path; this just
    surfaces ready/failed on the file row.
    """
    def mut(rec: dict) -> dict:
        rec["tiles_status"] = status
        rec["tiles_error"] = error
        return rec

    return mut


async def ensure_description(
    store: Store,
    video_id: str,
    *,
    box: object | None = None,
    wait_timeout: float | None = None,
    poll: float | None = None,
) -> str:
    """Resolve the description for `video_id`, waiting for the background job.

    Read side for session-readiness. Returns the persisted text if ready; if a
    job is in flight (pending/processing) waits up to `wait_timeout`; otherwise
    (timeout, failed, or no row) computes live using `box` and writes through.
    """
    wait_timeout = (
        settings.ingest_wait_timeout_seconds if wait_timeout is None else wait_timeout
    )
    poll = settings.ingest_wait_poll_seconds if poll is None else poll

    while True:
        rec = await store.get_file(video_id)
        if rec is None:
            break  # no row (direct video id) -> compute live
        status = rec.get("description_status")
        if status == "ready" and rec.get("description"):
            return rec["description"]
        if status in (None, "failed"):
            break  # nothing in flight -> compute live
        if status == "processing" and _is_stale(rec.get("updated_at"), settings.ingest_stale_seconds):
            break  # stale processing row -> compute live
        await asyncio.sleep(poll)

    description = await _generate_description(video_id, box)
    try:
        await store.update_file(video_id, _set_ready(description))
    except KeyError:
        pass  # direct video id with no row to write through
    return description


class IngestWorker:
    """Per-worker Redis-stream consumer + sweeper for video-description jobs."""

    def __init__(self, store: Store, redis_url: str | None = None, index=None) -> None:
        self.store = store
        # The video index (ambient.index SegmentIndex); None disables index jobs.
        self.index = index
        self._index_sem = asyncio.Semaphore(max(1, settings.index_concurrency))
        self.redis_url = redis_url or settings.redis_url
        self.stream = settings.ingest_stream
        self.group = settings.ingest_group
        self.max_attempts = settings.ingest_max_attempts
        self._later: set[asyncio.Task] = set()          # index jobs waiting to fetch their video again
        self.stale_seconds = settings.ingest_stale_seconds
        self.consumer = settings.worker_id or uuid.uuid4().hex[:12]
        self.redis: aioredis.Redis | None = None
        self._sem = asyncio.Semaphore(settings.ingest_concurrency)
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task] = []

    # --- lifecycle --------------------------------------------------------

    async def start(self) -> None:
        # socket_timeout must exceed the XREADGROUP BLOCK window: the asyncio
        # client (unlike sync redis-py) does not auto-extend the read timeout for
        # blocking commands, so a shorter socket_timeout would trip and raise
        # before Redis returns. health_check_interval keeps idle connections
        # (managed/TLS Redis) alive between reads.
        self.redis = aioredis.from_url(
            self.redis_url,
            decode_responses=True,
            socket_timeout=settings.ingest_block_ms / 1000 + 5,
            # TLS handshake to a managed Redis (Upstash) can be slow, and with
            # multiple workers connecting at once a single slow connect used to
            # kill startup. Give the connect room and retry a few times.
            socket_connect_timeout=10,
            retry=Retry(ExponentialBackoff(cap=3, base=0.5), retries=5),
            retry_on_error=[RedisConnectionError, RedisTimeoutError],
            socket_keepalive=True,
            health_check_interval=30,
        )
        try:
            await self.redis.xgroup_create(self.stream, self.group, id="$", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise
        self._tasks = [
            asyncio.create_task(self._consume_loop(), name="ingest-consume"),
            asyncio.create_task(self._sweep_loop(), name="ingest-sweep"),
        ]
        log.info("ingest worker %s started (group=%s)", self.consumer, self.group)

    async def stop(self) -> None:
        self._stop.set()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self.redis is not None:
            await self.redis.aclose()
            self.redis = None

    # --- enqueue ----------------------------------------------------------

    async def enqueue(self, video_id: str, job: str = "describe") -> None:
        """Push a video id onto the ingest stream (the row is the source of truth).

        `job` is "describe" (source prep + description + tiles) or "index" (the
        video index pipeline: segment, caption, transcribe, embed)."""
        await self.redis.xadd(self.stream, {"video_id": video_id, "job": job})

    # --- consumer ---------------------------------------------------------

    async def _consume_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self._reclaim_stale()
                resp = await self.redis.xreadgroup(
                    self.group,
                    self.consumer,
                    {self.stream: ">"},
                    count=settings.ingest_concurrency,
                    block=settings.ingest_block_ms,
                )
                if not resp:
                    continue
                for _stream, entries in resp:
                    for msg_id, fields in entries:
                        await self._sem.acquire()
                        log.info(f"Dispatching message {msg_id} for video {fields.get('video_id')}")
                        asyncio.create_task(self._dispatch(msg_id, fields))
            except asyncio.CancelledError:
                raise
            except (RedisConnectionError, RedisTimeoutError) as exc:
                # Transient: a blocking-read window elapsed or a connection blip.
                # The next iteration reconnects; don't spam tracebacks.
                log.debug("ingest consume transient: %s", exc)
                await asyncio.sleep(0.5)
            except Exception:  # noqa: BLE001 - keep the loop alive
                log.exception("ingest consume loop error")
                await asyncio.sleep(1)

    async def _reclaim_stale(self) -> None:
        """Reclaim PEL entries from dead workers (crash-before-ack)."""
        try:
            _next, claimed, _deleted = await self.redis.xautoclaim(
                self.stream,
                self.group,
                self.consumer,
                min_idle_time=self.stale_seconds * 1000,
                start_id="0-0",
                count=settings.ingest_concurrency,
            )
        except ResponseError:
            return
        for msg_id, fields in claimed:
            await self._sem.acquire()
            asyncio.create_task(self._dispatch(msg_id, fields))

    async def _dispatch(self, msg_id: str, fields: dict) -> None:
        video_id = (fields or {}).get("video_id")
        job = (fields or {}).get("job") or "describe"
        try:
            if video_id and job == "index":
                await self._run_index(video_id)
            elif video_id and job == "summaries":
                await self._run_summaries(video_id)
            elif video_id:
                await self._run_job(video_id)
        except Exception:  # noqa: BLE001 - failure already recorded on the row
            log.exception("ingest job failed for %s", video_id)
        finally:
            # Ack the delivery either way: retries are driven by row state +
            # re-enqueue, so the PEL only holds crash-before-ack.
            try:
                await self.redis.xack(self.stream, self.group, msg_id)
            except Exception:  # noqa: BLE001
                log.exception("xack failed for %s", msg_id)
            self._sem.release()

    async def _run_job(self, video_id: str) -> None:
        if not await self._claim(video_id):
            return  # ready, actively processing elsewhere, or over attempts
        # The whole ingest pipeline runs in an ephemeral e2b box, EXCEPT when the
        # backend is the host range proxy ("inprocess"): then there is no e2b, so
        # we prepare the source and describe it on the host (yt-dlp/ffmpeg + local
        # ffmpeg) and read/write settings.video_folder directly.
        use_host = settings.sandbox_backend != "e2b"
        box = None
        try:
            if not use_host:
                from ambient.sandboxes.e2b.media_sandbox import E2BMediaSandbox

                box = E2BMediaSandbox()
                await asyncio.to_thread(box.create, template=settings.e2b_template)
            rec = await self.store.get_file(video_id)
            is_youtube = bool(
                rec
                and rec.get("source_type") == "youtube"
                and rec.get("source_status") != "ready"
            )

            # For a youtube source: (a) probe metadata so the session can seed
            # title/duration within seconds, then (b) download+remux locally. The
            # slow S3 upload is deferred into the concurrent stage below so it no
            # longer gates description readiness.
            if is_youtube:
                source_url = (rec or {}).get("source_url")
                if not source_url:
                    raise SourcePreparationError("YouTube source row is missing source_url")
                if use_host:
                    # Downloads to settings.video_folder and marks source ready.
                    await self._prepare_youtube_host(video_id, source_url)
                else:
                    await self._probe_youtube_metadata(video_id, source_url, box)
                    await self._download_youtube_source(video_id, source_url, box)

            # Concurrent stage — all read the LOCAL source already in the box.
            # Each task flips its own row status the moment IT finishes (not after
            # the whole gather), so the fast upload (~seconds) unblocks sessions
            # immediately instead of waiting on the slow tiling transcode.
            #   description : dominated by LLM wait; gates the job on failure
            #   upload      : push source to S3 (youtube only; sessions need it);
            #                 failure => SourcePreparationError (re-enqueue)
            #   tiling      : CPU-bound whole-video transcode; best-effort
            async def _desc_job() -> None:
                description = await _generate_description(video_id, box)
                await self.store.update_file(video_id, _set_ready(description))
                log.info("description ready for %s", video_id)

            async def _upload_job() -> None:
                try:
                    up = await asyncio.to_thread(
                        box.run, ["upload-source", "--video-id", video_id]
                    )
                except Exception as exc:  # noqa: BLE001
                    raise SourcePreparationError(str(exc)) from exc
                await self.store.update_file(video_id, _mark_source_ready(up))
                log.info("source ready for %s", video_id)

            async def _tiling_job() -> None:
                try:
                    tiling_res = await asyncio.to_thread(
                        box.run,
                        ["transcode-tiles", "--video-id", video_id, "--upload-s3",
                         "--workers", str(settings.tile_workers)],
                    )
                except Exception as exc:  # noqa: BLE001 - best-effort, never fatal
                    log.warning("tiling failed for %s; fetch_clip will fall back: %s", video_id, exc)
                    await self.store.update_file(video_id, _set_tiles_status("failed", str(exc)))
                    return
                n_tiles = len((tiling_res or {}).get("tiles", []))
                await self.store.update_file(video_id, _set_tiles_status("ready"))
                log.info("tiles ready for %s (%d tiles)", video_id, n_tiles)

            tasks = []
            if not self_video_analysis_enabled(settings.agent_model):
                tasks.append(asyncio.create_task(_desc_job()))

            # The host path already has the source ready in video_folder (no S3
            # push) and lets fetch_clip transcode on demand (no pre-tiling).
            if is_youtube and not use_host:
                tasks.append(asyncio.create_task(_upload_job()))
            if settings.tiling_enabled and not use_host:
                tasks.append(asyncio.create_task(_tiling_job()))
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # Surface the first real failure (description or upload) for retry;
            # _tiling_job swallows its own errors and never appears here.
            for r in results:
                if isinstance(r, Exception):
                    raise r

            # A youtube import's index job waits for its source; queue it now.
            if is_youtube and self.index is not None:
                cur = await self.store.get_file(video_id)
                if cur and cur.get("index_status") == "pending":
                    await self.enqueue(video_id, job="index")
        except Exception as exc:  # noqa: BLE001
            await self._mark_failure(video_id, exc)
            raise
        finally:
            if box is not None:
                try:
                    await asyncio.to_thread(box.kill)
                except Exception:  # noqa: BLE001
                    log.warning("failed to kill ingest sandbox for %s", video_id)

    async def _probe_youtube_metadata(
        self, video_id: str, source_url: str, box: object
    ) -> None:
        """Fetch title/duration/dimensions (no download) and persist them early.

        This is what the session's metadata-only seed reads while the full
        download proceeds. Keeps source_status='processing'."""
        def mark_processing(row: dict) -> dict:
            if row.get("source_status") != "ready":
                row["source_status"] = "processing"
                row["source_error"] = None
                row["source_updated_at"] = _now_iso()
            return row

        await self.store.update_file(video_id, mark_processing)
        try:
            data = await asyncio.to_thread(
                box.run, ["probe-youtube", "--video-id", video_id, "--url", source_url]
            )
        except Exception as exc:  # noqa: BLE001
            raise SourcePreparationError(str(exc)) from exc

        def set_meta(row: dict) -> dict:
            yt = dict(row.get("youtube") or {})
            yt["webpage_url"] = data.get("webpage_url") or yt.get("webpage_url")
            yt["title"] = data.get("title") or yt.get("title")
            yt["extractor"] = data.get("extractor") or yt.get("extractor")
            if data.get("duration") is not None:
                yt["duration"] = data.get("duration")
            yt["width"] = data.get("width") or yt.get("width")
            yt["height"] = data.get("height") or yt.get("height")
            row["youtube"] = yt
            return row

        await self.store.update_file(video_id, set_meta)
        log.info("metadata ready for %s (title=%r)", video_id, data.get("title"))

    async def _download_youtube_source(
        self, video_id: str, source_url: str, box: object
    ) -> None:
        """Download + remux the source into the box's local cache (no S3 upload).

        Leaves source_status='processing'; the concurrent `upload-source` step
        flips it to 'ready' once the MP4 is on S3."""
        try:
            data = await asyncio.to_thread(
                box.run, ["prepare-youtube", "--video-id", video_id, "--url", source_url]
            )
        except Exception as exc:  # noqa: BLE001
            raise SourcePreparationError(str(exc)) from exc

        def set_downloaded(row: dict) -> dict:
            row["mime_type"] = "video/mp4"
            row["filename"] = row.get("filename") or f"{video_id}.mp4"
            if data.get("source_file_path"):
                row["sandbox_source_path"] = data["source_file_path"]
            if data.get("size_bytes"):
                row["size_bytes"] = data.get("size_bytes")
            info = data.get("download_info") or {}
            yt = dict(row.get("youtube") or {})
            yt.setdefault("format_id", info.get("format_id"))
            if yt.get("duration") is None and data.get("duration") is not None:
                yt["duration"] = data.get("duration")
            if not yt.get("width") and data.get("width"):
                yt["width"] = data.get("width")
            if not yt.get("height") and data.get("height"):
                yt["height"] = data.get("height")
            row["youtube"] = yt
            return row

        await self.store.update_file(video_id, set_downloaded)
        log.info("source downloaded (local) for %s", video_id)

    async def _prepare_youtube_host(self, video_id: str, source_url: str) -> None:
        """Host equivalent of probe + download (no e2b, no S3): materialize the
        source MP4 in ``settings.video_folder`` and flip the row to ready so the
        inprocess tools and the /content endpoint serve it locally."""
        from ambient.server.youtube_host import download_youtube, probe_youtube

        def mark_processing(row: dict) -> dict:
            if row.get("source_status") != "ready":
                row["source_status"] = "processing"
                row["source_error"] = None
                row["source_updated_at"] = _now_iso()
            return row

        await self.store.update_file(video_id, mark_processing)

        try:
            info = await asyncio.to_thread(probe_youtube, source_url)
        except Exception as exc:  # noqa: BLE001
            raise SourcePreparationError(str(exc)) from exc

        def set_meta(row: dict) -> dict:
            yt = dict(row.get("youtube") or {})
            yt["webpage_url"] = info.get("webpage_url") or yt.get("webpage_url")
            yt["title"] = info.get("title") or yt.get("title")
            yt["extractor"] = info.get("extractor") or yt.get("extractor")
            if info.get("duration") is not None:
                yt["duration"] = info.get("duration")
            yt["width"] = info.get("width") or yt.get("width")
            yt["height"] = info.get("height") or yt.get("height")
            row["youtube"] = yt
            return row

        await self.store.update_file(video_id, set_meta)
        log.info("metadata ready (host) for %s (title=%r)", video_id, info.get("title"))

        try:
            from ambient.server import sources
            await sources.make_room(self.store, sources.UNKNOWN_SIZE, keep={video_id})
            local_path, _ = await asyncio.to_thread(
                download_youtube, video_id, source_url
            )
        except Exception as exc:  # noqa: BLE001
            raise SourcePreparationError(str(exc)) from exc

        size = os.path.getsize(local_path)

        # When S3/R2 is configured, also upload the source so remote consumers can
        # reach it — notably a vision provider fetching the whole-video `video_url`
        # for self-analysis, which can't read a host-local file. The host path is
        # otherwise local-only; without this the presigned URL 404s. Best-effort:
        # a failed upload still leaves the local file usable (source_video_url then
        # verifies existence and falls back to inline frames).
        r2_key: str | None = None
        s3_uri: str | None = None
        if settings.s3_bucket:
            from ambient.utils.s3 import get_s3_client

            candidate_key = f"{settings.s3_video_base_key}/{video_id}.mp4"
            try:
                s3_uri = await asyncio.to_thread(
                    get_s3_client().upload_file, local_path, candidate_key
                )
                r2_key = candidate_key
                log.info("uploaded host youtube source for %s -> %s", video_id, s3_uri)
            except Exception as exc:  # noqa: BLE001 - local file still works; A path falls back
                log.warning("host youtube R2 upload failed for %s: %s", video_id, exc)

        def set_ready(row: dict) -> dict:
            row["source_status"] = "ready"
            row["source_error"] = None
            row["source_updated_at"] = _now_iso()
            row["local_path"] = local_path
            row["size_bytes"] = size
            row["mime_type"] = "video/mp4"
            row["filename"] = row.get("filename") or f"{video_id}.mp4"
            if r2_key:
                row["r2_key"] = r2_key
            if s3_uri:
                row["s3_uri"] = s3_uri
            return row

        await self.store.update_file(video_id, set_ready)
        log.info("source ready (host local) for %s -> %s", video_id, local_path)

    async def _run_summaries(self, video_id: str) -> None:
        if self.index is None:
            return
        from ambient.server.indexing import run_summaries_job
        async with self._index_sem:
            await run_summaries_job(self.store, self.index, video_id)

    async def _run_index(self, video_id: str) -> None:
        if self.index is None:
            log.warning("index job for %s skipped: the index is disabled", video_id)
            return
        from ambient.server.indexing import run_index_job
        async with self._index_sem:
            outcome = await run_index_job(self.store, self.index, video_id,
                                          max_attempts=self.max_attempts,
                                          stale_seconds=self.stale_seconds, is_stale=_is_stale)
        if outcome == "retry":
            await self.enqueue(video_id, job="index")
        elif outcome == "later":
            from ambient.server.indexing import fetch_wait_seconds
            rec = await self.store.get_file(video_id) or {}
            delay = fetch_wait_seconds(int(rec.get("index_fetch_waits") or 1))
            task = asyncio.create_task(self._enqueue_after(video_id, delay), name=f"index-later-{video_id}")
            self._later.add(task)
            task.add_done_callback(self._later.discard)
        elif outcome is None:
            # Indexed (or not ours to run): the collection's files are now behind.
            from ambient.server import tables
            rec = await self.store.get_file(video_id) or {}
            if rec.get("index_status") == "ready":
                await tables.mark_changed(self, rec.get("collection_id"))

    async def _enqueue_after(self, video_id: str, delay: float) -> None:
        # Lost if the process stops first; the sweeper then re-enqueues the pending row.
        await asyncio.sleep(delay)
        await self.enqueue(video_id, job="index")

    async def _claim(self, video_id: str) -> bool:
        """Atomically take a claimable row to `processing`. True if we own it."""
        claimed = {"ok": False}

        def mut(rec: dict) -> dict:
            status = rec.get("description_status")
            attempts = rec.get("description_attempts", 0)
            if status == "ready":
                return rec
            if attempts >= self.max_attempts:
                rec["description_status"] = "failed"
                return rec
            # A fresh pending row, or a stale 'processing' from a dead worker.
            if status == "processing" and not _is_stale(
                rec.get("updated_at"), self.stale_seconds
            ):
                return rec  # someone is actively working it
            rec["description_status"] = "processing"
            claimed["ok"] = True
            return rec

        try:
            log.info(f"Updating file {video_id} with status")
            await self.store.update_file(video_id, mut)
        except KeyError:
            log.error(f"KeyError updating file {video_id} with status")
            return False  # file deleted before we got to it
        return claimed["ok"]

    async def _mark_failure(self, video_id: str, exc: Exception) -> None:
        if isinstance(exc, SourcePreparationError):
            await self._mark_source_failure(video_id, exc)
            return

        def mut(rec: dict) -> dict:
            attempts = rec.get("description_attempts", 0) + 1
            rec["description_attempts"] = attempts
            rec["description_error"] = str(exc)
            rec["description_status"] = (
                "pending" if attempts < self.max_attempts else "failed"
            )
            return rec

        try:
            rec = await self.store.update_file(video_id, mut)
            log.error(f"Marking failure for {video_id} with status {rec.get('description_status')}")
        except KeyError:
            return
        if rec.get("description_status") == "pending":
            await self.enqueue(video_id)  # immediate retry

    async def _mark_source_failure(
        self, video_id: str, exc: SourcePreparationError
    ) -> None:
        def mut(rec: dict) -> dict:
            attempts = rec.get("source_attempts", 0) + 1
            terminal = attempts >= self.max_attempts
            rec["source_attempts"] = attempts
            rec["source_error"] = str(exc)
            rec["source_status"] = "failed" if terminal else "pending"
            rec["source_updated_at"] = _now_iso()
            rec["description_attempts"] = max(
                rec.get("description_attempts", 0), attempts
            )
            rec["description_error"] = str(exc)
            rec["description_status"] = "failed" if terminal else "pending"
            return rec

        try:
            rec = await self.store.update_file(video_id, mut)
            log.error(
                "Marking source failure for %s with status %s",
                video_id,
                rec.get("source_status"),
            )
        except KeyError:
            return
        if rec.get("description_status") == "pending":
            await self.enqueue(video_id)

    # --- sweeper ----------------------------------------------------------

    async def _sweep_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=settings.ingest_sweep_seconds
                )
                return  # stop signalled
            except asyncio.TimeoutError:
                pass
            try:
                await self._sweep_once()
            except Exception:  # noqa: BLE001
                log.exception("ingest sweep error")

    async def _sweep_once(self) -> None:
        # One worker sweeps per interval (best-effort leader lock).
        got = await self.redis.set(
            _SWEEPER_LOCK,
            self.consumer,
            nx=True,
            px=int(settings.ingest_sweep_seconds * 1000 * 0.9),
        )
        if not got:
            return
        cutoff = (
            (datetime.now(timezone.utc) - timedelta(seconds=self.stale_seconds))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        stale = await self.store.list_stale_ingest_files(cutoff)
        for rec in stale:
            vid = rec.get("video_id") or rec.get("id")
            if vid and rec.get("description_attempts", 0) < self.max_attempts:
                log.info("sweeper re-enqueueing stuck video %s", vid)
                await self.enqueue(vid)
        if self.index is None:
            return
        # Index jobs can be lost the same way (row written, queue write missed).
        for rec in await self.store.list_stale_ingest_files(cutoff, key="index_status"):
            vid = rec.get("video_id") or rec.get("id")
            if vid and rec.get("index_attempts", 0) < self.max_attempts:
                log.info("sweeper re-enqueueing stuck index job %s", vid)
                await self.enqueue(vid, job="index")
        # Collections whose data changed and has been quiet since get their files written again.
        from ambient.server import tables
        try:
            for cid in await tables.rebuild_due(self.index, self.store, self):
                log.info("sweeper rebuilt the tables of %s", cid)
        except Exception:  # noqa: BLE001 - the sweep goes on next time
            log.exception("tables: the rebuild sweep failed")
