"""A cap on how many ffmpeg jobs one engine process runs at once.

Every clip cut, frame grab and audio extract is its own ffmpeg process. With
many sessions and imports at once they would otherwise pile up without bound
and starve the server. ``MAX_CONCURRENT_MEDIA_JOBS`` (0 = no limit) is per
worker process; jobs past it wait their turn. Tools run in worker threads, so
this is a thread semaphore.
"""
from __future__ import annotations

import contextlib
import subprocess
import threading
from typing import Iterator, Optional

from ambient.config import settings

_lock = threading.Lock()
_sem: Optional[threading.BoundedSemaphore] = None
_sem_size = -1


def _semaphore() -> Optional[threading.BoundedSemaphore]:
    global _sem, _sem_size
    size = max(0, int(settings.max_concurrent_media_jobs or 0))
    with _lock:
        if size != _sem_size:      # first use, or the setting changed (tests)
            _sem = threading.BoundedSemaphore(size) if size else None
            _sem_size = size
        return _sem


@contextlib.contextmanager
def media_slot() -> Iterator[None]:
    sem = _semaphore()
    if sem is None:
        yield
        return
    with sem:
        yield


def with_thread_cap(cmd: list[str]) -> list[str]:
    """The ffmpeg command with its decoder, filter and encoder threads capped.

    Left alone, ffmpeg starts one thread per CPU it can see for each of those.
    In a container that is the host's CPU count, not the container's share, so
    a few jobs at once can ask for hundreds of threads and fail to start
    ("Cannot allocate memory", "ff_frame_thread_encoder_init failed").
    ``FFMPEG_THREADS`` (0 = leave ffmpeg's default) is the cap. A command that
    already sets ``-threads`` is returned unchanged.
    """
    cap = max(0, int(settings.ffmpeg_threads or 0))
    if not cap or not cmd or cmd[0] != "ffmpeg" or "-i" not in cmd or "-threads" in cmd:
        return cmd
    n = str(cap)
    out: list[str] = [cmd[0], "-filter_threads", n]
    for arg in cmd[1:-1]:
        if arg == "-i":                # before each input: its decoder
            out += ["-threads", n]
        out.append(arg)
    return [*out, "-threads", n, cmd[-1]]   # before the output: its encoder


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """``subprocess.run`` for an ffmpeg job, holding a media slot while it runs."""
    with media_slot():
        return subprocess.run(with_thread_cap(cmd), **kwargs)
