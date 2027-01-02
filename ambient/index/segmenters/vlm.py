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
import re
from dataclasses import replace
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


# A boundary this close to a window's own edge is where its frames stop, not a cut the model saw.
EDGE_S = 0.3
# Cuts the two windows place this close together are the same cut.
AGREE_S = 1.0


def stitch(windows: list[tuple[float, float]], per_window: list[list[Segment]]) -> list[Segment]:
    """Join per-window steps into one list, one overlap at a time (see ``_join``)."""
    out = sorted(per_window[0], key=lambda s: s.start) if per_window else []
    for k in range(1, len(windows)):
        nxt = sorted(per_window[k], key=lambda s: s.start)
        if not out or not nxt:
            out = out or nxt
            continue
        out = _join(out, nxt, windows[k][0], windows[k - 1][1])
    return out


def _join(a: list[Segment], b: list[Segment], lo: float, hi: float) -> list[Segment]:
    """Join two windows that both see ``lo``..``hi``.

    The join makes one cut inside the overlap, at a boundary both windows place there if
    there is one (the one nearest the middle), else at one either window places there.
    The earlier window's steps are kept up to the cut and the later window's from it,
    so no stretch is left to neither window. A boundary at a window's own edge is where
    its frames stop, so it is never the cut. When neither window has a boundary inside
    the overlap, one step runs through it: the two pieces become one step with the
    earlier window's label, and the later window's steps that name that object by
    another name take the earlier name. Steps either side of the cut with the same
    label become one step.
    """
    mid = (lo + hi) / 2
    a_cuts = [t for s in a for t in (s.start, s.end) if lo < t < hi - EDGE_S]
    b_cuts = [t for s in b for t in (s.start, s.end) if lo + EDGE_S < t < hi]
    agreed = [t for t in a_cuts if any(abs(t - u) <= AGREE_S for u in b_cuts)]
    pool = agreed or a_cuts or b_cuts
    if pool:
        cut = min(pool, key=lambda t: abs(t - mid))
        left = [replace(s, end=min(s.end, cut)) for s in a if s.start < cut]
        right = [replace(s, start=max(s.start, cut)) for s in b if s.end > cut]
        left = [s for s in left if s.end - s.start > 1e-6]
        right = [s for s in right if s.end - s.start > 1e-6]
        if left and right and _same(left[-1].label, right[0].label) and right[0].start - left[-1].end < 1e-6:
            left[-1] = replace(left[-1], end=right[0].end)
            right = right[1:]
        return left + right
    a_in = [s for s in a if s.end > lo]
    b_in = [s for s in b if s.start < hi]
    if not (a_in and b_in):
        # Only one window has a step in the overlap: it has the overlap to itself.
        return ([s for s in a if s.end <= lo] + a_in + [s for s in b if s.start >= hi]) if a_in else \
               ([s for s in a if s.end <= lo] + b)
    first = min(a_in, key=lambda s: s.start)           # the earlier window's step that runs on
    last = max(b_in, key=lambda s: s.end)              # the later window's step it continues as
    joined = replace(first, end=max(first.end, last.end))
    rest = [s for s in b if s.start >= last.end - 1e-6 and s is not last]
    old, new = _object(last.label), _object(first.label)
    if old and new and old != new:
        pat = re.compile(rf"\b{re.escape(old)}\b", re.IGNORECASE)
        rest = [replace(s, label=pat.sub(new, s.label)) if s.label and pat.search(s.label) else s for s in rest]
    return [s for s in a if s.end <= first.start + 1e-6 and s is not first] + [joined] + rest


def _same(x: Optional[str], y: Optional[str]) -> bool:
    return (x or "").strip().lower() == (y or "").strip().lower()


# The object a label names: the words after "the", up to a preposition or the end.
_OBJECT = re.compile(r"\bthe ((?:[a-z]+[- ]){0,3}?[a-z]+?)(?=\s+(?:on|in|into|onto|from|with|to|and|of|off|"
                     r"out|under|over|using|by|at|inside|for)\b|[.,;]|$)")


def _object(label: Optional[str]) -> Optional[str]:
    m = _OBJECT.search((label or "").strip().lower())
    return m.group(1) if m else None
