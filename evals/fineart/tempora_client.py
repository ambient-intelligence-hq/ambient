"""Minimal client for the Tempora-1 Modal endpoint (video-chunker app).

Protocol (see video-chunker/app/modal_app.py): POST /chunk_async with the video
as base64 plus instruction / task / metadata_fields, then poll GET /job/<id>.
The endpoint samples 3 fps up to 540 frames, so a clip longer than 3 minutes is
sampled more sparsely; `chunk_windows` cuts long videos into 3-minute windows
and stitches the results instead.

Config, read from the environment or from video-chunker/.env:
    TEMPORA_URL    (or VC_MODAL_URL)
    TEMPORA_TOKEN  (or VC_MODAL_API_TOKEN)
"""
from __future__ import annotations

import base64
import os
import subprocess
import tempfile
import time
from pathlib import Path

import httpx

WINDOW_S = 180.0
OVERLAP_S = 20.0


def _dotenv(path: Path) -> dict[str, str]:
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _config() -> tuple[str, str]:
    env = _dotenv(Path(__file__).resolve().parents[3] / "video-chunker" / ".env")
    url = os.environ.get("TEMPORA_URL") or os.environ.get("VC_MODAL_URL") or env.get("VC_MODAL_URL")
    tok = os.environ.get("TEMPORA_TOKEN") or os.environ.get("VC_MODAL_API_TOKEN") or env.get("VC_MODAL_API_TOKEN")
    if not url or not tok:
        raise RuntimeError("set TEMPORA_URL and TEMPORA_TOKEN")
    return url.rstrip("/"), tok


def duration(path: str) -> float:
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                       capture_output=True, text=True, check=True)
    return float(p.stdout.strip())


class TemporaClient:
    def __init__(self, timeout_s: float = 1200.0):
        self.url, tok = _config()
        self.http = httpx.Client(headers={"Authorization": f"Bearer {tok}"}, timeout=120.0)
        self.timeout_s = timeout_s

    def chunk(self, path: str, instruction: str, task: str = "", fields: list[str] | None = None) -> dict:
        """One call. Returns the endpoint's result: {"chunks": [...], "raw", "stats", ...}."""
        body = {"video_b64": base64.b64encode(Path(path).read_bytes()).decode(), "filename": Path(path).name,
                "instruction": instruction, "task": task, "metadata_fields": fields or []}
        jid = self.http.post(f"{self.url}/chunk_async", json=body).raise_for_status().json()["job"]
        t0 = time.time()
        while time.time() - t0 < self.timeout_s:
            j = self.http.get(f"{self.url}/job/{jid}").raise_for_status().json()
            if j.get("state") == "done":
                return j["result"]
            if j.get("state") == "error":
                raise RuntimeError(f"tempora job {jid} failed: {j.get('error')}")
            time.sleep(3)
        raise TimeoutError(f"tempora job {jid} did not finish in {self.timeout_s:.0f} s")

    def chunk_windows(self, path: str, instruction: str, task: str = "", fields: list[str] | None = None) -> dict:
        """Whole video, cut into <= 3 min windows with overlap; chunks are in video time."""
        dur = duration(path)
        if dur <= WINDOW_S + 1:
            res = self.chunk(path, instruction, task, fields)
            return {"chunks": res["chunks"], "calls": [res["stats"]]}
        chunks, calls, start = [], [], 0.0
        with tempfile.TemporaryDirectory() as tmp:
            while start < dur - 1:
                end = min(dur, start + WINDOW_S)
                clip = os.path.join(tmp, f"w{int(start)}.mp4")
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.3f}", "-i", path, "-t", f"{end - start:.3f}",
                                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-an", clip], check=True)
                res = self.chunk(clip, instruction, task, fields)
                calls.append(res["stats"])
                # keep a chunk from this window only if its midpoint is in the window's own share
                lo = start if start == 0 else start + OVERLAP_S / 2
                hi = end if end >= dur else end - OVERLAP_S / 2
                for c in res["chunks"]:
                    c = {**c, "start": float(c["start"]) + start, "end": float(c["end"]) + start}
                    if lo <= (c["start"] + c["end"]) / 2 < hi:
                        chunks.append(c)
                if end >= dur:
                    break
                start = end - OVERLAP_S
        return {"chunks": sorted(chunks, key=lambda c: c["start"]), "calls": calls}
