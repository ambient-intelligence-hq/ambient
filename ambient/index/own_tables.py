"""Ambient's own output as Parquet files, and the card that describes them.

``segments.parquet`` holds what the index wrote (segments, spans and the
summary, with their labels and captions) and ``annotations.parquet`` every
annotation layer. With ``videos.parquet`` they are the set a caller queries by
signed link, and the same files make a Hugging Face dataset when pushed to a
repo: ``card`` writes its README.

These files are written from the live index, not from the collection's DuckDB
file, so the engine's own SQL (a job's table source) never reads a copy of a
layer that may be behind.
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional, Sequence

SEGMENT_COLUMNS = (("video_id", "VARCHAR"), ("layer", "VARCHAR"), ("start_s", "DOUBLE"), ("end_s", "DOUBLE"),
                   ("label", "VARCHAR"), ("caption", "VARCHAR"), ("transcript", "VARCHAR"),
                   ("on_screen_text", "VARCHAR"))
ANNOTATION_COLUMNS = (("video_id", "VARCHAR"), ("layer", "VARCHAR"), ("start_s", "DOUBLE"), ("end_s", "DOUBLE"),
                      ("text", "VARCHAR"), ("data", "VARCHAR"), ("source", "VARCHAR"), ("created_at", "VARCHAR"))
NOTES = {
    "segments": ("What the index wrote for each video. layer says which: index/segments (one row per segment, "
                 "with its label and caption), index/spans (groups of segments) or index/summary (the whole "
                 "video). Times are seconds into the video. Join videos on video_id."),
    "annotations": ("Every annotation layer: a dataset's own labels and what jobs published. layer names it; "
                    "a row with no start is about the whole video, one with no end is a point in time. data "
                    "is the row's fields as JSON text. Join videos on video_id."),
}


def segment_row(seg: Any, layer: str) -> dict[str, Any]:
    extra = getattr(seg, "extra", None) or {}
    text = extra.get("on_screen_text")
    return {"video_id": seg.video_id, "layer": layer, "start_s": float(seg.start), "end_s": float(seg.end),
            "label": seg.label or None, "caption": seg.caption or None, "transcript": seg.transcript or None,
            "on_screen_text": str(text) if text else None}


def annotation_row(a: dict[str, Any]) -> dict[str, Any]:
    start, end = a.get("start"), a.get("end")
    return {"video_id": a.get("video_id"), "layer": a.get("layer"),
            "start_s": None if start is None else float(start), "end_s": None if end is None else float(end),
            "text": a.get("text") or None,
            "data": json.dumps(a.get("data") or {}, ensure_ascii=False, sort_keys=True),
            "source": json.dumps(a.get("source") or {}, ensure_ascii=False, sort_keys=True),
            "created_at": a.get("created_at")}


def write(out_dir: str, table: str, rows: Sequence[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Write ``<out_dir>/<table>.parquet`` and return its entry for the build's
    file list, or None when there are no rows (no empty file). Blocking."""
    if not rows:
        return None
    import pyarrow as pa
    import pyarrow.parquet as pq
    columns = SEGMENT_COLUMNS if table == "segments" else ANNOTATION_COLUMNS
    types = {"VARCHAR": pa.string(), "DOUBLE": pa.float64()}
    schema = pa.schema([(name, types[kind]) for name, kind in columns])
    ordered = sorted(rows, key=lambda r: (r["video_id"] or "", r["layer"] or "",
                                           -1.0 if r["start_s"] is None else r["start_s"]))
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{table}.parquet")
    pq.write_table(pa.Table.from_pylist(ordered, schema=schema), path, compression="zstd", row_group_size=20000)
    return {"table": table, "file": f"{table}.parquet", "note": NOTES[table], "rows": len(ordered),
            "size_bytes": os.path.getsize(path), "columns": [{"name": n, "type": t} for n, t in columns]}


def _line(text: Any) -> str:
    return " ".join(str(text or "").split())


def card(collection: dict[str, Any], files: Sequence[dict[str, Any]], guides: Sequence[dict[str, Any]],
         recipe: dict[str, Any], *, built_at: str, caption_model: Optional[str] = None) -> str:
    """The dataset card (README.md) for a collection's files: what it is, where
    its videos come from, how it was indexed, and what each file holds. Text
    from the collection and its sources is data: it is written as plain lines."""
    name = _line(collection.get("name")) or "collection"
    own = [f for f in files if f.get("table") in ("videos", "segments", "annotations")]
    front = ["---", "configs:"]
    for f in own:
        front += [f"- config_name: {f['table']}", f"  data_files: {f['file']}"]
    front.append("---")
    out = [*front, "", f"# {name}", ""]
    if collection.get("description"):
        out += [_line(collection["description"]), ""]
    out += ["An index of videos made with [Ambient](https://goambient.ai): what each video is, the segments and "
            "captions the index wrote, and its annotation layers. The videos themselves are not in these files: "
            "each row of `videos` says where its video comes from.", "",
            f"Built {built_at}.", "", "## Source", ""]
    if guides:
        for g in guides:
            commit = f" at commit `{g['revision']}`" if g.get("revision") else ""
            out.append(f"- Hugging Face dataset [`{g['repo']}`](https://huggingface.co/datasets/{g['repo']})"
                       f"{commit} ({_line(g.get('layout'))}). Its own tables are read in place.")
    else:
        out.append("- Videos added to Ambient directly (uploads or a bucket), not from a Hugging Face dataset.")
    for key, label in (("licence", "Licence"), ("attribution", "Attribution"), ("source_url", "Source")):
        if collection.get(key):
            out.append(f"- {label}: {_line(collection[key])}")
    out += ["", "## How it was indexed", "",
            f"- Segmenter: `{_line(recipe.get('segmenter'))}`",
            f"- Captions: {'written by the segmenter' if recipe.get('segmenter') in ('vlm', 'tempora_modal', 'tempora_glm') else 'model `' + _line(caption_model or 'the engine default') + '`'}",
            f"- Embeddings: `{_line(recipe.get('embedding_model'))}` over {_line(recipe.get('embedding_input') or 'frames')}",
            "", "Labels and captions are written by models and can be wrong. Annotation layers say who wrote "
            "each row in `source`.", "", "## Files", ""]
    for f in own:
        cols = ", ".join(f"`{c['name']}`" for c in f.get("columns") or [])
        out += [f"### {f['file']} ({f.get('rows', 0)} rows)", "", _line(f.get("note")), "", f"Columns: {cols}", ""]
    out += ["## Querying", "", "```sql", "SELECT v.filename, s.start_s, s.end_s, s.label, s.caption",
            "FROM 'segments.parquet' s JOIN 'videos.parquet' v USING (video_id)",
            "WHERE s.layer = 'index/segments'", "```", ""]
    for g in guides:
        if g.get("example"):
            out += ["With the source dataset's own tables, read in place:", "", "```sql",
                    g["example"].replace("read_parquet('<the videos link>')", "'videos.parquet'"), "```", ""]
            break
    return "\n".join(out)
