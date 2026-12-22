"""A video's layers, read one way: the annotation layers stored for it (a
dataset's own labels, a job's published results) and the index's own output,
shown as read-only layers under ``index/``.

  index/segments   the segmenter's segments (level 0): label, caption, and the
                   segmenter's other fields
  index/spans      groups of segments with a summary caption (level 1)
  index/summary    the whole-video summary (level 2)

Every layer reads as rows ``{id, start, end, text, data}``, the shape annotation
rows already have, so a manifest's source, its reads and filters, and the
agent's ``read_layer`` tool treat the index like any other layer. Nothing is
copied: the ``index/`` layers are built from the segments at read time, so
they follow a re-index. No stored layer may be named ``index/...``.
"""
from __future__ import annotations

from typing import Any, Optional

INDEX_PREFIX = "index/"
INDEX_LAYERS: dict[str, int] = {"index/segments": 0, "index/spans": 1, "index/summary": 2}
_ABOUT = {
    "index/segments": "the index's segments: label, caption and the segmenter's other fields",
    "index/spans": "the index's spans: groups of segments with a summary caption",
    "index/summary": "the index's summary of the whole video",
}
# Bookkeeping the pipeline keeps on a segment, not something it says about the video.
_PRIVATE_EXTRA = {"caption_error", "parent", "part"}
MAX_TEXT = 2000


class LayerError(ValueError):
    pass


def is_index_layer(layer: Optional[str]) -> bool:
    return bool(layer) and str(layer).startswith(INDEX_PREFIX)


def check_writable(layer: str) -> str:
    """For anything that writes a layer: the index/ names are the index's own."""
    if is_index_layer(layer):
        raise LayerError(f"{layer!r}: layers named {INDEX_PREFIX}... are the index's own output and are read-only")
    return layer


def _scalar(v: Any) -> bool:
    return isinstance(v, (str, int, float, bool)) and v != ""


def _segment_row(s: Any) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if s.label:
        data["label"] = s.label
    for k, v in (s.extra or {}).items():
        if k in _PRIVATE_EXTRA or k.startswith("_") or not _scalar(v):
            continue
        data[k] = v[:MAX_TEXT] if isinstance(v, str) else v
    if s.transcript:
        data["transcript"] = s.transcript[:MAX_TEXT]
    return {"id": s.id, "start": float(s.start), "end": float(s.end),
            "text": (s.caption or "")[:MAX_TEXT], "data": data}


async def video_metadata(index: Any, video_id: str) -> dict[str, Any]:
    """The video's metadata as the index keeps it (written with its segments
    from the file record): scalar fields, without the source path."""
    segs = await index.list_segments(video_id, level=2) or await index.list_segments(video_id)
    meta = dict(segs[0].meta or {}) if segs else {}
    return {k: v for k, v in meta.items() if k != "path" and _scalar(v)}


async def list_layers(index: Any, video_id: str) -> list[dict[str, Any]]:
    """The layers a video has: name, rows, fields and, for the index's own,
    what they are. Index layers first, then stored ones by name."""
    out: list[dict[str, Any]] = []
    segs = await index.list_segments(video_id)
    for name, level in INDEX_LAYERS.items():
        rows = [_segment_row(s) for s in segs if s.level == level]
        if not rows:
            continue
        fields = sorted({k for r in rows for k in r["data"]})
        out.append({"layer": name, "rows": len(rows), "fields": fields, "read_only": True,
                    "about": _ABOUT[name]})
    for layer in await index.annotation_layers(video_id=video_id):
        sample = await index.sample_annotations(layer["layer"], video_id=video_id, limit=25)
        fields = sorted({k for a in sample for k in (a.get("data") or {})})
        out.append({"layer": layer["layer"], "rows": layer.get("annotations") or 0, "fields": fields,
                    "read_only": False})
    return out


async def read_layer(index: Any, video_id: str, layer: str, *, start: Optional[float] = None,
                     end: Optional[float] = None, limit: int = 100000) -> list[dict[str, Any]]:
    """One layer of one video as rows ``{id, start, end, text, data}`` in time
    order, optionally only those overlapping ``start``-``end`` seconds."""
    if is_index_layer(layer):
        if layer not in INDEX_LAYERS:
            raise LayerError(f"no index layer {layer!r}: there are {', '.join(INDEX_LAYERS)}")
        segs = await index.list_segments(video_id, level=INDEX_LAYERS[layer], start=start, end=end)
        rows = [_segment_row(s) for s in segs]
        rows.sort(key=lambda r: (r["start"], r["end"]))
        return rows[:max(0, int(limit))]
    rows = await index.list_annotations(video_id, layer=layer, start=start, end=end, limit=limit)
    return [{"id": a.get("id"), "start": a.get("start"), "end": a.get("end"), "text": a.get("text") or "",
             "data": dict(a.get("data") or {})} for a in rows]
