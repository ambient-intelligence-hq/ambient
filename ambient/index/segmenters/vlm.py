"""Instruction-conditioned segmentation with a VLM (Tempora-1 or any similar model).

Any OpenAI-compatible endpoint works if the model returns
``{"chunks": [{"start": s, "end": s, "label": ..., <fields>}]}``. Long videos
are cut into overlapping windows; chunks are stitched at each seam.

``input="frames"`` sends timestamp-labelled frames (any image-capable model);
``input="video"`` sends the window as a clip (Tempora-1 on vLLM, Gemini).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, ClassVar, Optional, Sequence

from ambient.index import llm, media
from ambient.index.types import Segment

log = logging.getLogger(__name__)

DEFAULT_INSTRUCTION = (
    "Split the video into contiguous segments wherever the activity, scene, topic or "
    "speaker changes. Every second belongs to exactly one segment. For each segment give a "
    "short label, a one-sentence caption of what is visible (people, objects, actions), and "
    "any on-screen text."
)

_SYSTEM = (
    "You are a temporal video segmentation model. You receive a video (as a clip or as "
    "frames labelled with their timestamps) and an instruction saying what counts as a "
    "segment. Return ONLY JSON of the form "
    '{"chunks": [{"start": <seconds>, "end": <seconds>, "label": "<short label>", ...}]} '
    "with chunks in chronological order. Times are absolute seconds of the original video."
)


class VLMSegmenter:
    name: ClassVar[str] = "vlm"

    def __init__(self, *, model: Optional[str] = None, base_url: Optional[str] = None,
                 api_key: Optional[str] = None, input: str = "frames", fps: float = 1.0,
                 window_s: float = 180.0, overlap_s: float = 20.0, max_dim: int = 448,
                 concurrency: int = 3) -> None:
        self.model, self.base_url, self.api_key = model, base_url, api_key
        self.input = input
        self.fps = max(0.1, float(fps))
        self.window_s = max(10.0, float(window_s))
        self.overlap_s = max(0.0, min(float(overlap_s), self.window_s / 3))
        self.max_dim = max_dim
        self.concurrency = max(1, concurrency)
        self.provides_captions = True

    def windows(self, duration_s: float) -> list[tuple[float, float]]:
        if duration_s <= self.window_s:
            return [(0.0, float(duration_s))]
        step = self.window_s - self.overlap_s
        out, start = [], 0.0
        while start < duration_s:
            end = min(duration_s, start + self.window_s)
            out.append((start, end))
            if end >= duration_s:
                break
            start += step
        if len(out) > 1 and out[-1][1] - out[-1][0] < self.overlap_s * 1.5:
            last = out.pop()
            out[-1] = (out[-1][0], last[1])
        return out

    async def segment(self, video_id: str, *, duration_s: float, instruction: str | None = None,
                      fields: Sequence[str] = (), thinking: bool = False,
                      task: str | None = None) -> list[Segment]:
        wins = self.windows(float(duration_s))
        sem = asyncio.Semaphore(self.concurrency)

        async def run(w: tuple[float, float]) -> list[Segment]:
            async with sem:
                return await self._segment_window(video_id, w, instruction or DEFAULT_INSTRUCTION,
                                                  list(fields), thinking, duration_s, task)

        per_window = await asyncio.gather(*(run(w) for w in wins))
        return stitch(wins, per_window)

    async def _segment_window(self, video_id: str, win: tuple[float, float], instruction: str,
                              fields: list[str], thinking: bool, duration_s: float,
                              task: str | None = None) -> list[Segment]:
        ws, we = win
        extra_fields = [f for f in fields if f not in ("label",)]
        ask = ((f"Task: {task}\n" if task else "") + f"Instruction: {instruction}\n"
               f"This window covers {ws:.1f}s to {we:.1f}s of the video.\n"
               f"For each chunk return: start, end, label"
               + (", " + ", ".join(extra_fields) if extra_fields else "") + ".")
        content: list[dict[str, Any]] = [{"type": "text", "text": ask}]
        relative = False
        if self.input == "video":
            clip = await media.fetch_clip(video_id, ws, we, fps=max(1, int(round(self.fps))),
                                          max_dim=self.max_dim)
            if clip is None:
                raise RuntimeError(f"no clip for {video_id} {ws}-{we}")
            url = clip.clip_url
            if not url and clip.clip_file_path:
                from ambient.llm import video_to_data_url
                url = video_to_data_url(clip.clip_file_path)
            content.append({"type": "video_url", "video_url": {"url": url}})
            content[0]["text"] += (f"\nThe clip starts at {ws:.1f}s; you may give times relative "
                                   f"to the clip start, they will be offset by {ws:.1f}s.")
            relative = True
        else:
            frames = await media.frames_at_fps(video_id, ws, we, self.fps, max_dim=self.max_dim,
                                               duration=duration_s)
            if not frames:
                raise RuntimeError(f"no frames for {video_id} {ws}-{we}")
            content.extend(llm.frame_parts(frames))
        data = await llm.chat_json(system=_SYSTEM, content=content, model=self.model,
                                   base_url=self.base_url, api_key=self.api_key,
                                   thinking=thinking, max_tokens=8000)
        chunks = data.get("chunks") if isinstance(data, dict) else data
        out: list[Segment] = []
        for c in chunks or []:
            try:
                s, e = float(c["start"]), float(c["end"])
            except (KeyError, TypeError, ValueError):
                continue
            if relative and e <= (we - ws) + 1.0 and ws > 0:
                s, e = s + ws, e + ws
            extra = {k: v for k, v in c.items() if k not in ("start", "end", "label", "caption")}
            out.append(Segment(start=s, end=e, label=_str(c.get("label")),
                               caption=_str(c.get("caption")), extra=extra))
        return out


def _str(v: Any) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def stitch(windows: list[tuple[float, float]], per_window: list[list[Segment]]) -> list[Segment]:
    """Join per-window chunks: each window owns the time up to the middle of its
    overlap with the next; a chunk straddling a seam is merged with the next
    window's first chunk when their labels match."""
    if len(windows) == 1:
        return sorted(per_window[0], key=lambda s: s.start)
    out: list[Segment] = []
    for k, (win, segs) in enumerate(zip(windows, per_window)):
        lo = -1e9 if k == 0 else (windows[k - 1][1] + win[0]) / 2
        hi = 1e9 if k == len(windows) - 1 else (win[1] + windows[k + 1][0]) / 2
        mine = [s for s in sorted(segs, key=lambda s: s.start) if lo <= (s.start + s.end) / 2 < hi]
        if out and mine:
            prev, first = out[-1], mine[0]
            same = (prev.label or "").strip().lower() == (first.label or "").strip().lower()
            if same and first.start <= prev.end + 2.0:
                prev.end = max(prev.end, first.end)
                mine = mine[1:]
        out.extend(mine)
    return out
