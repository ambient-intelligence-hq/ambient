"""Data types shared by every part of the video index.

Times are float seconds from the start of a video. A moment id is
``"{video_id}@{start:.1f}-{end:.1f}"``; see :func:`format_moment_id`.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from ambient import Clip, Frame

__all__ = [
    "Clip", "Frame", "SourceRef", "SourceHandle", "Segment", "Word", "MMDoc",
    "EmbeddingModelInfo", "Moment", "SearchQuery", "IndexConfig", "Hit",
    "StoredSegment", "format_moment_id", "parse_moment_id", "STAGES", "STAGE_STATUSES",
    "error_text",
]

# Pipeline stages in execution order (caption and transcribe run concurrently).
STAGES = ("segment", "caption", "transcribe", "rollup", "embed")

# Values a stage takes in a file's ``index_stages``. "partial": the stage ran but
# some items failed (e.g. a few caption batches); the video is still indexed.
# "cancelled": the stage was running when another stage failed the video.
STAGE_STATUSES = ("processing", "ready", "partial", "skipped", "failed", "cancelled")


def error_text(exc: BaseException) -> str:
    """A readable error message: the exception type plus its text. Some
    exceptions (TimeoutError, CancelledError) have an empty ``str()``."""
    msg = str(exc).strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


@dataclass(frozen=True)
class SourceRef:
    uri: str
    source_type: str
    etag: Optional[str] = None
    size_bytes: Optional[int] = None
    duration_s: Optional[float] = None
    span: Optional[tuple[float, float]] = None
    meta: dict[str, Any] = field(default_factory=dict)
    filename: Optional[str] = None


@dataclass(frozen=True)
class SourceHandle:
    local_path: Optional[str] = None
    url: Optional[str] = None
    span: Optional[tuple[float, float]] = None
    # The file was downloaded for this video alone (not a user's own file, not a
    # packed file other episodes are cut from): it is moved into VIDEO_FOLDER,
    # not linked, so the video does not depend on a download cache staying put.
    owned: bool = False


@dataclass
class Segment:
    start: float
    end: float
    level: int = 0
    label: Optional[str] = None
    caption: Optional[str] = None
    transcript: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Word:
    """One spoken word with its timing. Transcriber output only;
    ``slice_transcript`` turns ``list[Word]`` into ``Segment.transcript``."""
    start: float
    end: float
    text: str
    speaker: Optional[str] = None


@dataclass(frozen=True)
class MMDoc:
    """What gets embedded: text, frames, or a clip (any combination the model takes)."""
    text: Optional[str] = None
    frames: Optional[list[Frame]] = None
    clip: Optional[Clip] = None


@dataclass(frozen=True)
class EmbeddingModelInfo:
    model: str
    dims: int
    modalities: frozenset[str]
    interleaved: bool = False
    max_tokens: int = 8192
    max_frames: Optional[int] = None
    max_video_s: Optional[float] = None
    query_prompt: Optional[str] = None
    document_prompt: Optional[str] = None

    @property
    def takes_images(self) -> bool:
        return "image" in self.modalities

    @property
    def takes_video(self) -> bool:
        return "video" in self.modalities


@dataclass
class Moment:
    moment_id: str
    video_id: str
    start: float
    end: float
    score: float
    label: Optional[str] = None
    caption: Optional[str] = None
    transcript_snippet: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)
    why: dict[str, Any] = field(default_factory=dict)
    collection_id: Optional[str] = None
    segment_ids: list[int] = field(default_factory=list)
    # Annotations that fall inside this moment (see docs/video-index-api.md).
    annotations: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("segment_ids", None)
        d["type"] = "moment"
        return d


@dataclass(frozen=True)
class SearchQuery:
    text: str
    collection_id: Optional[str] = None
    video_ids: Optional[list[str]] = None
    time_range: Optional[tuple[float, float]] = None
    meta_filter: Optional[dict[str, Any]] = None
    k: int = 10
    level: int = 0
    rerank: Optional[bool] = None
    # Collapse results that share these metadata values AND overlap in time (e.g.
    # ("episode_index",) folds the cameras of one episode into one result).
    group_by: Optional[tuple[str, ...]] = None
    # Limit the annotation signal to these layers (None = every layer).
    annotation_layers: Optional[tuple[str, ...]] = None


@dataclass(frozen=True)
class IndexConfig:
    """The indexing recipe, resolved once per ingest and stored on the file row."""
    segmenter: str = "fixed"
    segment_seconds: float = 45.0
    segment_max_seconds: Optional[float] = None
    segment_instruction: Optional[str] = None
    segment_thinking: bool = False
    segment_fields: tuple[str, ...] = ("label", "caption", "on_screen_text")
    # The one-line task a segmenter is given: off | metadata (the video's own ``task``) |
    # auto (that, else one written from a few frames). None = the segmenter's default.
    segment_task: Optional[str] = None
    # The metadata fields the task line is made of, in order ("task", "task_instructions"):
    # the first as it is, the rest after a colon. None = the video's own ``task``.
    segment_task_fields: Optional[tuple[str, ...]] = None
    # tempora_glm: answers per clip that are voted into one (1 or 3).
    segment_votes: int = 1
    # tempora_glm: ask for a robot arm's return to rest as its own segment.
    segment_return: bool = True
    transcribe: bool = True
    embedding_provider: str = "openai"
    embedding_model: str = ""
    embedding_dimensions: Optional[int] = None
    embedding_input: str = "frames"
    embedding_frames_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["segment_fields"] = list(self.segment_fields)
        d["segment_task_fields"] = list(self.segment_task_fields) if self.segment_task_fields else None
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "IndexConfig":
        known = {f for f in cls.__dataclass_fields__}
        kw = {k: v for k, v in (d or {}).items() if k in known}
        if "segment_fields" in kw and kw["segment_fields"] is not None:
            kw["segment_fields"] = tuple(kw["segment_fields"])
        if kw.get("segment_task_fields"):
            kw["segment_task_fields"] = tuple(kw["segment_task_fields"])
        elif "segment_task_fields" in kw:
            kw["segment_task_fields"] = None
        return cls(**kw)


@dataclass(frozen=True)
class Hit:
    segment_id: int
    rank: int
    score: float


@dataclass
class StoredSegment:
    id: int
    video_id: str
    collection_id: Optional[str]
    level: int
    start: float
    end: float
    label: Optional[str]
    caption: Optional[str]
    transcript: Optional[str]
    meta: dict[str, Any]
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_MOMENT_RE = re.compile(r"^(?P<vid>.+)@(?P<s>-?\d+(?:\.\d+)?)-(?P<e>-?\d+(?:\.\d+)?)$")


def format_moment_id(video_id: str, start: float, end: float) -> str:
    return f"{video_id}@{start:.1f}-{end:.1f}"


def parse_moment_id(moment_id: str) -> tuple[str, float, float]:
    m = _MOMENT_RE.match((moment_id or "").strip())
    if not m:
        raise ValueError(f"not a moment id: {moment_id!r} (expected '<video_id>@<start>-<end>')")
    start, end = float(m.group("s")), float(m.group("e"))
    if end < start:
        raise ValueError(f"moment id end before start: {moment_id!r}")
    return m.group("vid"), start, end
