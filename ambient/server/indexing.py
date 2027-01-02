"""Server glue for ``ambient.index``: the file-status sink over ``Store``, the
per-video index job run by ``IngestWorker``, bulk imports and cost estimates."""
from __future__ import annotations

import asyncio
import logging
import os
import statistics
import time
from collections import Counter
from typing import Any, Optional

from ambient.config import settings
from ambient.index import media
from ambient.index import mapping as mapping_mod
from ambient.index.connectors import (MappedConnector, build_connector, mappable, materialize,
                                      source_listing, video_id_for)
from ambient.index.pipeline import IndexPipeline
from ambient.index.registry import collection_index, resolve_collection, resolve_index_config
from ambient.index.store.base import clean_annotations, new_id, now
from ambient.index.types import IndexConfig, error_text
from ambient.server import tables
from ambient.server.store import Store
from ambient.server import thumbnails
from ambient.server import sources
from ambient.server.video_store import upload_source

log = logging.getLogger(__name__)


class StoreFileSink:
    def __init__(self, store: Store) -> None:
        self.store = store

    async def get(self, video_id: str) -> Optional[dict]:
        return await self.store.get_file(video_id)

    async def update(self, video_id: str, fields: dict[str, Any]) -> None:
        def mut(rec: dict) -> dict:
            out = {**rec, **fields}
            # The roll-up summary fills the description only when none exists yet,
            # so sessions already relying on a generated description keep it.
            if "description" in fields and rec.get("description_status") == "ready" and rec.get("description"):
                out["description"] = rec["description"]
                out["description_status"] = "ready"
            return out
        await self.store.update_file(video_id, mut)


async def _keep_alive(store: Store, video_id: str, every: float) -> None:
    """While an index job runs, touch its row every ``every`` seconds: the sweeper and a
    second delivery take a 'processing' row untouched for ``stale_seconds`` to be a dead
    worker's, and would index the video again alongside the live job."""
    while True:
        await asyncio.sleep(every)
        try:
            await store.update_file(video_id, lambda r: r)     # update_file stamps updated_at
        except KeyError:
            return                                              # the file was deleted
        except Exception as exc:  # noqa: BLE001 - try again at the next beat
            log.warning("could not mark index job %s alive: %s", video_id, exc)


# How many times an index job waits for its video to be fetched (no room on the disk
# yet, a stalled download) before it fails. Waits do not use up attempts.
FETCH_WAITS = 8


def fetch_wait_seconds(waits: int) -> float:
    """How long to wait before fetching again, after ``waits`` tries: 30 s, doubling,
    at most 4 minutes (under the sweeper's stale time, which re-enqueues a wait lost
    to a restart)."""
    return float(min(240, 30 * 2 ** max(0, waits - 1)))


