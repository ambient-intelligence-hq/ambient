"""IndexPipeline: segment -> (caption | transcribe) -> rollup -> embed -> persist.

Each stage reports through a ``FileStatusSink`` so a failed stage can be
retried on its own; the server backs the sink with ``Store.update_file`` and
local mode with the SQLite index's ``videos`` table.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional, Protocol, Sequence

from ambient.config import settings
from ambient.index import media, task_line
from ambient.index.registry import (build_captioner, build_embedder, build_segmenter,
                                    build_transcriber)
from ambient.index.segmenters import (DEFAULT_INSTRUCTION, EDGE_FOLD_S, FixedSegmenter, ShotSegmenter, normalize_segments,
                                      split_long_segments)
from ambient.index.transcriber import slice_transcript
from ambient.index.types import STAGES, IndexConfig, MMDoc, Segment, error_text

log = logging.getLogger(__name__)


class FileStatusSink(Protocol):
    async def get(self, video_id: str) -> Optional[dict]: ...
    async def update(self, video_id: str, fields: dict[str, Any]) -> None: ...


class IndexPipeline:
    def __init__(self, index, files: FileStatusSink) -> None:
        self.index = index
        self.files = files

    async def _stage(self, video_id: str, stage: str, status: str, error: Optional[str] = None) -> None:
        rec = await self.files.get(video_id) or {}
        stages = dict(rec.get("index_stages") or {})
        stages[stage] = status
        fields: dict[str, Any] = {"index_stages": stages}
        if status == "failed":
            fields["index_error"] = f"{stage}: {error or 'unknown error'}"
        await self.files.update(video_id, fields)

    async def _cancel_running(self, video_id: str) -> None:
        """After a stage fails the video, mark the stages still shown as running."""
        rec = await self.files.get(video_id) or {}
        stages = dict(rec.get("index_stages") or {})
        running = [k for k, v in stages.items() if v == "processing"]
        if running:
            stages.update({k: "cancelled" for k in running})
            await self.files.update(video_id, {"index_stages": stages})

    async def run(self, video_id: str, cfg: IndexConfig, *, collection_id: Optional[str],
                  meta: Optional[dict] = None, duration_s: Optional[float] = None) -> dict:
        """Index one video end to end. Returns a summary dict. Raises on failure
        (after recording which stage failed)."""
        t0 = time.monotonic()
        tm: dict[str, float] = {}  # per-stage wall seconds (index_timings on the file row)

        def took(key: str, since: float) -> None:
            tm[key] = round(time.monotonic() - since, 2)

        # index_started_at - the file's created_at = time spent waiting in the ingest queue.
        warnings: list[str] = []  # non-fatal problems, kept on the file row as index_warnings
        await self.files.update(video_id, {"index_status": "processing", "index_error": None,
                                           "index_warnings": [],
                                           "index_config": cfg.to_dict(), "index_stages": {},
                                           "index_started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        t = time.monotonic()
        duration = duration_s or await media.probe_duration(video_id)
        if not duration_s:
            took("probe", t)
        if not duration:
            await self._stage(video_id, "segment", "failed", "could not read the video duration")
            await self.files.update(video_id, {"index_status": "failed"})
            raise RuntimeError(f"no duration for {video_id}")

        stage = "segment"
        try:
            # 1. segment (falls back to fixed windows if the configured segmenter fails)
            await self._stage(video_id, stage, "processing")
            t = time.monotonic()
            segmenter = build_segmenter(cfg)
            fallback = None
            # The one-line task: the video's own, or (mode "auto") one written from a few frames.
            task, task_source = (None, "none") if isinstance(segmenter, (FixedSegmenter, ShotSegmenter)) else \
                await task_line.resolve(video_id, duration, segmenter=cfg.segmenter, configured=cfg.segment_task,
                                        metadata_task=task_line.from_metadata(meta or {}, cfg.segment_task_fields))
            try:
                raw = await segmenter.segment(video_id, duration_s=duration,
                                              instruction=cfg.segment_instruction or DEFAULT_INSTRUCTION,
                                              fields=cfg.segment_fields, thinking=cfg.segment_thinking,
                                              task=task)
                # A segmenter that finds steps (and writes their captions) can leave stretches
                # with no step; short ones at the edges join the step next to them.
                segs = normalize_segments(raw, duration,
                                          edge_fold_s=EDGE_FOLD_S if getattr(segmenter, "provides_captions", False) else 0.0)
                if not segs:
                    raise RuntimeError("segmenter returned no segments")
            except Exception as exc:  # noqa: BLE001
                if isinstance(segmenter, FixedSegmenter):
                    raise
                log.warning("segmenter %s failed for %s (%s); falling back to fixed", cfg.segmenter, video_id, exc)
                fallback = f"{cfg.segmenter} failed: {error_text(exc)[:300]}"
                segmenter = FixedSegmenter(cfg.segment_seconds)
                segs = normalize_segments(await segmenter.segment(video_id, duration_s=duration), duration)
            took("segment", t)
            if cfg.segment_max_seconds:
                segs = split_long_segments(segs, cfg.segment_max_seconds)
            # Segmenters may report where the time went (tempora_modal: queue vs remote job).
            for k, v in (getattr(segmenter, "timings", None) or {}).items():
                tm[f"segment_{k}"] = round(v, 2)
            await self._stage(video_id, stage, "ready")
            if fallback:
                await self.files.update(video_id, {"index_segmenter_fallback": fallback})

            # 2. caption and transcribe concurrently
            stage = "caption"
            await self._stage(video_id, "caption", "processing")
            await self._stage(video_id, "transcribe", "processing")
            captioner = build_captioner()
            transcriber = build_transcriber(cfg.transcribe)
            # A stretch where a step segmenter found no step stays unlabelled: the captioner,
            # which sees neither the task nor the steps around it, named scenery or made up
            # actions there. It is still indexed by its frames.
            steps = getattr(segmenter, "provides_captions", False)
            to_caption = [s for s in segs if not (steps and s.extra.get("gap"))]
            skip_caption = steps and all(s.caption for s in to_caption)

            async def do_caption():
                if not skip_caption:
                    tc = time.monotonic()
                    await captioner.caption(video_id, to_caption, duration_s=duration)
                    took("caption", tc)

            async def do_transcribe():
                tt = time.monotonic()
                try:
                    return await transcriber.transcribe(video_id)
                except Exception as exc:  # noqa: BLE001 - speech is optional
                    log.warning("transcription failed for %s: %s", video_id, exc)
                    await self._stage(video_id, "transcribe", "failed", error_text(exc)[:300])
                    return None
                finally:
                    took("transcribe", tt)

            # Wait for both, so a caption failure never leaves transcribe shown as running.
            cap_res, words = await asyncio.gather(do_caption(), do_transcribe(), return_exceptions=True)
            if isinstance(words, BaseException):
                words = None
            if words is not None:
                slice_transcript(words, segs)
                await self._stage(video_id, "transcribe", "ready" if words else "skipped")
            if isinstance(cap_res, BaseException):
                raise cap_res
            uncaptioned = [s for s in segs if s.extra.get("caption_error")]
            if uncaptioned:
                warnings.append(f"caption: {len(uncaptioned)} of {len(segs)} segments left uncaptioned "
                                f"({uncaptioned[0].extra['caption_error']})")
            await self._stage(video_id, "caption",
                              "skipped" if skip_caption else "partial" if uncaptioned else "ready")

            # 3. roll-ups (level 1 spans + level 2 whole-video summary). Optional:
            # a failed summary call leaves the video indexed without a summary.
            stage = "rollup"
            await self._stage(video_id, stage, "processing")
            t = time.monotonic()
            try:
                rollups = await captioner.rollup(video_id, segs, duration, context=summary_task(cfg, meta, task))
                await self._stage(video_id, stage, "ready")
            except Exception as exc:  # noqa: BLE001 - summaries are optional
                log.warning("rollup failed for %s: %s", video_id, error_text(exc))
                rollups = []
                warnings.append(f"rollup: {error_text(exc)[:300]}")
                await self._stage(video_id, stage, "failed", error_text(exc)[:300])
            took("rollup", t)
            all_segs = segs + rollups
            summary = next((s.caption for s in rollups if s.level == 2), None)

            # 4. persist + embed
            stage = "embed"
            await self._stage(video_id, stage, "processing")
            t = time.monotonic()
            ids = await self.index.replace_segments(video_id, collection_id, all_segs, meta or {})
            took("persist", t)
            await self._embed(video_id, cfg, all_segs, ids, duration, tm)
            await self._stage(video_id, stage, "ready")
        except Exception as exc:
            await self._stage(video_id, stage, "failed", error_text(exc)[:500])
            await self._cancel_running(video_id)
            tm["total"] = round(time.monotonic() - t0, 2)
            await self.files.update(video_id, {"index_status": "failed", "index_timings": tm,
                                               "index_warnings": warnings})
            raise

        elapsed = round(time.monotonic() - t0, 1)
        tm["total"] = elapsed
        result = {"index_status": "ready", "segments_count": len(segs), "summary": summary,
                  "duration": duration, "index_seconds": elapsed, "index_timings": tm,
                  "index_warnings": warnings, "index_error": None,
                  # A task written for the segmenter is kept, so a reader can see what it was told.
                  "index_segment_task": task if task_source == "written" and not fallback else None}
        if summary:
            # The roll-up summary replaces the old get_video_description output.
            result.update({"description": summary, "description_status": "ready"})
        await self.files.update(video_id, result)
        log.info("indexed %s: %d segments in %.1fs %s", video_id, len(segs), elapsed, tm)
        return result

    async def resummarize(self, video_id: str, cfg: IndexConfig, *, collection_id: Optional[str],
                          meta: Optional[dict] = None, duration_s: Optional[float] = None,
                          written_task: Optional[str] = None) -> Optional[str]:
        """Write a video's summaries again from the steps already stored (nothing is
        segmented, captioned or transcribed again, and the steps keep their vectors).
        ``written_task`` is a task line written for the segmenter when the video had
        none. Returns the new video summary."""
        stored = await self.index.list_segments(video_id, level=0)
        if not stored:
            return None
        segs = [Segment(start=s.start, end=s.end, level=0, label=s.label, caption=s.caption,
                        transcript=s.transcript, extra=dict(s.extra or {})) for s in stored]
        duration = float(duration_s or max(s.end for s in segs))
        await self._stage(video_id, "rollup", "processing")
        try:
            rollups = await build_captioner().rollup(video_id, segs, duration,
                                                     context=summary_task(cfg, meta, written_task))
        except Exception as exc:
            await self._stage(video_id, "rollup", "failed", error_text(exc)[:300])
            raise
        ids = await self.index.replace_rollups(video_id, collection_id, rollups, meta or {})
        await self._embed(video_id, cfg, rollups, ids, duration)
        await self._stage(video_id, "rollup", "ready")
        summary = next((s.caption for s in rollups if s.level == 2), None)
        if summary:
            await self.files.update(video_id, {"summary": summary, "description": summary,
                                               "description_status": "ready"})
        return summary

    async def _embed(self, video_id: str, cfg: IndexConfig, segs: Sequence[Segment], ids: Sequence[int],
                     duration: float, tm: Optional[dict] = None) -> None:
        tm = tm if tm is not None else {}
        emb = build_embedder(cfg.embedding_provider, cfg.embedding_model, cfg.embedding_dimensions)
        info = emb.info
        n_frames = min(settings.embedding_max_frames, info.max_frames or settings.embedding_max_frames)
        docs: list[MMDoc] = []
        frames_only: list[MMDoc] = []
        sem = asyncio.Semaphore(4)

        async def doc_for(s: Segment) -> tuple[MMDoc, Optional[MMDoc]]:
            text = " ".join(p for p in [s.label or "", s.caption or ""] if p).strip()
            frames = None
            if info.takes_images and s.level == 0 and cfg.embedding_input != "text":
                n = max(1, min(n_frames, int(s.duration * settings.embedding_fps) + 1))
                async with sem:
                    frames = await media.sample_frames(video_id, s.start, s.end, n,
                                                       max_dim=settings.embedding_max_dim, duration=duration)
            if not text and not frames:
                text = "no step"      # a gap with nothing else to embed (text-only embedding)
            joint = MMDoc(text=text or None, frames=frames)
            fo = MMDoc(frames=frames) if (cfg.embedding_frames_only and frames) else None
            return joint, fo

        t = time.monotonic()
        pairs = await asyncio.gather(*(doc_for(s) for s in segs))
        tm["embed_frames"] = round(time.monotonic() - t, 2)
        docs = [p[0] for p in pairs]
        t = time.monotonic()
        vectors = await emb.embed_documents(docs)
        tm["embed_api"] = round(time.monotonic() - t, 2)
        t = time.monotonic()
        await self.index.put_embeddings(ids, "joint", info.model, vectors)
        tm["embed_store"] = round(time.monotonic() - t, 2)
        fo_pairs = [(sid, p[1]) for sid, p in zip(ids, pairs) if p[1] is not None]
        if fo_pairs:
            fo_vecs = await emb.embed_documents([d for _, d in fo_pairs])
            await self.index.put_embeddings([sid for sid, _ in fo_pairs], "frames", info.model, fo_vecs)


def summary_task(cfg: IndexConfig, meta: Optional[dict], task: Any = None) -> Optional[str]:
    """The task line the summaries are given: the one the segmenter was given, else the
    video's own from the collection's task fields (which leaves out notes on filming).
    Nothing else of the video's metadata: given all of it, the summary model wrote the
    phone, the screen orientation and the recording instructions into summaries as if
    they had been seen."""
    if task is None and task_line.mode_for(cfg.segmenter, cfg.segment_task) != "off":
        task = task_line.from_metadata(meta or {}, cfg.segment_task_fields)
    text = " ".join(str(task).split()) if task is not None else ""
    return text or None


__all__ = ["IndexPipeline", "FileStatusSink", "STAGES", "summary_task"]
