from __future__ import annotations

import math
from typing import ClassVar, Protocol, Sequence

from ambient.index.types import Segment

MIN_SEGMENT_S = 0.5
# A stretch the segmenter left at the very start or end of a video, this short, joins
# the step next to it (Tempora often begins its first step ~1 s in, as the camera settles).
EDGE_FOLD_S = 1.5


class Segmenter(Protocol):
    name: ClassVar[str]
    provides_captions: bool

    async def segment(self, video_id: str, *, duration_s: float,
                      instruction: str | None = None, fields: Sequence[str] = (),
                      thinking: bool = False, task: str | None = None) -> list[Segment]: ...


def split_long_segments(segs: Sequence[Segment], max_s: float | None) -> list[Segment]:
    """Split segments longer than ``max_s`` into equal pieces. Pieces drop the
    segment's label and caption (they describe the whole step, so the captioner
    redoes them per piece) and keep the original in ``extra["parent"]``, so the
    step can be rebuilt from its pieces."""
    if not max_s or max_s <= 0:
        return list(segs)
    out: list[Segment] = []
    for s in segs:
        if s.duration <= max_s * 1.0001:
            out.append(s)
            continue
        n = math.ceil(s.duration / max_s)
        step = s.duration / n
        parent = {"start": s.start, "end": s.end, "label": s.label, "caption": s.caption}
        for i in range(n):
            out.append(Segment(start=round(s.start + i * step, 3),
                               end=round(s.end if i == n - 1 else s.start + (i + 1) * step, 3),
                               level=s.level, transcript=None,
                               extra={**(s.extra or {}), "parent": parent, "part": f"{i + 1}/{n}"}))
    return out


def normalize_segments(segs: Sequence[Segment], duration_s: float, *,
                       min_len: float = MIN_SEGMENT_S, fill_gaps: bool = True,
                       edge_fold_s: float = 0.0) -> list[Segment]:
    """Make any segmenter's output a clean, contiguous cover of [0, duration].

    Sorts, clips to the duration, resolves overlaps (a later segment starts where
    the previous ends), merges slivers shorter than ``min_len`` into a neighbour,
    and fills gaps with unlabelled segments so every second is indexed. Those
    segments are marked ``extra["gap"]``: the segmenter found no step there. A gap
    at the start or end no longer than ``edge_fold_s`` joins the step next to it.
    """
    dur = max(0.0, float(duration_s or 0.0))
    if dur <= 0:
        return []
    clean: list[Segment] = []
    for s in sorted(segs, key=lambda x: (x.start, x.end)):
        start = min(max(0.0, float(s.start)), dur)
        end = min(max(0.0, float(s.end)), dur)
        if end <= start:
            continue
        if clean and start < clean[-1].end:
            start = clean[-1].end
            if end <= start:
                continue
        clean.append(Segment(start=start, end=end, level=0, label=s.label, caption=s.caption,
                             transcript=s.transcript, extra=dict(s.extra or {})))

    out: list[Segment] = []
    cursor = 0.0
    for s in clean:
        if fill_gaps and s.start - cursor > 1e-6:
            gap = Segment(start=cursor, end=s.start, extra={"gap": True})
            if not out and gap.duration <= edge_fold_s:
                s.start = cursor                          # a short lead-in joins the first step
            elif gap.duration < min_len and out:
                out[-1].end = s.start
            else:
                out.append(gap)
        elif not fill_gaps and out and s.start < out[-1].end:
            s.start = out[-1].end
        out.append(s)
        cursor = s.end
    if fill_gaps and dur - cursor > 1e-6:
        if out and (dur - cursor < min_len or dur - cursor <= edge_fold_s):
            out[-1].end = dur                             # a short tail joins the last step
        else:
            out.append(Segment(start=cursor, end=dur, extra={"gap": True}))

    # Merge slivers into the previous segment (or the next, for the first one).
    merged: list[Segment] = []
    for s in out:
        if s.duration < min_len and merged:
            merged[-1].end = s.end
            continue
        merged.append(s)
    if len(merged) > 1 and merged[0].duration < min_len:
        merged[1].start = merged[0].start
        merged.pop(0)
    for s in merged:
        s.start = round(s.start, 3)
        s.end = round(s.end, 3)
    return merged