async def run_index_job(store: Store, index, video_id: str, *, max_attempts: int, stale_seconds: int,
                        is_stale) -> Optional[str]:
    """Claim and index one video. Returns "retry" when it should be re-enqueued now,
    and "later" when its video could not be fetched yet and it should be re-enqueued
    after ``fetch_wait_seconds``."""
    claimed = {"ok": False}

    def claim(rec: dict) -> dict:
        status = rec.get("index_status")
        attempts = int(rec.get("index_attempts") or 0)
        if status in ("ready", "skipped"):
            return rec
        if attempts >= max_attempts:
            rec["index_status"] = "failed"
            return rec
        if status == "processing" and not is_stale(rec.get("updated_at"), stale_seconds):
            return rec
        rec["index_status"] = "processing"
        rec["index_attempts"] = attempts + 1
        claimed["ok"] = True
        return rec

    try:
        rec = await store.update_file(video_id, claim)
    except KeyError:
        return None
    if not claimed["ok"]:
        return None

    collection = await resolve_collection(index, rec.get("collection_id"))
    cfg = IndexConfig.from_dict(rec["index_config"]) if rec.get("index_config_pinned") else \
        resolve_index_config(collection, rec.get("index_override"))
    box = None
    beat = asyncio.create_task(_keep_alive(store, video_id, max(1.0, min(60.0, stale_seconds / 5))),
                               name=f"index-alive-{video_id}")
    try:
        # On another replica, or after a redeploy, the file may not be here: fetch
        # it from where the record says it is (or fail saying it is gone).
        path = await sources.ensure_local(store, video_id)
        if (path and settings.import_store_sources and rec.get("import_id") and not rec.get("r2_key")
                and rec.get("source_type") in sources._REFETCHABLE):
            # An import that left the video at its source (fetched just now): keep the
            # copy in object storage it would have made, so players read it from there.
            key = await asyncio.to_thread(upload_source, path, video_id, rec.get("mime_type") or "video/mp4")
            if key:
                await store.update_file(video_id, lambda r: {**r, "r2_key": key})
        use_host = media.local_source(video_id) is not None or settings.sandbox_backend != "e2b"
        token = None
        if not use_host:
            from ambient.sandboxes.e2b.media_sandbox import E2BMediaSandbox
            from ambient.tools.video_backend import current_media_box
            box = E2BMediaSandbox()
            await asyncio.to_thread(box.create, template=settings.e2b_template)
            token = current_media_box.set(box)
        try:
            pipeline = IndexPipeline(index, StoreFileSink(store))
            await pipeline.run(video_id, cfg, collection_id=(collection or {}).get("id"),
                               meta=rec.get("metadata") or {}, duration_s=rec.get("duration"))
            if settings.index_thumbnails:
                spans = [(s.start, s.end) for s in await index.list_segments(video_id, level=0)]
                await thumbnails.prewarm(video_id, spans, (await store.get_file(video_id) or {}).get("duration"))
        finally:
            if token is not None:
                from ambient.tools.video_backend import current_media_box
                current_media_box.reset(token)
        return None
    except sources.FetchFailed as exc:
        # No room on the disk yet, or a download that stalled: nothing is wrong with the
        # video. Wait and try again without using up an attempt, up to FETCH_WAITS times.
        cur = await store.get_file(video_id) or {}
        waits = int(cur.get("index_fetch_waits") or 0) + 1
        if waits > FETCH_WAITS:
            log.error("index job for %s gave up fetching its video: %s", video_id, exc)
            await store.update_file(video_id, lambda r: {**r, "index_status": "failed",
                                                         "index_error": f"source: {exc}"[:1000]})
            return None
        log.warning("index job for %s will fetch again in %.0f s (%d of %d): %s",
                    video_id, fetch_wait_seconds(waits), waits, FETCH_WAITS, exc)
        await store.update_file(video_id, lambda r: {
            **r, "index_status": "pending", "index_fetch_waits": waits,
            "index_attempts": max(0, int(r.get("index_attempts") or 0) - 1),
            "index_error": f"source: {exc}"[:1000]})
        return "later"
    except Exception as exc:  # noqa: BLE001 - recorded on the row
        log.exception("index job failed for %s", video_id)
        cur = await store.get_file(video_id) or {}
        attempts = int(cur.get("index_attempts") or 0)
        terminal = attempts >= max_attempts
        # Keep the pipeline's stage-prefixed message ("caption: TimeoutError ...") when it set one.
        message = cur.get("index_error") or error_text(exc)
        if isinstance(exc, sources.SourceMissing):
            # Trying again will not bring the file back: say so, once.
            terminal, message = True, f"source: {exc}"
        await store.update_file(video_id, lambda r: {**r, "index_status": "failed" if terminal else "pending",
                                                     "index_error": message[:1000]})
        return None if terminal else "retry"
    finally:
        beat.cancel()
        if box is not None:
            try:
                await asyncio.to_thread(box.kill)
            except Exception:  # noqa: BLE001
                pass


async def run_summaries_job(store: Store, index, video_id: str) -> None:
    """Write an indexed video's summaries again from its stored steps, with the
    collection's current settings (see IndexPipeline.resummarize). A video that is not
    indexed is left alone."""
    rec = await store.get_file(video_id)
    if not rec or rec.get("index_status") != "ready":
        return
    collection = await resolve_collection(index, rec.get("collection_id"))
    cfg = IndexConfig.from_dict(rec["index_config"]) if rec.get("index_config_pinned") else \
        resolve_index_config(collection, rec.get("index_override"))
    try:
        await IndexPipeline(index, StoreFileSink(store)).resummarize(
            video_id, cfg, collection_id=(collection or {}).get("id"), meta=rec.get("metadata") or {},
            duration_s=rec.get("duration"), written_task=rec.get("index_segment_task"))
    except Exception:  # noqa: BLE001 - the old summaries stay; the stage says it failed
        log.exception("summaries job failed for %s", video_id)


# ------------------------------------------------------------------ imports
# A preview that has to list a source stops here and says "at least".
PREVIEW_MAX_VIDEOS = 2000
PREVIEW_SECONDS = 15.0
# A preview that proposes a mapping reads at most this many of a repo's files.
PREVIEW_PROPOSAL_FILES = 20000


def metadata_summary(metas: list[dict], max_values: int = 50) -> dict[str, Any]:
    """Per metadata key: how many items carry it, and its most common values
    with counts (at most ``max_values``). Drives filter facets and import previews."""
    counts: dict[str, Counter] = {}
    for m in metas:
        for k, v in (m or {}).items():
            if k == "path" or isinstance(v, (dict, list)):
                continue
            counts.setdefault(k, Counter())[str(v)] += 1
    return {k: {"count": sum(c.values()), "distinct": len(c),
                "values": [{"value": v, "count": n} for v, n in c.most_common(max_values)]}
            for k, c in sorted(counts.items())}


