"""Segment captions (VLM, batched) and text-only roll-up summaries."""
from __future__ import annotations

import asyncio
import logging
from typing import Optional, Protocol, Sequence

from ambient.index import llm, media
from ambient.index.types import Segment, error_text

log = logging.getLogger(__name__)


class Captioner(Protocol):
    async def caption(self, video_id: str, segments: list[Segment], *,
                      duration_s: Optional[float] = None) -> list[Segment]: ...

    async def rollup(self, video_id: str, segments: list[Segment], duration_s: float, *,
                     context: Optional[str] = None) -> list[Segment]: ...


_CAPTION_SYSTEM = (
    "You caption video segments for a search index. For each segment you get frames "
    "labelled with timestamps. Describe what is visible and happening: people or robots, "
    "objects (with colours), actions and their outcome, and any readable on-screen text. "
    "Be concrete and literal; do not guess at intent you cannot see. Reply with JSON only: "
    '{"segments": [{"index": <int>, "label": "<3-8 word action label>", '
    '"caption": "<1-2 sentences>", "on_screen_text": "<text or empty>"}]}'
)

_ROLLUP_SYSTEM = (
    "You summarise timestamped captions of a video into a search-friendly summary. Mention "
    "the main activities in order, key objects and people, and anything notable. A task line, "
    "when given, says what the person set out to do: use it to understand the captions, but "
    "describe only what the captions show happened. Never mention the camera, phone or device, "
    "the screen orientation, or how the video was recorded. Reply with "
    'JSON only: {"label": "<short title>", "summary": "<3-6 sentences>"}'
)


class LLMCaptioner:
    def __init__(self, *, model: Optional[str] = None, base_url: Optional[str] = None,
                 api_key: Optional[str] = None, frames_per_segment: int = 8, batch_size: int = 4,
                 max_dim: int = 512, concurrency: int = 4, span_s: float = 300.0) -> None:
        self.model, self.base_url, self.api_key = model, base_url, api_key
        self.frames_per_segment = max(1, frames_per_segment)
        self.batch_size = max(1, batch_size)
        self.max_dim = max_dim
        self.concurrency = max(1, concurrency)
        self.span_s = span_s

    async def caption(self, video_id: str, segments: list[Segment], *,
                      duration_s: Optional[float] = None) -> list[Segment]:
        """Caption the segments that have no caption yet.

        A failed batch leaves its segments uncaptioned and marks them with
        ``extra["caption_error"]``; the video is still indexed (labels, speech and
        frame embeddings still make those segments findable). Raises only when
        every batch failed and no segment has a caption or label to fall back on."""
        todo = [i for i, s in enumerate(segments) if not s.caption]
        batches = [todo[i:i + self.batch_size] for i in range(0, len(todo), self.batch_size)]
        sem = asyncio.Semaphore(self.concurrency)

        async def run(batch: list[int]) -> Optional[BaseException]:
            async with sem:
                try:
                    await self._caption_batch(video_id, segments, batch, duration_s)
                    return None
                except Exception as exc:  # noqa: BLE001 - recorded per segment
                    log.warning("caption batch failed for %s (%d segments): %s", video_id, len(batch),
                                error_text(exc))
                    for i in batch:
                        segments[i].extra["caption_error"] = error_text(exc)[:300]
                    return exc

        errors = [e for e in await asyncio.gather(*(run(b) for b in batches)) if e is not None]
        if errors and len(errors) == len(batches) and not any(s.caption or s.label for s in segments):
            raise errors[0]
        return segments

    async def _caption_batch(self, video_id: str, segments: list[Segment], batch: list[int],
                             duration_s: Optional[float]) -> None:
        content: list[dict] = [{"type": "text", "text": f"Caption these {len(batch)} segments."}]
        for local_i, seg_i in enumerate(batch):
            seg = segments[seg_i]
            n = min(self.frames_per_segment, max(2, int(seg.duration) + 1))
            frames = await media.sample_frames(video_id, seg.start, seg.end, n,
                                               max_dim=self.max_dim, duration=duration_s)
            content.append({"type": "text",
                            "text": f"Segment index {local_i}: {seg.start:.1f}s to {seg.end:.1f}s"})
            content.extend(llm.frame_parts(frames))
        data = await llm.chat_json(system=_CAPTION_SYSTEM, content=content, model=self.model,
                                   base_url=self.base_url, api_key=self.api_key, max_tokens=4000)
        items = data.get("segments") if isinstance(data, dict) else data
        for item in items or []:
            try:
                local_i = int(item.get("index"))
                seg = segments[batch[local_i]]
            except (TypeError, ValueError, IndexError, AttributeError):
                continue
            seg.caption = (item.get("caption") or "").strip() or seg.caption
            if not seg.label and item.get("label"):
                seg.label = str(item["label"]).strip()
            ost = (item.get("on_screen_text") or "").strip()
            if ost:
                seg.extra["on_screen_text"] = ost

    async def rollup(self, video_id: str, segments: list[Segment], duration_s: float, *,
                     context: Optional[str] = None) -> list[Segment]:
        """Level 1: ~span_s spans (only for videos longer than 1.5 spans). Level 2: the video."""
        base = [s for s in segments if s.level == 0]
        if not base:
            return []
        out: list[Segment] = []
        if duration_s > 1.5 * self.span_s:
            spans: list[list[Segment]] = [[]]
            for s in base:
                if spans[-1] and s.end - spans[-1][0].start > self.span_s:
                    spans.append([])
                spans[-1].append(s)
            sem = asyncio.Semaphore(self.concurrency)

            async def one(group: list[Segment]) -> Segment:
                async with sem:
                    return await self._summarise(group, 1, context)

            out.extend(await asyncio.gather(*(one(g) for g in spans)))
        whole = await self._summarise(out or base, 2, context, start=0.0, end=duration_s)
        out.append(whole)
        return out

    async def _summarise(self, group: Sequence[Segment], level: int, context: Optional[str],
                         start: Optional[float] = None, end: Optional[float] = None) -> Segment:
        lines = []
        for s in group:
            text = s.caption or s.label or ""
            if s.transcript:
                text += f' (speech: "{s.transcript[:300]}")'
            lines.append(f"[{s.start:.0f}-{s.end:.0f}s] {text}")
        prompt = ("\n".join(lines))[:30000]
        if context:
            prompt = f"Task: {context}\n\n{prompt}"
        data = await llm.chat_json(system=_ROLLUP_SYSTEM, content=prompt, model=self.model,
                                   base_url=self.base_url, api_key=self.api_key, max_tokens=1500)
        data = data if isinstance(data, dict) else {}
        return Segment(start=group[0].start if start is None else start,
                       end=group[-1].end if end is None else end, level=level,
                       label=(data.get("label") or None), caption=(data.get("summary") or None))
