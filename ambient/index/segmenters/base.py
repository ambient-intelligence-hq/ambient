from __future__ import annotations

from typing import ClassVar, Protocol, Sequence

from ambient.index.types import Segment

MIN_SEGMENT_S = 0.5


class Segmenter(Protocol):
    name: ClassVar[str]
    provides_captions: bool

    async def segment(self, video_id: str, *, duration_s: float,
                      instruction: str | None = None, fields: Sequence[str] = (),
                      thinking: bool = False, task: str | None = None) -> list[Segment]: ...


def normalize_segments(segs: Sequence[Segment], duration_s: float, *,
                       min_len: float = MIN_SEGMENT_S, fill_gaps: bool = True) -> list[Segment]:
    """Make any segmenter's output a clean, contiguous cover of [0, duration].

    Sorts, clips to the duration, resolves overlaps (a later segment starts where
    the previous ends), merges slivers shorter than ``min_len`` into a neighbour,
    and fills gaps with unlabelled segments so every second is indexed.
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
            gap = Segment(start=cursor, end=s.start)
            if gap.duration < min_len and out:
                out[-1].end = s.start
            else:
                out.append(gap)
        elif not fill_gaps and out and s.start < out[-1].end:
            s.start = out[-1].end
        out.append(s)
        cursor = s.end
    if fill_gaps and dur - cursor > 1e-6:
        if dur - cursor < min_len and out:
            out[-1].end = dur
        else:
            out.append(Segment(start=cursor, end=dur))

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
