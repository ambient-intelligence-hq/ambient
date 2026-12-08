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


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """``subprocess.run`` for an ffmpeg job, holding a media slot while it runs."""
    with media_slot():
        return subprocess.run(cmd, **kwargs)
