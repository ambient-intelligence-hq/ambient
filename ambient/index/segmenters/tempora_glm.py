"""Tempora on GLM 5.3 Flash, served by an OpenAI-compatible endpoint (Fireworks).

One request per clip: frames as time-stamped contact sheets, then the events
instruction the model was trained with (see ``tempora_sheets``). Videos longer
than ``WINDOW_S`` are sent as overlapping windows and stitched. With ``votes``
above 1, each window is sent that many times with the frames shifted a little,
and the answers are voted into one.

The model was trained on one instruction wording, so a collection's own
``segment_instruction`` is not sent. It writes a label and a one-sentence
description per segment (the caption); it does not read on-screen text.
By default one rule of that wording is changed so that a robot arm's return to
rest is its own segment (``report_return``, a collection's ``segment_return``).

Config: SEGMENTER=tempora_glm (or a collection's ``index.segmenter``),
TEMPORA_GLM_MODEL=<model id>, TEMPORA_GLM_API_KEY=<key>, and optionally
TEMPORA_GLM_BASE_URL. Needs PyAV (the ``index`` extra).
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, ClassVar, Optional, Sequence

import aiohttp

from ambient.index import media
from ambient.index.segmenters import tempora_sheets as sheets
from ambient.index.segmenters.vlm import VLMSegmenter, stitch
from ambient.index.types import Segment

log = logging.getLogger(__name__)

_RETRY_STATUS = {408, 429, 500, 502, 503, 504, 529}
MAX_VOTES = 3
# The model's last segment ends on the last frame it saw, a little before the video's
# stated length (which can include a longer audio track). A tail this short is part of it.
TAIL_S = 1.0
_SEM: Optional[asyncio.Semaphore] = None
_DECODE_SEM: Optional[asyncio.Semaphore] = None


def _sem(n: int) -> asyncio.Semaphore:
    """Requests in flight to the model, per process."""
    global _SEM
    if _SEM is None:
        _SEM = asyncio.Semaphore(max(1, n))
    return _SEM


def _decode_sem(n: int) -> asyncio.Semaphore:
    """Windows being decoded into sheets at once, per process (CPU and memory bound)."""
    global _DECODE_SEM
    if _DECODE_SEM is None:
        _DECODE_SEM = asyncio.Semaphore(max(1, n))
    return _DECODE_SEM


class _Busy(Exception):
    """A failed call that another try may fix: a transport error or a busy status."""


def _worth_retrying(status: int, text: str) -> bool:
    """Busy statuses, and Fireworks' 400 "Native multimodal prefill failed": it now and
    then answers that to a request that succeeds when sent again."""
    return status in _RETRY_STATUS or (status == 400 and "prefill failed" in (text or "").lower())


def available() -> Optional[str]:
    """None when this engine can run the segmenter, else why not."""
    from ambient.config import settings
    if not (settings.tempora_glm_model and settings.tempora_glm_api_key):
        return "TEMPORA_GLM_MODEL and TEMPORA_GLM_API_KEY are not set"
    try:
        import av  # noqa: F401
    except ImportError:
        return "PyAV is not installed (the index extra)"
    return None


class TemporaGLMSegmenter:
    name: ClassVar[str] = "tempora_glm"

    def __init__(self, *, model: str, api_key: str, base_url: str, votes: int = 1,
                 window_s: float = sheets.WINDOW_S, overlap_s: float = sheets.OVERLAP_S,
                 concurrency: int = 4, decode_concurrency: int = 4, timeout_s: float = 600.0, attempts: int = 3,
                 describe: bool = True, report_return: bool = True) -> None:
        if not (model and api_key and base_url):
            raise ValueError("SEGMENTER=tempora_glm needs TEMPORA_GLM_MODEL and TEMPORA_GLM_API_KEY")
        self.model, self.api_key, self.base_url = model, api_key, base_url.rstrip("/")
        self.votes = max(1, min(MAX_VOTES, int(votes or 1)))
        self.windower = VLMSegmenter(window_s=window_s, overlap_s=overlap_s)
        self.concurrency, self.timeout_s, self.attempts = concurrency, timeout_s, max(1, attempts)
        self.decode_concurrency = decode_concurrency
        self.describe = describe
        self.report_return = bool(report_return)
        self.provides_captions = describe
        # Where segment() spent its time: building sheets, waiting for a slot, the calls.
        self.timings: dict[str, float] = {"sheets": 0.0, "queue": 0.0, "remote": 0.0, "calls": 0, "retries": 0,
                                          "failed_runs": 0}

    async def segment(self, video_id: str, *, duration_s: float, instruction: str | None = None,
                      fields: Sequence[str] = (), thinking: bool = False,
                      task: Optional[str] = None) -> list[Segment]:
        src = media.local_source(video_id)
        if not src:
            raise RuntimeError(f"tempora_glm needs the video on this host ({video_id})")
        info = await asyncio.to_thread(sheets.probe, src)
        # Windows cover the picture, which can end before the container does.
        picture = sheets.picture_seconds(info)
        wins = self.windower.windows(min(float(duration_s), picture) if picture > 0 else float(duration_s))
        md_fields = ("description",) if self.describe else ()
        # One source frame is 1/rate s; the runs are 0.1 s apart, as evaluated.
        step = max(1, round(info["rate"] / 10))

        async def window(ws: float, we: float) -> list[Segment]:
            whole = len(wins) == 1
            try:
                built = await self._build(src, info, None if whole else ws, None if whole else we,
                                          [k * step for k in range(self.votes)], task, md_fields)
            except sheets.NoFrames:
                return []                                      # a stretch with no frames has nothing to segment
            results = await asyncio.gather(*(self._call(content, offset) for content, offset in built),
                                           return_exceptions=True)
            for r in results:
                if isinstance(r, BaseException) and not isinstance(r, Exception):
                    raise r                                    # cancelled: not a failed run
            answered = [r for r in results if not isinstance(r, Exception)]
            if not answered:
                raise results[0]
            failed = len(results) - len(answered)
            if failed:
                # A vote needs every run: two answers can only agree or not, which drops real
                # cuts. One answer on its own is an ordinary single run.
                self.timings["failed_runs"] += failed
                log.warning("tempora_glm: %d of %d runs failed for %s at %.0f s (%s); using one answer unvoted",
                            failed, len(results), video_id, ws, next(r for r in results if isinstance(r, Exception)))
                chunks, offset = answered[0]
            else:
                offset = answered[0][1]
                chunks = sheets.vote([c for c, _ in answered]) if self.votes > 1 else answered[0][0]
            return [self._seg(c, offset) for c in chunks]

        per_window = await asyncio.gather(*(window(ws, we) for ws, we in wins))
        out = stitch(wins, list(per_window))
        if out and 0 < float(duration_s) - out[-1].end <= TAIL_S:
            out[-1].end = float(duration_s)
        return out

    @staticmethod
    def _seg(c: dict, offset: float) -> Segment:
        label = str(c.get("label") or "").strip() or None
        caption = str(c.get("description") or "").strip() or None
        return Segment(start=float(c["start"]) + offset, end=float(c["end"]) + offset, label=label, caption=caption)

    async def _build(self, src: str, info: dict[str, Any], start: Optional[float], end: Optional[float],
                     shifts: Sequence[int], task: Optional[str],
                     fields: Sequence[str]) -> list[tuple[list[dict], float]]:
        """The request for each run of one window, from one decode. Sheets are built before a
        request slot is taken, so a slot is held only while the model answers."""
        async with _decode_sem(self.decode_concurrency):
            ts = time.monotonic()
            try:
                return await asyncio.to_thread(sheets.request_contents, src, info, start=start, end=end,
                                               shifts=shifts, task=task, fields=fields,
                                               report_return=self.report_return)
            finally:
                self.timings["sheets"] += time.monotonic() - ts

    async def _call(self, content: list[dict], offset: float) -> tuple[list[dict], float]:
        """-> (the chunks for one request, the seconds into the video its clock starts at)."""
        tq = time.monotonic()
        async with _sem(self.concurrency):
            self.timings["queue"] += time.monotonic() - tq
            tr = time.monotonic()
            try:
                return await self._ask(content), offset
            finally:
                self.timings["remote"] += time.monotonic() - tr

    async def _ask(self, content: list[dict]) -> list[dict]:
        """The chunks for one request (none when the model found nothing to segment).
        Retries transport errors, busy statuses and answers that are not the JSON asked
        for: that is rare, and a second call fixes it. An answer that ran out of tokens
        would run out again, so its complete chunks are kept instead."""
        body = {"model": self.model, "messages": [{"role": "user", "content": content}],
                "max_tokens": 4096 if self.describe else 2048, "temperature": 0}
        delay, last = 2.0, "no answer"
        for attempt in range(1, self.attempts + 1):
            self.timings["calls"] += 1
            if attempt > 1:
                self.timings["retries"] += 1
            try:
                answer, finish = await self._post(body)
            except _Busy as exc:
                last = str(exc)
                if attempt < self.attempts:
                    await asyncio.sleep(delay); delay *= 2
                continue
            cut_off = finish == "length"
            chunks = sheets.parse_chunks(answer, cut_off=cut_off)
            if chunks is not None:
                if cut_off:
                    log.warning("tempora_glm: the answer ran out of tokens; kept its %d complete chunks", len(chunks))
                return chunks
            last = ("the answer ran out of tokens before one chunk was complete" if cut_off else
                    f"the answer was not the JSON asked for: {answer[:120]!r}")
            log.warning("tempora_glm: %s (attempt %d of %d)", last, attempt, self.attempts)
            if cut_off:
                break
        raise RuntimeError(f"tempora_glm gave no usable answer: {last}")

    async def _post(self, body: dict) -> tuple[str, Optional[str]]:
        """One chat call -> (the answer text, why it stopped). ``_Busy`` for what is worth another try."""
        from ambient.llm import _record_usage
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout_s)) as s:
                async with s.post(f"{self.base_url}/chat/completions", json=body,
                                  headers={"Authorization": f"Bearer {self.api_key}"}) as r:
                    if r.status != 200:
                        text = (await r.text())[:300]
                        if _worth_retrying(r.status, text):
                            raise _Busy(f"{r.status}: {text}")
                        raise RuntimeError(f"tempora_glm call failed ({r.status}): {text}")
                    data = await r.json()
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, asyncio.TimeoutError) as exc:
            raise _Busy(type(exc).__name__) from exc
        _record_usage(self.model, data.get("usage"))
        choice = (data.get("choices") or [{}])[0]
        return ((choice.get("message") or {}).get("content")) or "", choice.get("finish_reason")