def estimate(durations: list[Optional[float]], cfg: IndexConfig) -> dict[str, Any]:
    """Rough cost of indexing these videos with ``cfg``. Uses token counts and the
    per-million-token prices in settings; local models cost zero."""
    known = [d for d in durations if d]
    med = statistics.median(known) if known else 120.0
    total_s = sum(d or med for d in durations)
    minutes = total_s / 60.0
    img_tok = settings.estimate_image_tokens
    n_seg = total_s / max(1.0, cfg.segment_seconds if cfg.segmenter == "fixed" else 10.0)
    seg_cost = 0.0
    if cfg.segmenter == "vlm":
        frames = total_s * settings.segmenter_fps
        seg_cost = frames * img_tok * settings.estimate_llm_usd_per_mtok / 1e6
    elif cfg.segmenter == "tempora_glm":
        from ambient.index import task_line
        from ambient.index.segmenters.tempora_sheets import OVERLAP_S, WINDOW_S
        # A video longer than one window is sent as overlapping windows, so the overlap is
        # paid for twice; every vote is one more request per window.
        sent_s = sum(d if d <= WINDOW_S else d * WINDOW_S / (WINDOW_S - OVERLAP_S) for d in (x or med for x in durations))
        seg_cost = sent_s / 3600.0 * settings.estimate_tempora_glm_usd_per_hour * max(1, cfg.segment_votes)
        if task_line.mode_for(cfg.segmenter, cfg.segment_task) == "auto":
            # One small call per video writes the task line when the video has none.
            seg_cost += len(durations) * (task_line.FRAMES * img_tok * settings.estimate_llm_usd_per_mtok
                                          + 60 * settings.estimate_llm_out_usd_per_mtok) / 1e6
    # Segmenters that caption (vlm, tempora_modal) skip the captioner; only the
    # text-only roll-up remains (~1 call per video, counted per segment below).
    captioned = cfg.segmenter in ("vlm", "tempora_modal") or (
        cfg.segmenter == "tempora_glm" and "caption" in cfg.segment_fields)
    cap_frames = 0 if captioned else n_seg * settings.caption_frames_per_segment
    cap_cost = (cap_frames * img_tok + n_seg * 150) * settings.estimate_llm_usd_per_mtok / 1e6
    cap_cost += (0 if captioned else n_seg * 120) * settings.estimate_llm_out_usd_per_mtok / 1e6
    paid_embedder = cfg.embedding_provider not in ("local", "hash")
    emb_frames = n_seg * settings.embedding_max_frames if paid_embedder and cfg.embedding_input != "text" else 0
    emb_cost = emb_frames * img_tok * settings.estimate_embed_image_usd_per_mtok / 1e6
    if paid_embedder:
        emb_cost += n_seg * settings.estimate_text_tokens_per_segment * settings.estimate_embed_text_usd_per_mtok / 1e6
    stt_cost = minutes * settings.estimate_stt_usd_per_min if cfg.transcribe else 0.0
    br = {"segment": round(seg_cost, 3), "caption": round(cap_cost, 3), "transcribe": round(stt_cost, 3),
          "embed": round(emb_cost, 3)}
    return {"duration_s": round(total_s, 1), "cost_usd": round(sum(br.values()), 3), "breakdown": br,
            "assumptions": (f"duration known for {len(known)} of {len(durations)} files; the rest use the "
                            f"median ({med:.0f}s). ~{img_tok} tokens per image; transcription is charged "
                            f"per minute even when a video has no audio."
                            + (" Tempora GPU time on Modal is not included." if cfg.segmenter == "tempora_modal"
                               else "")
                            + (f" Tempora on GLM is counted at ${settings.estimate_tempora_glm_usd_per_hour:.2f} per "
                               f"hour of video" + (f", times {cfg.segment_votes} votes." if cfg.segment_votes > 1 else ".")
                               if cfg.segmenter == "tempora_glm" else ""))}


_IMPORT_LOCK_SECONDS = 120
# How long an import's own Hugging Face token is kept while the import lists and
# downloads its source. It is removed as soon as queueing ends; this is the limit
# if the engine stops before then.
_HF_TOKEN_SECONDS = 24 * 3600


def _fetch_when_indexed(ref) -> bool:
    """Whether an import can leave this video where it is until it is indexed: its
    source can be fetched again, its length is known without the file, and it is a
    whole file (an episode cut from a shared file would leave that file in the Hub
    cache each time it is fetched)."""
    return (getattr(ref, "source_type", None) in sources._REFETCHABLE and bool(ref.duration_s)
            and not getattr(ref, "span", None))


def _examples(refs, n: int = 5) -> list[dict]:
    """The text metadata of the first ``n`` distinct videos (one per episode), for a
    preview to show what a task line can be made of."""
    out, seen = [], set()
    for r in refs:
        meta = r.meta or {}
        key = meta.get("episode_index", r.uri)
        if key in seen:
            continue
        seen.add(key)
        out.append({k: v for k, v in meta.items() if isinstance(v, str) or k == "episode_index"})
        if len(out) >= n:
            break
    return out


