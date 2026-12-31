"""A manifest run's rows as one Parquet file in the bucket, with a short link
for the run's owner, and the dataset card that goes with it. The caller
downloads the file and pushes it where they want (a Hugging Face dataset of
their own): the engine sends nothing anywhere.

Each row says where its video came from (the Hub repo, the commit indexed, the
file and the seconds of it), so the file stands on its own without the videos.
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
from typing import Any, Optional

import pyarrow as pa
import pyarrow.parquet as pq

from ambient.config import settings
from ambient.index import in_place
from ambient.index.store.base import now
from ambient.server import tables as server_tables

KEY = "exports/runs/{run_id}/rows.parquet"
PAGE = 500
COLUMNS = (("run_id", pa.string()), ("manifest", pa.string()), ("manifest_version", pa.string()),
           ("step", pa.string()), ("row_id", pa.string()), ("video_id", pa.string()), ("filename", pa.string()),
           ("start_s", pa.float64()), ("end_s", pa.float64()), ("state", pa.string()), ("output", pa.string()),
           ("error_kind", pa.string()), ("error", pa.string()), ("cost_usd", pa.float64()),
           ("source_repo", pa.string()), ("source_revision", pa.string()), ("source_path", pa.string()),
           ("source_start_s", pa.float64()), ("source_end_s", pa.float64()))
NOTES = {
    "step": "the manifest step that made the row",
    "row_id": "the row's id: the same row keeps it from run to run",
    "start_s": "seconds into the video; empty when the row is about the whole video",
    "state": "ok, dropped (a filter or code step left it out) or failed",
    "output": "what the step answered, as JSON text",
    "source_repo": "the Hugging Face dataset the video came from, when it came from one",
    "source_revision": "the commit of that dataset that was indexed",
    "source_path": "the video's file in that dataset",
    "source_start_s": "where the video starts in that file, when it is part of one",
}


class ExportError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code = status, code


def _write(path: str, rows: list[dict[str, Any]]) -> None:
    pq.write_table(pa.Table.from_pylist(rows, schema=pa.schema(list(COLUMNS))), path, compression="zstd")


def _line(text: Any) -> str:
    return " ".join(str(text or "").split())


def card(run: dict, steps: list[dict], counts: dict[str, int], sources: list[dict], built_at: str) -> str:
    """The dataset card (README.md) for the file. Names from the run and its
    sources are data: they are written as plain lines."""
    out = ["---", "configs:", "- config_name: rows", "  data_files: rows.parquet", "---", "",
           f"# {_line(run.get('recipe_name'))} (run {_line(run.get('id'))})", "",
           "Rows made by an [Ambient](https://goambient.ai) annotation job: what each step of the manifest "
           f"`{_line(run.get('recipe_name'))}` (version {_line(run.get('recipe_version'))}) answered for each "
           "row of each video. The videos are not in this file: each row says where its video comes from.", "",
           f"Written {built_at}. Run kind: {_line(run.get('kind'))}. Answers are written by models and can be wrong.",
           "", "## Steps", ""]
    for st in steps:
        model = (st.get("call") or {}).get("model")
        out.append(f"- `{_line(st.get('id'))}` ({_line(st.get('uses'))}{', model `' + _line(model) + '`' if model else ''}): "
                   f"{counts.get(st.get('id'), 0)} rows")
    out += ["", "## Source", ""]
    if sources:
        for s in sources:
            commit = f" at commit `{_line(s['revision'])}`" if s.get("revision") else ""
            out.append(f"- Hugging Face dataset [`{_line(s['repo'])}`](https://huggingface.co/datasets/{_line(s['repo'])}){commit}")
    else:
        out.append("- Videos added to Ambient directly, not from a Hugging Face dataset.")
    out += ["", "## Columns", ""]
    for name, _ in COLUMNS:
        out.append(f"- `{name}`" + (f": {NOTES[name]}" if name in NOTES else ""))
    out += ["", "## Reading it", "", "```sql",
            "SELECT video_id, start_s, end_s, output FROM 'rows.parquet' WHERE step = '"
            + _line((steps[-1] if steps else {}).get("id")) + "' AND state = 'ok'", "```", ""]
    return "\n".join(out)


async def export(jobs: Any, store: Any, index: Any, run: dict, spec: dict,
                 steps: Optional[list[str]] = None) -> dict[str, Any]:
    """Write the run's rows (every step, or the ones named) and return the file's
    facts, a link to it and its card. Raises ExportError saying what is wrong."""
    client = server_tables._bucket()
    if client is None:
        raise ExportError(503, "unavailable", "this server has no object storage, so it cannot make the file; "
                          "read the rows with the rows route instead")
    all_steps = spec.get("steps") or []
    known = [st["id"] for st in all_steps]
    wanted = known if not steps else steps
    missing = [s for s in wanted if s not in known]
    if missing:
        raise ExportError(400, "bad_request", f"no step {missing[0]!r}; this manifest has: {', '.join(known)}")
    chosen = [st for st in all_steps if st["id"] in wanted]
    cap = int(settings.run_export_max_rows)
    files: dict[str, dict] = {}
    revisions: dict[str, dict[str, Optional[str]]] = {}

    async def where(video_id: str) -> dict[str, Any]:
        if video_id not in files:
            rec = await store.get_file(video_id) or {}
            cid = rec.get("collection_id")
            if cid and cid not in revisions:
                col = await index.get_collection(cid) if index is not None else None
                sources = (col or {}).get("sources") or []
                if col is not None and not sources:
                    # Not rebuilt since commits were kept: the commit current when it was imported.
                    try:
                        sources = await server_tables._sources(index, col)
                    except Exception:  # noqa: BLE001 - the rows are still worth having without it
                        sources = []
                revisions[cid] = {s["repo"]: s.get("revision") for s in sources if s.get("repo")}
            files[video_id] = {"filename": rec.get("filename"),
                               **in_place.source_columns(rec, revisions.get(cid) or {})}
        return files[video_id]

    rows: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for st in chosen:
        offset = 0
        while True:
            page = await jobs.run_step_rows(run["id"], st["hash"], offset=offset, limit=PAGE)
            for r in page:
                rows.append({"run_id": run["id"], "manifest": run.get("recipe_name"),
                             "manifest_version": str(run.get("recipe_version")), "step": st["id"],
                             "row_id": r["row_id"], "video_id": r["video_id"], "start_s": r.get("start_s"),
                             "end_s": r.get("end_s"), "state": r.get("state"),
                             "output": None if r.get("output") is None else
                             (r["output"] if isinstance(r["output"], str) else
                              json.dumps(r["output"], ensure_ascii=False, sort_keys=True)),
                             "error_kind": r.get("error_kind"), "error": r.get("error"),
                             "cost_usd": float(r.get("cost_usd") or 0), **await where(r["video_id"])})
            counts[st["id"]] = counts.get(st["id"], 0) + len(page)
            if len(rows) > cap:
                raise ExportError(400, "too_many_rows", f"this run has more than {cap} rows; name fewer steps "
                                  "(steps: [...]) to make a smaller file")
            if len(page) < PAGE:
                break
            offset += PAGE
    if not rows:
        raise ExportError(409, "no_rows", "this run has no rows yet for those steps")
    key = KEY.format(run_id=run["id"])
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "rows.parquet")
        await asyncio.to_thread(_write, path, rows)
        size = os.path.getsize(path)
        await asyncio.to_thread(client.upload_file, path, key,
                                extra_args={"ContentType": "application/octet-stream"})
    ttl = int(settings.run_export_link_ttl_s)
    url = await asyncio.to_thread(client.get_presigned_url, key, expires_in=ttl)
    seen: dict[str, Optional[str]] = {}
    for f in files.values():
        if f.get("source_repo"):
            seen.setdefault(f["source_repo"], f.get("source_revision"))
    sources = [{"repo": repo, "revision": rev} for repo, rev in sorted(seen.items())]
    built_at = now()
    return {"type": "job_run_export", "run_id": run["id"], "file": "rows.parquet", "rows": len(rows),
            "size_bytes": size, "steps": counts, "videos": len(files),
            "columns": [{"name": n, "type": str(t)} for n, t in COLUMNS],
            "url": url, "link_ttl_s": ttl, "built_at": built_at, "sources": sources,
            "card": card(run, chosen, counts, sources, built_at)}
