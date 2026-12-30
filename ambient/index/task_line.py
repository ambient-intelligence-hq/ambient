"""A one-line task for a video, for segmenters that take one.

Tempora was trained with an optional ``Task:`` line ("Put the cups in the
sink"). A video that comes with no task in its metadata can get one written
from a handful of frames by the caption model. On household video this was
worth about three points of correctly named segments; a longer description or
a list of the video's objects was not better than the one line.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from ambient.config import settings
from ambient.index import llm, media

log = logging.getLogger(__name__)

TASK_MODES = ("off", "metadata", "auto")
FRAMES, MAX_DIM, MAX_CHARS = 16, 512, 160

_SYSTEM = (
    "You get frames spread over one video, each with its time. Say what task the person or robot "
    "is doing, as one short instruction in the style \"Make the bed and fold the blanket\" or "
    "\"Water the plants on the balcony\". Name the kind of task, not every object. "
    'Reply with JSON only: {"task": "..."}'
)


def mode_for(segmenter: str, configured: Optional[str]) -> str:
    """The task mode in force: the collection's choice, else ``auto`` for the
    segmenter evaluated with it and ``metadata`` (the old behaviour) for the rest."""
    if configured in TASK_MODES:
        return configured
    return "auto" if (segmenter or "").lower() == "tempora_glm" else "metadata"


def clean(task: object) -> Optional[str]:
    """A written task as one short line. Not for a video's own task, which is sent as it is."""
    text = " ".join(str(task or "").split())
    return text[:MAX_CHARS].rstrip() or None


async def write_task(video_id: str, duration_s: float) -> Optional[str]:
    """One line from ``FRAMES`` frames, or None when it could not be written (the
    video is then segmented without a task)."""
    try:
        frames = await media.sample_frames(video_id, 0.0, float(duration_s), FRAMES, max_dim=MAX_DIM,
                                           duration=duration_s)
        if not frames:
            return None
        data = await llm.chat_json(system=_SYSTEM, content=llm.frame_parts(frames), model=settings.caption_model,
                                   base_url=settings.caption_base_url, api_key=settings.caption_api_key,
                                   max_tokens=2000)
        return clean(data.get("task") if isinstance(data, dict) else None)
    except Exception as exc:  # noqa: BLE001 - the task is a help, not a requirement
        log.warning("could not write a task line for %s: %s", video_id, exc)
        return None


async def resolve(video_id: str, duration_s: float, *, segmenter: str, configured: Optional[str],
                  metadata_task: Any) -> tuple[Any, str]:
    """-> (the task to send or None, where it came from: metadata | written | none)."""
    mode = mode_for(segmenter, configured)
    if mode == "off":
        return None, "none"
    if metadata_task and str(metadata_task).strip():
        return metadata_task, "metadata"      # the video's own task, unchanged
    if mode == "auto":
        written = await write_task(video_id, duration_s)
        if written:
            return written, "written"
    return None, "none"
