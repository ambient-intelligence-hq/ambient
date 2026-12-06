"""Tempora-1 served on Modal by the video-chunker app (not OpenAI-compatible).

Protocol: ``POST {base}/chunk_async {video_b64, filename, instruction, task,
metadata_fields}`` -> ``{job}``; poll ``GET {base}/job/<id>`` until
``state == "done"``; result ``{chunks: [{start, end, label, metadata: {...}}], stats}``.
The endpoint samples 3 fps up to 540 frames, so videos longer than the window
are cut into 3-minute windows with 20 s overlap and stitched.

Config: SEGMENTER=tempora_modal, SEGMENTER_BASE_URL=<modal url>,
SEGMENTER_API_KEY=<bearer token>.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import subprocess
import tempfile
import time
from typing import Any, ClassVar, Optional, Sequence

import aiohttp

from ambient.index import media
from ambient.index.segmenters.vlm import VLMSegmenter, stitch
from ambient.index.types import Segment

log = logging.getLogger(__name__)

# The deployment serves at most 4 concurrent requests; share one limit per process.
_SEM: Optional[asyncio.Semaphore] = None


def _sem(n: int) -> asyncio.Semaphore:
    global _SEM
    if _SEM is None:
        _SEM = asyncio.Semaphore(max(1, n))
    return _SEM


class TemporaModalSegmenter:
    name: ClassVar[str] = "tempora_modal"

    def __init__(self, *, base_url: str, api_key: Optional[str], window_s: float = 180.0,
                 overlap_s: float = 20.0, concurrency: int = 4, timeout_s: float = 1200.0) -> None:
        if not base_url:
            raise ValueError("SEGMENTER=tempora_modal needs SEGMENTER_BASE_URL (the Modal endpoint)")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or ""
        self.windower = VLMSegmenter(window_s=window_s, overlap_s=overlap_s)
        self.concurrency = concurrency
        self.timeout_s = timeout_s
        self.provides_captions = True
        # Where segment() spent its time: waiting for a free endpoint slot vs the
        # remote job (upload + cold start + inference + polling), plus window cuts.
        self.timings: dict[str, float] = {"queue": 0.0, "remote": 0.0, "cut": 0.0, "calls": 0}

    async def segment(self, video_id: str, *, duration_s: float, instruction: str | None = None,
                      fields: Sequence[str] = (), thinking: bool = False,
                      task: Optional[str] = None) -> list[Segment]:
        src = media.local_source(video_id)
        if not src:
            raise RuntimeError(f"tempora_modal needs the video on this host ({video_id})")
        wins = self.windower.windows(float(duration_s))
        md_fields = [f for f in fields if f not in ("label",)]
        per_window: list[list[Segment]] = []
        with tempfile.TemporaryDirectory() as tmp:
            for ws, we in wins:
                tc = time.monotonic()
                path = src if len(wins) == 1 else await asyncio.to_thread(self._cut, src, ws, we, tmp)
                self.timings["cut"] += time.monotonic() - tc
                chunks = await self._chunk(path, instruction or "", task or "", md_fields)
                offset = 0.0 if len(wins) == 1 else ws
                per_window.append([self._seg(c, offset) for c in chunks])
        return stitch(wins, per_window)

    @staticmethod
    def _seg(c: dict, offset: float) -> Segment:
        md = dict(c.get("metadata") or {})
        caption = md.pop("caption", None)
        return Segment(start=float(c["start"]) + offset, end=float(c["end"]) + offset,
                       label=(str(c.get("label")).strip() or None) if c.get("label") else None,
                       caption=(str(caption).strip() or None) if caption else None, extra=md)

    @staticmethod
    def _cut(src: str, start: float, end: float, tmp: str) -> str:
        out = os.path.join(tmp, f"w{int(start)}.mp4")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{start:.3f}", "-i", src,
                        "-t", f"{end - start:.3f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                        "-an", out], check=True)
        return out

    async def _chunk(self, path: str, instruction: str, task: str, fields: list[str]) -> list[dict[str, Any]]:
        with open(path, "rb") as fh:
            body = {"video_b64": base64.b64encode(fh.read()).decode(), "filename": os.path.basename(path),
                    "instruction": instruction, "task": task, "metadata_fields": fields}
        headers = {"Authorization": f"Bearer {self.api_key}"}
        tq = time.monotonic()
        async with _sem(self.concurrency):
            self.timings["queue"] += time.monotonic() - tq
            self.timings["calls"] += 1
            tr = time.monotonic()
            try:
                return await self._run_job(body, headers)
            finally:
                self.timings["remote"] += time.monotonic() - tr

    async def _run_job(self, body: dict, headers: dict) -> list[dict[str, Any]]:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as s:
            async with s.post(f"{self.base_url}/chunk_async", json=body, headers=headers) as r:
                if r.status != 200:
                    raise RuntimeError(f"tempora chunk_async failed ({r.status}): {(await r.text())[:300]}")
                job = (await r.json())["job"]
            t0 = time.monotonic()
            while time.monotonic() - t0 < self.timeout_s:
                async with s.get(f"{self.base_url}/job/{job}", headers=headers) as r:
                    if r.status != 200:
                        raise RuntimeError(f"tempora job poll failed ({r.status}): {(await r.text())[:300]}")
                    j = await r.json()
                if j.get("state") == "done":
                    return list((j.get("result") or {}).get("chunks") or [])
                if j.get("state") == "error":
                    raise RuntimeError(f"tempora job {job} failed: {j.get('error')}")
                await asyncio.sleep(3)
        raise TimeoutError(f"tempora job {job} did not finish in {self.timeout_s:.0f}s")
