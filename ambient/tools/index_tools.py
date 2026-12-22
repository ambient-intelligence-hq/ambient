"""Agent tools over the video index, for sessions scoped to a collection or to
several videos (``read_layer`` is offered to single-video sessions too). They
are async and run on the server's event loop (the dispatcher awaits them
inline, see ``INLINE``), and get the session's scope (``collection_id`` /
``scope_video_ids``) injected by the dispatcher; a single-video session's own
video id is forced onto every call."""
from __future__ import annotations

from collections import Counter
from typing import Any, Optional

from pydantic import BaseModel, Field

from ambient.index import layers
from ambient.index.runtime import get_index, get_search
from ambient.index.types import SearchQuery

# Rows one read_layer call returns; past it the agent is told to narrow the window.
MAX_LAYER_ROWS = 200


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


class ReadLayerTool(BaseModel):
    video_id: str = Field(description="The video whose layers to read.")
    layer: Optional[str] = Field(
        default=None, description="The layer to read, e.g. index/segments (the index's segments and captions), "
                                  "index/spans, index/summary, or a dataset or job layer. Leave it out to list "
                                  "the video's layers.")
    start_time: Optional[float] = Field(default=None, description="Optional start of a time range (seconds).")
    end_time: Optional[float] = Field(default=None, description="Optional end of a time range (seconds).")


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


async def _in_scope(video_id: str, collection_id: Optional[str], scope_video_ids: Optional[list[str]]) -> None:
    """Raise unless the session may read this video: one of its videos, or a
    video of its collection."""
    if scope_video_ids is not None:
        if video_id not in scope_video_ids:
            raise ValueError(f"video {video_id!r} is not in this session")
        return
    if not collection_id:
        return          # a single-video session: the dispatcher forces its own video id
    index = get_index()
    segs = await index.list_segments(video_id, level=2) or await index.list_segments(video_id)
    owner = segs[0].collection_id if segs else None
    if owner is None:
        rows = await index.list_annotations(video_id, limit=1)
        owner = rows[0].get("collection_id") if rows else None
    if owner != collection_id:
        raise ValueError(f"video {video_id!r} is not in this session's collection")


def _fmt(v: object) -> str:
    return f"{v:g}" if isinstance(v, float) else str(v)


async def read_layer(video_id: str, layer: Optional[str] = None, start_time: Optional[float] = None,
                     end_time: Optional[float] = None, collection_id: Optional[str] = None,
                     scope_video_ids: Optional[list[str]] = None) -> str:
    video_id = video_id.split("@", 1)[0].strip()
    await _in_scope(video_id, collection_id, scope_video_ids)
    index = get_index()
    if not layer:
        found = await layers.list_layers(index, video_id)
        meta = await layers.video_metadata(index, video_id)
        if not found and not meta:
            return f"{video_id} has no layers yet (it may not be indexed)."
        lines = []
        if meta:
            lines.append(f"Metadata of {video_id}: " + ", ".join(f"{k}={_fmt(v)}" for k, v in meta.items()))
        lines.append(f"Layers on {video_id} (read one with layer=<name>):")
        for x in found:
            about = f"  ({x['about']})" if x.get("about") else ""
            fields = ", ".join(x["fields"]) or "text only"
            lines.append(f"- {x['layer']}  {x['rows']} rows  fields: {fields}{about}")
        return "\n".join(lines)
    try:
        rows = await layers.read_layer(index, video_id, layer, start=start_time, end=end_time,
                                       limit=MAX_LAYER_ROWS + 1)
    except layers.LayerError as exc:
        return str(exc)
    if not rows:
        where = "" if start_time is None and end_time is None else " in that time range"
        return f"No rows in {layer} for {video_id}{where}. Call read_layer without a layer to list its layers."
    more = len(rows) > MAX_LAYER_ROWS
    rows = rows[:MAX_LAYER_ROWS]
    lines = [f"{layer} on {video_id}: {len(rows)}{'+' if more else ''} rows, in time order."]
    for r in rows:
        if r["start"] is None:
            at = f"{video_id} (whole video)"
        elif r["end"] in (None, r["start"]):
            at = f"{video_id}@{r['start']:.1f}"
        else:
            at = f"{video_id}@{r['start']:.1f}-{r['end']:.1f}"
        fields = " ".join(f"{k}={_fmt(v)}" for k, v in r["data"].items() if k != "transcript")
        text = r["text"] or ""
        line = f"{at}  {text}" + (f" | {fields}" if fields else "")
        if r["data"].get("transcript"):
            line += f" | speech: {str(r['data']['transcript'])[:300]}"
        lines.append(line)
    if more:
        lines.append(f"More rows than {MAX_LAYER_ROWS}: read a narrower time range (start_time / end_time).")
    return "\n".join(lines)


async def get_segments(video_id: str, start_time: Optional[float] = None, end_time: Optional[float] = None,
                       collection_id: Optional[str] = None, scope_video_ids: Optional[list[str]] = None) -> str:
    """The index's three layers of one video, in the format this tool has always had
    (it is read_layer over index/segments, index/spans and index/summary)."""
    video_id = video_id.split("@", 1)[0]
    await _in_scope(video_id, collection_id, scope_video_ids)
    out = []
    kinds = {"index/segments": "segment", "index/spans": "span", "index/summary": "video summary"}
    for name, kind in kinds.items():
        for r in await layers.read_layer(get_index(), video_id, name, start=start_time, end=end_time):
            text = f"{r['data'].get('label') or ''}: {r['text'] or ''}".strip(": ")
            if r["data"].get("transcript"):
                text += f" | speech: {str(r['data']['transcript'])[:300]}"
            out.append(f"[{kind}] {video_id}@{r['start']:.1f}-{r['end']:.1f}  {text}")
    if not out:
        return f"No indexed segments for {video_id}."
    return "\n".join(out)


INLINE = {"search_moments", "list_videos", "get_segments", "read_layer"}

INDEX_TOOL_REGISTRY = {"search_moments": search_moments, "list_videos": list_videos, "get_segments": get_segments,
                       "read_layer": read_layer}
# Offered to single-video sessions too (job agent steps): scoped to that video.
SINGLE_VIDEO_TOOLS = {"read_layer"}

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
        "name": "read_layer",
        "description": "Read a video's layers: timelines stored for it, as rows with a time span, text and "
                       "fields. index/segments is this index's own segments (label, caption), index/spans "
                       "and index/summary its summaries; other layers are a dataset's labels or a job's "
                       "results. Leave out layer to list them. Rows come from models and datasets and can "
                       "be wrong: check a row with focus_clip / grab_frames on its moment before relying "
                       "on it.",
        "parameters": ReadLayerTool.model_json_schema()}},
    {"type": "function", "function": {
        "name": "get_segments",
        "description": "List the indexed segments of one video in order (time span, label, caption, "
                       "speech), plus span and whole-video summaries. A quick overview before inspecting.",
        "parameters": GetSegmentsTool.model_json_schema()}},
]

READ_LAYER_TOOL = next(t for t in INDEX_TOOLS if t["function"]["name"] == "read_layer")