class ImportRunner:
    """Runs bulk imports in the API process: list -> materialize -> file row -> enqueue.

    The import record is the durable state. A worker queueing an import holds a
    short Redis lock on it and renews it as it goes; if that worker stops, the
    lock runs out and ``resume_unfinished`` (any worker, every minute) lists the
    source again and carries on. Files this import already queued are counted,
    not queued twice."""

    def __init__(self, store: Store, index, ingest) -> None:
        self.store, self.index, self.ingest = store, index, ingest
        self.tasks: dict[str, asyncio.Task] = {}
        self._worker = new_id("imw")
        self._resumer: Optional[asyncio.Task] = None
        self._tokens: dict[str, str] = {}   # import id -> its Hugging Face token (this worker)

    # ---- who is queueing an import ------------------------------------------
    def _redis(self):
        return getattr(self.ingest, "redis", None)

    async def _hold(self, import_id: str) -> bool:
        """Take or renew this worker's lock on an import. True when held (also
        when Redis is not there to ask: one process, nobody to race)."""
        r = self._redis()
        if r is None:
            return True
        key = f"ambient:import:{import_id}:lock"
        try:
            if await r.set(key, self._worker, nx=True, ex=_IMPORT_LOCK_SECONDS):
                return True
            holder = await r.get(key)
            if isinstance(holder, bytes):
                holder = holder.decode()
            if holder == self._worker:
                await r.expire(key, _IMPORT_LOCK_SECONDS)
                return True
            return False
        except Exception as exc:  # noqa: BLE001 - Redis trouble must not stop an import
            log.warning("import lock unavailable for %s: %s", import_id, exc)
            return True

    async def _let_go(self, import_id: str) -> None:
        r = self._redis()
        if r is None:
            return
        try:
            key = f"ambient:import:{import_id}:lock"
            holder = await r.get(key)
            if (holder.decode() if isinstance(holder, bytes) else holder) == self._worker:
                await r.delete(key)
        except Exception:  # noqa: BLE001
            pass

    # ---- an import's own Hugging Face token ---------------------------------
    # Only for listing and downloading the source: never on the import record,
    # in its errors or in the logs. Kept in Redis (with an expiry) so another
    # worker can carry the import on, and removed when queueing ends.
    def _token_key(self, import_id: str) -> str:
        return f"ambient:import:{import_id}:hf_token"

    async def _keep_token(self, import_id: str, token: str) -> None:
        self._tokens[import_id] = token
        r = self._redis()
        if r is None:
            return
        try:
            await r.set(self._token_key(import_id), token, ex=_HF_TOKEN_SECONDS)
        except Exception as exc:  # noqa: BLE001 - this worker still has it
            log.warning("could not keep the Hugging Face token for import %s: %s", import_id, type(exc).__name__)

    async def _token(self, import_id: str) -> Optional[str]:
        if import_id in self._tokens:
            return self._tokens[import_id]
        r = self._redis()
        if r is None:
            return None
        try:
            got = await r.get(self._token_key(import_id))
        except Exception:  # noqa: BLE001
            return None
        return got.decode() if isinstance(got, bytes) else got

    async def _forget_token(self, import_id: str) -> None:
        self._tokens.pop(import_id, None)
        r = self._redis()
        if r is None:
            return
        try:
            await r.delete(self._token_key(import_id))
        except Exception:  # noqa: BLE001 - it runs out on its own
            pass

    # ---- carrying on after a restart ----------------------------------------
    async def resume_unfinished(self) -> list[str]:
        """Carry on imports whose queueing stopped part-way (their worker went
        away). Returns the ids picked up by this call."""
        picked: list[str] = []
        for rec in await self.index.list_imports(limit=500):
            iid = rec.get("id")
            if rec.get("status") != "running" or rec.get("queueing_done") or not iid:
                continue
            task = self.tasks.get(iid)
            if task is not None and not task.done():
                continue
            if not await self._hold(iid):
                continue          # another worker is on it
            self.tasks[iid] = asyncio.create_task(self._resume(rec), name=f"import-{iid}")
            picked.append(iid)
        return picked

    async def _resume(self, rec: dict) -> None:
        iid = rec["id"]
        try:
            collection = await resolve_collection(self.index, rec.get("collection_id"))
            if collection is None:
                raise LookupError(f"collection {rec.get('collection_id')!r} no longer exists")
            body = {"uri": rec["uri"], "collection_id": rec.get("collection_id"), **(rec.get("options") or {})}
            token = await self._token(iid)
            if token:
                body["hf_token"] = token
            connector, refs, _ = await self._list(body)
            log.info("import %s: carrying on (%d files listed)", iid, len(refs))
            await self._queue_all(iid, connector, refs, collection, body)
        except Exception as exc:  # noqa: BLE001 - recorded on the import
            log.exception("import %s could not be resumed", iid)
            cur = await self.index.get_import(iid) or rec
            errors = list(cur.get("errors") or [])[:19] + [{"uri": rec.get("uri"), "message": error_text(exc)[:300]}]
            await self.index.put_import({**cur, "errors": errors, "queueing_done": True, "updated_at": now()})
            await self._forget_token(iid)
            await self._let_go(iid)

    def start_resumer(self, every: float = 60.0) -> None:
        async def loop() -> None:
            while True:
                try:
                    await self.resume_unfinished()
                except Exception:  # noqa: BLE001
                    log.exception("import resume check failed")
                await asyncio.sleep(every)

        if self._resumer is None:
            self._resumer = asyncio.create_task(loop(), name="import-resumer")

    async def stop(self) -> None:
        """Stop this worker's import tasks. Their imports stay ``running`` and
        are carried on by whichever worker next looks."""
        tasks = [t for t in [self._resumer, *self.tasks.values()] if t is not None and not t.done()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._resumer = None
        for iid in list(self.tasks):
            await self._let_go(iid)

    async def _connector(self, body: dict[str, Any], listing=None):
        """The connector a source is read through: its own, or, for a mapping
        that adds fields or tables, one that gives each video the mapping's
        fields. ``listing`` reuses a listing already read (from a proposal)."""
        uri = body["uri"]
        mapping = body.get("mapping")
        if not mapping or mapping.get("preset") in ("lerobot", "files"):
            return build_connector(uri, hf_token=body.get("hf_token"))
        # The caller confirmed a mapping: videos get its fields.
        if listing is None:
            listing = await asyncio.to_thread(source_listing, uri)
        if listing is None:
            raise ValueError("a mapping needs a folder or a Hub dataset as its source")
        resolved = await asyncio.to_thread(mapping_mod.resolve, mapping, listing)
        connector = MappedConnector(listing, resolved)
        connector.report = resolved.report
        return connector

    async def _list(self, body: dict[str, Any]):
        """List a source: (connector, refs, durations). Durations are probed for
        local files the listing did not time."""
        uri = body["uri"]
        connector = await self._connector(body)
        refs = []
        async for ref in connector.list(uri, glob=body.get("glob"), limit=body.get("limit"),
                                        options=body.get("options")):
            refs.append(ref)
        durations = [r.duration_s for r in refs]
        if any(d is None for d in durations):
            for i, r in enumerate(refs):
                if r.duration_s is None and r.uri.startswith(("file://", "lerobot://")):
                    durations[i] = await asyncio.to_thread(media._ffprobe_duration, r.uri.split("://", 1)[1])
        return connector, refs, durations

    async def preview(self, body: dict[str, Any]) -> dict:
        """What an import would bring in and cost, with no side effects: nothing is
        saved and no collection is needed. ``index`` may hold any collection setting
        (embedding ones included), applied over ``collection_id``'s recipe or the
        default one, so a form can price a recipe before the collection exists."""
        base = None
        if body.get("collection_id"):
            base = await resolve_collection(self.index, body["collection_id"])
            if base is None:
                raise LookupError(f"collection {body.get('collection_id')!r} not found")
        recipe = {**((base or {}).get("index") or {}), **(body.get("index") or {})}
        cfg = IndexConfig.from_dict(collection_index({"index": recipe}))
        if not body.get("uri"):
            if body.get("videos") is not None:
                # Many videos of one known total length (a large source already
                # previewed): priced without a list of every duration.
                videos, total = int(body["videos"]), float(body.get("total_seconds") or 0)
                durations = [total / videos if total > 0 else None] * videos if videos else []
                return {"type": "import_preview", "uri": None, "detected": None,
                        "counts": {"listed": videos, "complete": True}, "estimate": estimate(durations, cfg),
                        "index": cfg.to_dict(), "metadata": {}, "sample": []}
            # Uploads and YouTube links: no source to list, only their durations
            # (null where unknown; the estimate assumes the median, else 120 s).
            durations = [float(d) if isinstance(d, (int, float)) and d > 0 else None
                         for d in body.get("durations") or []]
            return {"type": "import_preview", "uri": None, "detected": None,
                    "counts": {"listed": len(durations), "complete": True}, "estimate": estimate(durations, cfg),
                    "index": cfg.to_dict(), "metadata": {}, "sample": []}
        # The mapping shown is the caller's, or a proposal for them to confirm.
        # Either way the preview is of what that mapping would bring in; an
        # import only applies a mapping that is sent with it.
        given = body.get("mapping")
        shown, source, notes, listing = None, None, [], None
        if given is not None:
            shown, source = mapping_mod.validate(given), "given"
        plain = shown is None or shown["preset"] in ("lerobot", "files")
        connector = build_connector(body["uri"], hf_token=body.get("hf_token"))
        overview = getattr(connector, "overview", None)
        found = (await overview(body["uri"], body.get("options"))
                 if overview and plain and not body.get("glob") else None)
        if found:
            # A dataset that describes itself (LeRobot's meta/info.json): counted
            # from that, not by listing tens of thousands of files. Its own
            # connector reads its episodes, cameras, tasks and splits.
            if shown is None:
                shown, source = mapping_mod.validate({"version": 1, "preset": "lerobot"}), "proposed"
                notes = ["LeRobot dataset: episodes, cameras and tasks are read from its own files."]
            videos = found["videos"] if not body.get("limit") else min(found["videos"], int(body["limit"]))
            durations = [found["seconds_per_video"]] * videos
            return {"type": "import_preview", "uri": body["uri"], "detected": found["detected"],
                    "mapping": shown, "mapping_source": source, "mapping_notes": notes, "mapping_report": None,
                    "mapping_needs_confirmation": False, "splits": found.get("splits") or {},
                    "counts": {"listed": videos, "complete": True}, "estimate": estimate(durations, cfg),
                    "index": cfg.to_dict(), "metadata": found["metadata"], "sample": [],
                    # The first episodes' task and text fields: what a task line can be made of.
                    "examples": found.get("examples") or []}
        if shown is None:
            # Read at most PREVIEW_PROPOSAL_FILES files (or PREVIEW_SECONDS) to
            # propose from: a very large repo is proposed for from its first ones.
            listing = await asyncio.to_thread(source_listing, body["uri"], max_files=PREVIEW_PROPOSAL_FILES,
                                              seconds=PREVIEW_SECONDS)
            if listing is not None:
                proposal = await asyncio.to_thread(mapping_mod.propose, listing)
                notes = proposal.pop("notes", [])
                if not listing.complete:
                    notes.append(f"This dataset has more than {len(listing.files)} files: the mapping was "
                                 f"proposed from the first {len(listing.files)}. The import reads them all.")
                shown, source = mapping_mod.validate(proposal), "proposed"
                plain = shown["preset"] in ("lerobot", "files")
        if not plain:
            connector = await self._connector({**body, "mapping": shown}, listing)
        # List, but stop after PREVIEW_MAX_VIDEOS or PREVIEW_SECONDS: the preview
        # then says "at least", and the import itself counts them all.
        refs = []
        complete = True
        deadline = time.monotonic() + PREVIEW_SECONDS
        cap = min(int(body["limit"]), PREVIEW_MAX_VIDEOS) if body.get("limit") else PREVIEW_MAX_VIDEOS
        async for ref in connector.list(body["uri"], glob=body.get("glob"), limit=cap + 1,
                                        options=body.get("options")):
            if len(refs) >= cap or time.monotonic() > deadline:
                complete = bool(body.get("limit")) and len(refs) >= int(body["limit"])
                break
            refs.append(ref)
        if not plain and listing is not None and not listing.complete:
            complete = False      # mapped over the part of the repo that was read
        durations = [r.duration_s for r in refs]
        for i, r in enumerate(refs):
            if r.duration_s is None and r.uri.startswith(("file://", "lerobot://")) and i < 200:
                durations[i] = await asyncio.to_thread(media._ffprobe_duration, r.uri.split("://", 1)[1])
        extra = {} if shown is None else {
            "mapping": shown, "mapping_source": source, "mapping_notes": notes,
            "mapping_report": getattr(connector, "report", None),
            # A proposal that adds fields or tables is applied only when sent back.
            "mapping_needs_confirmation": source == "proposed" and not plain}
        return {**extra,
                "type": "import_preview", "uri": body["uri"], "detected": getattr(connector, "detected", None),
                # Every split the source has (not only the chosen ones), with its size.
                "splits": getattr(connector, "splits", None) or {},
                "counts": {"listed": len(refs), "complete": complete}, "estimate": estimate(durations, cfg),
                "index": cfg.to_dict(), "metadata": metadata_summary([r.meta for r in refs]),
                "sample": [{"uri": r.uri, "filename": r.filename, "duration_s": d, "metadata": r.meta}
                           for r, d in list(zip(refs, durations))[:5]],
                "examples": _examples(refs)}

    async def start(self, body: dict[str, Any]) -> dict:
        """Start an import. A dry run lists the source and answers with the
        estimate. A real import answers at once: the source is listed in the
        background (minutes for a large plain dataset), and its counts and
        estimate fill in as it goes (``listing`` is true until then)."""
        uri = body["uri"]
        collection = await resolve_collection(self.index, body.get("collection_id"))
        if collection is None:
            raise LookupError(f"collection {body.get('collection_id')!r} not found")
        cfg = resolve_index_config(collection, body.get("index"))
        if body.get("mapping") is not None:
            body = {**body, "mapping": mapping_mod.validate(body["mapping"])}
            if body["mapping"]["preset"] not in ("lerobot", "files") and not mappable(uri):
                raise ValueError("a mapping needs a folder or a Hub dataset as its source")
        rec = {"type": "import", "id": new_id("imp"), "uri": uri, "collection_id": collection["id"],
               "status": "estimated" if body.get("dry_run") else "running",
               "options": {k: body.get(k) for k in ("glob", "limit", "options", "index", "metadata", "mapping")
                           if body.get(k)},
               "counts": {"listed": 0, "skipped_duplicate": 0, "skipped_in_flight": 0, "queued": 0,
                          "failed_to_queue": 0},
               "estimate": estimate([], cfg), "listing": True, "errors": [], "created_at": now(), "updated_at": now()}
        if body.get("dry_run"):
            _, refs, durations = await self._list(body)
            rec.update(listing=False, estimate=estimate(durations, cfg), updated_at=now())
            rec["counts"]["listed"] = len(refs)
            await self.index.put_import(rec)
            return rec
        await self.index.put_import(rec)
        if body.get("hf_token"):
            await self._keep_token(rec["id"], body["hf_token"])
        await self._hold(rec["id"])
        self.tasks[rec["id"]] = asyncio.create_task(
            self._list_and_queue(rec["id"], collection, cfg, body), name=f"import-{rec['id']}")
        return rec

    async def _list_and_queue(self, import_id: str, collection: dict, cfg: IndexConfig, body: dict) -> None:
        try:
            connector, refs, durations = await self._list(body)
        except Exception as exc:  # noqa: BLE001 - recorded on the import
            log.exception("import %s: could not list %s", import_id, body.get("uri"))
            cur = await self.index.get_import(import_id) or {}
            await self.index.put_import({**cur, "listing": False, "queueing_done": True, "updated_at": now(),
                                         "errors": [{"uri": body.get("uri"), "message": error_text(exc)[:300]}]})
            await self._forget_token(import_id)
            await self._let_go(import_id)
            return
        est = estimate(durations, cfg)
        cur = await self.index.get_import(import_id) or {}
        if cur.get("status") == "cancelled":
            await self._forget_token(import_id)
            await self._let_go(import_id)
            return
        counts = {**(cur.get("counts") or {}), "listed": len(refs)}
        cur = {**cur, "counts": counts, "estimate": est, "listing": False, "updated_at": now()}
        max_cost = body.get("max_cost_usd")
        if max_cost is not None and est["cost_usd"] > float(max_cost):
            cur["status"] = "refused"
            cur["errors"] = list(cur.get("errors") or []) + [
                {"uri": body.get("uri"), "message": f"estimate ${est['cost_usd']} exceeds max_cost_usd ${float(max_cost)}"}]
            await self.index.put_import(cur)
            await self._forget_token(import_id)
            await self._let_go(import_id)
            return
        await self.index.put_import(cur)
        await self._queue_all(import_id, connector, refs, collection, body)

    async def _queue_all(self, import_id: str, connector, refs, collection: dict, body: dict) -> None:
        override = body.get("index") or {}
        extra_meta = body.get("metadata") or {}
        # One file can take longer than the lock lasts (a large download or
        # upload), so the lock is also renewed on a timer while this runs.
        keeper = asyncio.create_task(self._keep_lock(import_id), name=f"import-lock-{import_id}")
        try:
            revision = await self._source_revision(import_id, body.get("uri"))
            # An import's own Hugging Face token is forgotten once it is queued, so a
            # video that needs it is downloaded now; the rest wait until they are indexed.
            fetch_later = settings.import_fetch_when_indexed and not await self._token(import_id)
            await self._queue_refs(import_id, connector, refs, collection, override, extra_meta, revision,
                                   fetch_later=fetch_later)
            await self._refresh_tables(collection["id"], body.get("uri"), refs, body.get("mapping"), revision)
        finally:
            keeper.cancel()

    async def _source_revision(self, import_id: str, uri: Optional[str]) -> Optional[str]:
        """The commit of a Hub dataset this import reads, so the collection can say
        which version of the dataset it indexed. None for other sources, or when
        the Hub cannot say (the import goes on)."""
        from ambient.index import in_place
        parsed = in_place.hub_repo(uri)
        if parsed is None:
            return None
        try:
            token = await self._token(import_id)
            return await asyncio.to_thread(in_place.commit_at, parsed[0], revision=parsed[1], token=token)
        except Exception:  # noqa: BLE001
            log.exception("import %s: could not read the commit of %s", import_id, uri)
            return None

    async def _refresh_tables(self, collection_id: str, uri: Optional[str], refs,
                              mapping: Optional[dict] = None, revision: Optional[str] = None) -> None:
        """Rebuild the collection's tables file after an import (never fails it)."""
        try:
            if revision:
                await tables.note_source(self.index, collection_id, uri, revision)
            if uri and mapping and mapping.get("tables"):
                await tables.add_mapping(self.index, collection_id, uri, mapping)
            if uri and any((r.meta or {}).get("episode_index") is not None for r in refs):
                await tables.add_source(self.index, collection_id, uri)
            await tables.rebuild(self.index, self.store, collection_id)
        except Exception:  # noqa: BLE001
            log.exception("could not rebuild tables for collection %s", collection_id)

    async def _keep_lock(self, import_id: str) -> None:
        while True:
            await asyncio.sleep(_IMPORT_LOCK_SECONDS / 4)
            await self._hold(import_id)

    async def _dataset_annotations(self, video_id: str, collection_id: str, ref) -> None:
        """Keep what the dataset says about a video (today: a robot episode's
        task text) as annotations in the "dataset" layer, so search can use it."""
        task = (ref.meta or {}).get("task")
        if not isinstance(task, str) or not task.strip():
            return
        try:
            rows = clean_annotations([{"text": task, "data": {"field": "task"}}])
            await self.index.replace_annotations(video_id, collection_id, "dataset", rows,
                                                 {"origin": "dataset", "uri": ref.uri})
        except Exception:  # noqa: BLE001 - never fail an import over this
            log.exception("could not store dataset annotations for %s", video_id)

    async def _queue_refs(self, import_id: str, connector, refs, collection: dict, override: dict,
                          extra_meta: dict, revision: Optional[str] = None, *, fetch_later: bool = False) -> None:
        counts = {"skipped_duplicate": 0, "skipped_in_flight": 0, "queued": 0, "failed_to_queue": 0}
        errors: list[dict] = []
        for n, ref in enumerate(refs):
            rec = await self.index.get_import(import_id)
            if rec and rec.get("status") == "cancelled":
                break
            if not await self._hold(import_id):
                log.warning("import %s: another worker took over; stopping here", import_id)
                return
            vid = video_id_for(ref, collection["id"])
            try:
                existing = await self.store.get_file(vid)
                same = bool(existing and existing.get("etag") == ref.etag
                            and existing.get("collection_id") == collection["id"])
                state = (existing or {}).get("index_status")
                if same and existing.get("import_id") == import_id and state in ("pending", "processing", "ready", "failed"):
                    counts["queued"] += 1          # this import already queued it (carrying on)
                    continue
                if same and state in ("pending", "processing"):
                    # Another import is indexing this very file: deleting and
                    # re-queueing it would throw that work away.
                    counts["skipped_in_flight"] += 1
                    continue
                if same and state == "ready" and not override:
                    # Already indexed: nothing to redo, but a mapping may give it
                    # new fields, which need no re-indexing.
                    meta = {**(existing.get("metadata") or {}), **ref.meta, **extra_meta}
                    if meta != (existing.get("metadata") or {}):
                        await self.store.update_file(vid, lambda f: {**f, "metadata": meta})
                        await self.index.set_video_meta(vid, meta)
                    counts["skipped_duplicate"] += 1
                    continue
                if fetch_later and _fetch_when_indexed(ref):
                    # Fetched by the index job (sources.ensure_local) and removable once
                    # indexed: the disk holds only the videos being worked on, not the
                    # whole queue (a 53 GB dataset filled a 5 GB volume at the 11th video).
                    local, r2_key, duration = None, None, ref.duration_s
                    size = getattr(ref, "size_bytes", None)
                else:
                    if getattr(ref, "source_type", None) != "file":     # a local file is linked, not copied
                        await sources.make_room(self.store, getattr(ref, "size_bytes", None) or sources.UNKNOWN_SIZE,
                                                keep={vid})
                    handle = await connector.open(ref)
                    local = await materialize(handle, vid)
                    duration = ref.duration_s or await asyncio.to_thread(media._ffprobe_duration, local)
                    r2_key = None
                    if settings.import_store_sources and os.path.exists(local):
                        r2_key = await asyncio.to_thread(upload_source, local, vid, "video/mp4")
                    size = os.path.getsize(local) if os.path.exists(local) else None
                meta = {**ref.meta, **extra_meta}
                file_rec = {
                    "video_id": vid, "filename": ref.filename or os.path.basename(local or ref.uri),
                    "mime_type": "video/mp4", "size_bytes": size,
                    "local_path": local, "r2_key": r2_key, "source_type": ref.source_type, "source_uri": ref.uri,
                    "source_span": list(ref.span) if ref.span else None, "source_revision": revision,
                    "source_status": "ready", "etag": ref.etag, "duration": duration,
                    "collection_id": collection["id"], "metadata": meta, "import_id": import_id,
                    "index_status": "pending", "index_override": override or None, "index_attempts": 0, "index_fetch_waits": 0,
                    "index_stages": {}, "index_error": None,
                    "created_at": (existing or {}).get("created_at") or now(),
                }
                if existing:
                    await self.index.delete_video(vid)
                    await thumbnails.remove_all(vid)   # the source may have changed
                await self.store.put_file(file_rec)
                await self._dataset_annotations(vid, collection["id"], ref)
                await self.ingest.enqueue(vid, job="index")
                counts["queued"] += 1
            except Exception as exc:  # noqa: BLE001
                counts["failed_to_queue"] += 1
                if len(errors) < 20:
                    errors.append({"uri": ref.uri, "message": error_text(exc)[:300]})
                log.warning("import %s: could not queue %s: %s", import_id, ref.uri, exc)
            if n % 10 == 0:
                await self._save_counts(import_id, counts, errors)
        await self._save_counts(import_id, counts, errors, done=True)
        if refs:   # a Hub import's leftovers in the download cache (packed files, metadata)
            await asyncio.to_thread(sources.drop_hub_cache, refs[0].uri)
        await self._forget_token(import_id)
        await self._let_go(import_id)

    async def _save_counts(self, import_id: str, counts: dict, errors: list, done: bool = False) -> None:
        rec = await self.index.get_import(import_id)
        if rec is None:
            return
        rec["counts"].update(counts)
        rec["errors"] = errors
        rec["queueing_done"] = done
        rec["updated_at"] = now()
        await self.index.put_import(rec)

    async def view(self, rec: dict) -> dict:
        """Import record with live per-file progress folded in."""
        by_status = await self.store.count_files_by_status("import_id", rec["id"])
        counts = dict(rec.get("counts") or {})
        counts["indexed"] = by_status.get("ready", 0)
        counts["failed"] = by_status.get("failed", 0)
        counts["indexing"] = by_status.get("processing", 0) + by_status.get("pending", 0)
        out = {**rec, "counts": counts}
        if rec.get("status") == "running" and rec.get("queueing_done") and counts["indexing"] == 0:
            done_any = counts.get("queued") or counts.get("skipped_duplicate") or counts.get("skipped_in_flight")
            out["status"] = "completed" if done_any else "failed"
            if out["status"] != rec["status"]:
                await self.index.put_import({**rec, "status": out["status"], "updated_at": now()})
        return out
