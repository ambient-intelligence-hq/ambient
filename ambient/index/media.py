"""Media access for the index, through the existing video backends.

Nothing in ``ambient/index`` shells out to ffmpeg for frames or clips directly:
an active e2b media box (``current_media_box``) wins, otherwise the host range
proxy reads the local file in ``VIDEO_FOLDER`` (or range-reads S3). Audio
extraction and scene detection are host-only helpers that need a local file.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import tempfile
from typing import Optional

from ambient import Clip, Frame
from ambient.config import settings
from ambient.tools import media_limit
from ambient.tools.video_backend import current_media_box

log = logging.getLogger(__name__)

_LOCAL_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi")


def local_source(video_id: str) -> Optional[str]:
    for ext in _LOCAL_EXTS:
        p = os.path.join(settings.video_folder, f"{video_id}{ext}")
        if os.path.exists(p) and os.path.getsize(p) > 0:
            return p
    return None


def _tools(video_id: str, max_dim: Optional[int] = None, duration: Optional[float] = None):
    box = current_media_box.get()
    if box is not None:
        from ambient.tools.sandbox_video_tools import SandboxVideoFrameTools
        return SandboxVideoFrameTools(video_id, max_dim, box=box)
    from ambient.tools.rangeproxy_video_tools import RangeProxyVideoFrameTools
    return RangeProxyVideoFrameTools(video_id, max_dim, duration=duration)


async def probe_duration(video_id: str) -> Optional[float]:
    src = local_source(video_id)
    if src:
        return await asyncio.to_thread(_ffprobe_duration, src)
    # Read the length on the host, by a range read of the stored source, whatever
    # the media backend: the sandbox tools (used while an E2B box is active, as in
    # an index job) have no length probe of their own.
    from ambient.tools.rangeproxy_video_tools import RangeProxyVideoFrameTools
    return await asyncio.to_thread(RangeProxyVideoFrameTools(video_id).probe_duration)


def _ffprobe_duration(path: str) -> Optional[float]:
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", path], capture_output=True, timeout=60)
        if r.returncode == 0:
            return float(r.stdout.decode().strip())
    except Exception:  # noqa: BLE001
        pass
    return None


async def sample_frames(video_id: str, start: float, end: float, n: int, *,
                        max_dim: int = 512, duration: Optional[float] = None) -> list[Frame]:
    """``n`` frames spread evenly over [start, end] (fewer for very short spans)."""
    span = max(0.1, end - start)
    n = max(1, int(n))
    tools = _tools(video_id, max_dim, duration)
    # Decode at >= 1 fps, then keep n evenly spaced frames. Long sparse spans use
    # the backend's seek path (cost scales with n, not the span).
    fps = max(1, int(round(min(4.0, max(1.0, n / span)))))
    frames = await asyncio.to_thread(tools.fetch_frames, fps, start, end, n)
    return list(frames or [])


async def frames_at_fps(video_id: str, start: float, end: float, fps: float, *,
                        max_dim: int = 448, max_frames: Optional[int] = None,
                        duration: Optional[float] = None) -> list[Frame]:
    n = max(1, int((end - start) * fps))
    if max_frames:
        n = min(n, max_frames)
    return await sample_frames(video_id, start, end, n, max_dim=max_dim, duration=duration)


async def fetch_clip(video_id: str, start: float, end: float, *, fps: int = 2,
                     max_dim: Optional[int] = None) -> Optional[Clip]:
    tools = _tools(video_id, max_dim)
    clips, _ = await tools.fetch_clips(start, end, fps=fps)
    return clips[0] if clips else None


async def has_audio(video_id: str) -> bool:
    src = local_source(video_id)
    if not src:
        return False
    def _probe() -> bool:
        try:
            r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                                "stream=index", "-of", "json", src], capture_output=True, timeout=60)
            return bool(json.loads(r.stdout or b"{}").get("streams"))
        except Exception:  # noqa: BLE001
            return False
    return await asyncio.to_thread(_probe)


async def extract_audio(video_id: str) -> Optional[str]:
    """Mono 16 kHz mp3 of the whole video (host only); caller deletes the file."""
    src = local_source(video_id)
    if not src:
        return None
    out = tempfile.NamedTemporaryFile(prefix=f"{video_id}_", suffix=".mp3", delete=False).name
    def _run() -> Optional[str]:
        r = media_limit.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", src, "-vn",
                             "-ac", "1", "-ar", "16000", "-b:a", "48k", out], capture_output=True)
        if r.returncode != 0 or not os.path.getsize(out):
            log.warning("audio extract failed for %s: %s", video_id, r.stderr[:200])
            return None
        return out
    return await asyncio.to_thread(_run)


async def scene_cuts(video_id: str, threshold: float = 0.3) -> list[float]:
    """Shot-change timestamps from ffmpeg's scene score (host only)."""
    src = local_source(video_id)
    if not src:
        return []
    def _run() -> list[float]:
        r = media_limit.run(["ffmpeg", "-nostdin", "-hide_banner", "-i", src, "-vf",
                             f"scale=320:-2,select='gt(scene,{threshold})',showinfo", "-an", "-f", "null", "-"],
                            capture_output=True, timeout=1800)
        cuts = []
        for line in r.stderr.decode("utf-8", "replace").splitlines():
            if "pts_time:" in line:
                try:
                    cuts.append(float(line.split("pts_time:")[1].split()[0]))
                except (IndexError, ValueError):
                    pass
        return cuts
    return await asyncio.to_thread(_run)
