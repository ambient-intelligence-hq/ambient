"""Speech to text with word timestamps, sliced into segments."""
from __future__ import annotations

import logging
import os
from typing import Optional, Protocol, Sequence

import aiohttp

from ambient.index import media
from ambient.index.types import Segment, Word

log = logging.getLogger(__name__)


class Transcriber(Protocol):
    async def transcribe(self, video_id: str) -> list[Word]: ...


class NoTranscriber:
    async def transcribe(self, video_id: str) -> list[Word]:
        return []


class OpenAITranscriber:
    """Any OpenAI-compatible ``/audio/transcriptions`` (whisper-1 and similar) with
    ``timestamp_granularities=word``. Videos without an audio track return []."""

    def __init__(self, *, model: str = "whisper-1", base_url: Optional[str] = None,
                 api_key: Optional[str] = None) -> None:
        self.model = model
        self.base_url = (base_url or "https://api.openai.com/v1").rstrip("/")
        self.api_key = api_key

    async def transcribe(self, video_id: str) -> list[Word]:
        if not await media.has_audio(video_id):
            return []
        if not self.api_key:
            log.warning("transcriber: no STT API key; skipping %s", video_id)
            return []
        path = await media.extract_audio(video_id)
        if not path:
            return []
        try:
            if os.path.getsize(path) > 24 * 1024 * 1024:
                log.warning("transcriber: audio for %s over 24 MB; skipping (chunking not built)", video_id)
                return []
            form = aiohttp.FormData()
            form.add_field("model", self.model)
            form.add_field("response_format", "verbose_json")
            form.add_field("timestamp_granularities[]", "word")
            form.add_field("file", open(path, "rb"), filename=os.path.basename(path),
                           content_type="audio/mpeg")
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=900)) as s:
                async with s.post(f"{self.base_url}/audio/transcriptions", data=form,
                                  headers={"Authorization": f"Bearer {self.api_key}"}) as r:
                    if r.status != 200:
                        raise RuntimeError(f"transcription failed ({r.status}): {(await r.text())[:300]}")
                    data = await r.json()
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        words = data.get("words") or []
        return [Word(start=float(w["start"]), end=float(w["end"]), text=str(w["word"]).strip())
                for w in words if w.get("word") is not None]


def slice_transcript(words: Sequence[Word], segments: list[Segment]) -> list[Segment]:
    """Assign each word to the segment containing its midpoint; fill ``transcript``."""
    if not words:
        return segments
    level0 = sorted((s for s in segments if s.level == 0), key=lambda s: s.start)
    buckets: dict[int, list[str]] = {}
    j = 0
    for w in sorted(words, key=lambda w: w.start):
        mid = (w.start + w.end) / 2
        while j < len(level0) - 1 and mid >= level0[j].end:
            j += 1
        if level0 and level0[j].start <= mid <= level0[j].end + 1e-6:
            buckets.setdefault(j, []).append(w.text)
    for i, seg in enumerate(level0):
        if i in buckets:
            seg.transcript = " ".join(buckets[i]).strip() or None
    return segments

