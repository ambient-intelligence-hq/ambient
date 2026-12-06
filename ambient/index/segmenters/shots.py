from __future__ import annotations

from typing import ClassVar, Sequence

from ambient.index import media
from ambient.index.segmenters.fixed import FixedSegmenter
from ambient.index.types import Segment


class ShotSegmenter:
    """Shot boundaries from ffmpeg's scene score.

    Shots shorter than ``min_s`` merge into the previous one and shots longer than
    ``max_s`` are split, so continuous footage (no cuts) degrades to fixed windows.
    """
    name: ClassVar[str] = "shots"
    provides_captions = False

    def __init__(self, threshold: float = 0.3, min_s: float = 3.0, max_s: float = 45.0) -> None:
        self.threshold, self.min_s, self.max_s = threshold, min_s, max_s

    async def segment(self, video_id: str, *, duration_s: float, instruction: str | None = None,
                      fields: Sequence[str] = (), thinking: bool = False,
                      task: str | None = None) -> list[Segment]:
        cuts = [c for c in await media.scene_cuts(video_id, self.threshold) if 0 < c < duration_s]
        bounds = [0.0]
        for c in sorted(cuts):
            if c - bounds[-1] >= self.min_s:
                bounds.append(c)
        if duration_s - bounds[-1] < self.min_s and len(bounds) > 1:
            bounds.pop()
        bounds.append(float(duration_s))
        out: list[Segment] = []
        splitter = FixedSegmenter(self.max_s)
        for a, b in zip(bounds, bounds[1:]):
            if b - a > self.max_s:
                for s in await splitter.segment(video_id, duration_s=b - a):
                    out.append(Segment(start=a + s.start, end=a + s.end))
            else:
                out.append(Segment(start=a, end=b))
        return out
