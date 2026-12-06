"""Agent tools over the video index, for sessions scoped to a collection or to
several videos. They are async and run on the server's event loop (the
dispatcher awaits them inline, see ``INLINE``), and get the session's scope
(``collection_id`` / ``scope_video_ids``) injected by the dispatcher."""
from __future__ import annotations

from collections import Counter
from typing import Any, Optional

from pydantic import BaseModel, Field

from ambient.index.runtime import get_index, get_search
from ambient.index.types import SearchQuery


class SearchMomentsTool(BaseModel):
    query: str = Field(description="What to look for, in plain words (actions, objects, speech, on-screen text).")
    video_ids: Optional[list[str]] = Field(default=None, description="Optional: only search these videos.")
    filter: Optional[dict[str, Any]] = Field(
        default=None, description="Optional exact-match filter on video metadata, e.g. {\"task\": \"Roll bandage\"}.")
    k: int = Field(default=10, description="How many moments to return (max 50).")
    group_by: Optional[str] = Field(
        default=None, description="Optional metadata key (e.g. \"episode_index\") to fold views of the same "
                                  "event (several cameras) into one result; the others are listed as 'also'.")


class ListVideosTool(BaseModel):
    filter: Optional[dict[str, Any]] = Field(
        default=None, description="Optional exact-match filter on video metadata.")


class GetSegmentsTool(BaseModel):
    video_id: str = Field(description="The video to list indexed segments for.")
    start_time: Optional[float] = Field(default=None, description="Optional start of a time range (seconds).")
    end_time: Optional[float] = Field(default=None, description="Optional end of a time range (seconds).")


def _scope_ids(video_ids: Optional[list[str]], scope_video_ids: Optional[list[str]]) -> Optional[list[str]]:
    if scope_video_ids and video_ids:
        allowed = set(scope_video_ids)
        return [v for v in video_ids if v in allowed] or list(scope_video_ids)
    return video_ids or scope_video_ids


def _match(meta: dict, flt: Optional[dict]) -> bool:
    return all(str(meta.get(k)) == str(v) for k, v in (flt or {}).items())


async def search_moments(query: str, video_ids: Optional[list[str]] = None, filter: Optional[dict] = None,
                         k: int = 10, group_by: Optional[str] = None, collection_id: Optional[str] = None,
                         scope_video_ids: Optional[list[str]] = None) -> str:
    ids = _scope_ids(video_ids, scope_video_ids)
    q = SearchQuery(text=query, collection_id=collection_id if not ids else None, video_ids=ids,
                    meta_filter=filter or None, k=max(1, min(50, int(k or 10))), rerank=False,
                    group_by=(group_by,) if group_by else None)
    moments = await get_search().search(q)
    if not moments:
        return f"No moments found for {query!r}."
    lines = [f"{len(moments)} moments for {query!r} (best first). Inspect before relying on them:"]
    for i, m in enumerate(moments, 1):
        meta = ", ".join(f"{k}={v}" for k, v in (m.metadata or {}).items() if k != "path")
        also = m.why.get("also")
        lines.append(f"{i}. {m.moment_id}  [{meta}]\n   {m.label or ''}: {m.caption or ''}"
                     + (f"\n   speech: {m.transcript_snippet}" if m.transcript_snippet else "")
                     + (f"\n   same event, other views: {', '.join(also)}" if also else ""))
    return "\n".join(lines)


async def list_videos(filter: Optional[dict] = None, collection_id: Optional[str] = None,
                      scope_video_ids: Optional[list[str]] = None) -> str:
    videos = await get_index().list_videos(collection_id)
    if scope_video_ids:
        allowed = set(scope_video_ids)
        videos = [v for v in videos if v["video_id"] in allowed]
    videos = [v for v in videos if _match(v.get("metadata") or {}, filter)]
    if not videos:
        return "No indexed videos in scope."
    keys = Counter(k for v in videos for k in (v.get("metadata") or {}))
    lines = [f"{len(videos)} indexed videos. Metadata keys: {', '.join(sorted(keys))}"]
    for v in videos:
        meta = ", ".join(f"{k}={val}" for k, val in (v.get("metadata") or {}).items() if k != "path")
        lines.append(f"- {v['video_id']}  {v.get('duration_s') or 0:.1f}s  [{meta}]")
    return "\n".join(lines)


async def get_segments(video_id: str, start_time: Optional[float] = None, end_time: Optional[float] = None,
                       collection_id: Optional[str] = None, scope_video_ids: Optional[list[str]] = None) -> str:
    video_id = video_id.split("@", 1)[0]
    segs = await get_index().list_segments(video_id, start=start_time, end=end_time)
    if not segs:
        return f"No indexed segments for {video_id}."
    out = []
    for s in segs:
        kind = {0: "segment", 1: "span", 2: "video summary"}.get(s.level, str(s.level))
        text = f"{s.label or ''}: {s.caption or ''}".strip(": ")
        if s.transcript:
            text += f" | speech: {s.transcript[:300]}"
        out.append(f"[{kind}] {video_id}@{s.start:.1f}-{s.end:.1f}  {text}")
    return "\n".join(out)


INLINE = {"search_moments", "list_videos", "get_segments"}

INDEX_TOOL_REGISTRY = {"search_moments": search_moments, "list_videos": list_videos, "get_segments": get_segments}

INDEX_TOOLS = [
    {"type": "function", "function": {
        "name": "search_moments",
        "description": "Search the indexed videos in this session for moments matching a query. Returns "
                       "moment ids (<video_id>@<start>-<end>) with captions. Captions can be wrong or "
                       "incomplete: inspect promising moments with focus_clip / grab_frames before "
                       "relying on them. Use several phrasings for broad questions.",
        "parameters": SearchMomentsTool.model_json_schema()}},
    {"type": "function", "function": {
        "name": "list_videos",
        "description": "List the indexed videos in this session with their duration and metadata (for "
                       "example dataset, episode_index, camera, task). Use it for counts and to find "
                       "video ids.",
        "parameters": ListVideosTool.model_json_schema()}},
    {"type": "function", "function": {
        "name": "get_segments",
        "description": "List the indexed segments of one video in order (time span, label, caption, "
                       "speech), plus span and whole-video summaries. A quick overview before inspecting.",
        "parameters": GetSegmentsTool.model_json_schema()}},
]
