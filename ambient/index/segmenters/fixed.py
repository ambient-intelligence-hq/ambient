from __future__ import annotations

import math
from typing import ClassVar, Sequence

from ambient.index.types import Segment


class FixedSegmenter:
    """Fixed windows (default 45 s, matching the ingest tiles). Never captions."""
    name: ClassVar[str] = "fixed"
    provides_captions = False

    def __init__(self, seconds: float = 45.0) -> None:
        self.seconds = max(1.0, float(seconds))

    async def segment(self, video_id: str, *, duration_s: float, instruction: str | None = None,
                      fields: Sequence[str] = (), thinking: bool = False,
                      task: str | None = None) -> list[Segment]:
        dur = float(duration_s or 0)
        if dur <= 0:
            return []
        n = max(1, math.ceil(dur / self.seconds - 1e-9))
        # A trailing window shorter than a third of a step is folded into the last one.
        if n > 1 and dur - (n - 1) * self.seconds < self.seconds / 3:
            n -= 1
        return [Segment(start=i * self.seconds, end=(dur if i == n - 1 else (i + 1) * self.seconds))
                for i in range(n)]
