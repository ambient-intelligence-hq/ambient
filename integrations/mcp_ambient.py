"""Ambient MCP server: search and inspect indexed videos from any MCP client
(Claude Code, Codex, ...). Same tools in both modes:

  --server URL   thin client of the Ambient REST API (mode B)
  --local        no server: SQLite index + local ffmpeg + your own keys (mode C)

Tools: search_moments, inspect_moment, get_frames, get_transcript, ingest_video,
get_index_status, list_collections, list_videos, analyze_video (server mode).
Resource: ambient://manual.

Config (env): AMBIENT_BASE_URL / AMBIENT_API_KEY for --server; for --local the
usual .env settings (LLM_*, EMBEDDING_*, VIDEO_FOLDER, INDEX_SQLITE_PATH).

    uv run --group mcp python integrations/mcp_ambient.py --server http://127.0.0.1:8080
    uv run --group mcp python integrations/mcp_ambient.py --local
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
from typing import Any, Optional

import httpx
from mcp.server.fastmcp import Context, FastMCP, Image

MANUAL = """# Using Ambient's video index

1. Find candidates: `search_moments(query, collection=...)`. Results are moment ids
   `<video_id>@<start>-<end>` with captions. Captions come from a model and can be
   wrong or incomplete; treat them as leads.
2. Check before you claim: `inspect_moment(moment_id, question)` asks a vision model
   about that window; `get_frames(moment_id)` shows you the frames yourself.
3. Cite moment ids for every claim about what happens in a video.
4. Use `list_videos` for counts and metadata (episode, camera, task, ...).
5. Before ingesting anything large, call `ingest_video(..., dry_run=True)` for a cost
   estimate.
"""

mcp = FastMCP("ambient")
MODE: dict[str, Any] = {"mode": None, "base": None, "key": None, "local": None}


# ----------------------------------------------------------------- backends
class Remote:
    def __init__(self, base: str, key: str) -> None:
        self.base, self.key = base.rstrip("/"), key

    async def call(self, method: str, path: str, **kw) -> Any:
        async with httpx.AsyncClient(timeout=httpx.Timeout(600.0)) as c:
            r = await c.request(method, f"{self.base}{path}", headers={"x-api-key": self.key}, **kw)
            if r.status_code >= 400:
                try:
                    err = r.json().get("detail", {}).get("error", {})
                    raise RuntimeError(f"{err.get('code', r.status_code)}: {err.get('message', r.text)}")
                except (ValueError, AttributeError):
                    raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
            return r.json()

    async def collection_id(self, name_or_id: Optional[str], create: bool = False) -> Optional[str]:
        if not name_or_id:
            return "default"
        try:
            return (await self.call("GET", f"/v1/collections/{name_or_id}"))["id"]
        except RuntimeError:
            for c in (await self.call("GET", "/v1/collections"))["data"]:
                if c["name"] == name_or_id:
                    return c["id"]
            if create:
                return (await self.call("POST", "/v1/collections", json={"name": name_or_id}))["id"]
            raise RuntimeError(f"no collection named {name_or_id!r}")


class Local:
    """In-process: the same ambient.index code the server runs, on SQLite."""

    def __init__(self) -> None:
        self.index = self.search = None

    async def start(self) -> None:
        if self.index is not None:
            return
        from ambient.config import settings
        from ambient.index.registry import ensure_default_collection
        from ambient.index.runtime import set_runtime
        from ambient.index.search import SearchService
        from ambient.index.store.sqlite import SqliteSegmentIndex
        settings.sandbox_backend = "inprocess"  # local mode always reads media on this host
        self.index = SqliteSegmentIndex(settings.index_sqlite_path)
        await self.index.connect()
        await ensure_default_collection(self.index)
        self.search = SearchService(self.index)
        set_runtime(self.index, self.search)

    async def get(self, video_id: str) -> Optional[dict]:
        return await self.index.get_video(video_id)

    async def update(self, video_id: str, fields: dict) -> None:
        rec = await self.index.get_video(video_id) or {"video_id": video_id}
        rec.update(fields)
        await self.index.put_video(rec)

    async def collection(self, name_or_id: Optional[str], create: bool = False) -> dict:
        from ambient.index.registry import resolve_collection
        from ambient.index.store.base import new_id, now
        col = await resolve_collection(self.index, name_or_id)
        if col is None and create:
            col = await self.index.put_collection({"id": new_id("col"), "name": name_or_id, "index": {},
                                                   "created_at": now(), "updated_at": now()})
        if col is None:
            raise RuntimeError(f"no collection named {name_or_id!r}")
        return col


def _remote() -> Remote:
    return MODE["remote"]


async def _local() -> Local:
    loc = MODE["local"]
    await loc.start()
    return loc


def _is_local() -> bool:
    return MODE["mode"] == "local"


def _fmt_moments(moments: list[dict], query: str) -> str:
    if not moments:
        return f"No moments found for {query!r}."
    lines = [f"{len(moments)} moments for {query!r} (best first):"]
    for i, m in enumerate(moments, 1):
        meta = ", ".join(f"{k}={v}" for k, v in (m.get("metadata") or {}).items() if k != "path")
        lines.append(f"{i}. {m['moment_id']}  [{meta}]\n   {m.get('label') or ''}: {m.get('caption') or ''}"
                     + (f"\n   speech: {m['transcript_snippet']}" if m.get("transcript_snippet") else ""))
    return "\n".join(lines)


# -------------------------------------------------------------------- tools
@mcp.resource("ambient://manual")
def manual() -> str:
    return MANUAL


@mcp.tool()
async def search_moments(query: str, collection: Optional[str] = None, video_ids: Optional[list[str]] = None,
                         filter: Optional[dict] = None, k: int = 10, level: int = 0,
                         group_by: Optional[str] = None) -> str:
    """Search indexed videos for moments matching `query`. Returns moment ids
    (<video_id>@<start>-<end>) with captions, best first. `collection` is a name or
    id (default: "default"); `filter` is an exact match on video metadata."""
    if _is_local():
        from ambient.index.types import SearchQuery
        loc = await _local()
        col = None if video_ids else (await loc.collection(collection))["id"]
        ms = await loc.search.search(SearchQuery(text=query, collection_id=col, video_ids=video_ids,
                                                 meta_filter=filter, k=k, level=level, rerank=False,
                                                 group_by=(group_by,) if group_by else None))
        return _fmt_moments([m.to_dict() for m in ms], query)
    r = _remote()
    body = {"query": query, "k": k, "level": level, "filter": filter, "rerank": False, "group_by": group_by}
    if video_ids:
        body["video_ids"] = video_ids
    else:
        body["collection_id"] = await r.collection_id(collection)
    return _fmt_moments((await r.call("POST", "/v1/search", json=body))["data"], query)


@mcp.tool()
async def inspect_moment(moment_id: str, question: str, ctx: Context = None) -> str:
    """Ask a vision model `question` about the window of `moment_id`
    (<video_id>@<start>-<end>). Use it to verify a search result before relying on it."""
    from ambient.index.types import parse_moment_id
    video_id, start, end = parse_moment_id(moment_id)
    if end - start > 300:
        end = start + 300
    if _is_local():
        await _local()
        from ambient.tools.search_clip import search_clip
        out = await search_clip(video_id, question, start, end)
        return out[0] if isinstance(out, tuple) else str(out)
    r = _remote()
    agent = await r.call("POST", "/v1/agents", json={"name": "Moment inspector",
                                                       "tools": [{"type": "agent_toolset_20260401"}]})
    env = await r.call("POST", "/v1/environments", json={"name": "mcp"})
    ses = await r.call("POST", "/v1/sessions", json={"agent": agent["id"], "environment_id": env["id"],
                                                      "metadata": {"video_id": video_id}})
    sid = ses["id"]
    for _ in range(120):
        if (await r.call("GET", f"/v1/sessions/{sid}"))["status"] == "idle":
            break
        await asyncio.sleep(1)
    prompt = (f"Look only at {start:.1f}s to {end:.1f}s of the video. {question}\n"
              f"Answer briefly and cite the timestamps you saw.")
    await r.call("POST", f"/v1/sessions/{sid}/events", json={"events": [{"type": "user.message", "content": prompt}]})
    answer, event = "", None
    async with httpx.AsyncClient(timeout=httpx.Timeout(900.0)) as c:
        async with c.stream("GET", f"{r.base}/v1/sessions/{sid}/events/stream",
                            headers={"x-api-key": r.key}) as resp:
            async for line in resp.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:") and event == "agent.message":
                    data = json.loads(line[5:].strip())
                    answer = "".join(b.get("text", "") for b in data.get("content") or [])
                elif line.startswith("data:") and event == "session.status_idle":
                    break
    return answer or "(no answer)"


@mcp.tool()
async def get_frames(moment_id: str, n: int = 6) -> list:
    """Frames from the window of `moment_id`, each labelled with its timestamp."""
    n = max(1, min(16, int(n)))
    if _is_local():
        await _local()
        from ambient.index import media
        from ambient.index.types import parse_moment_id
        vid, s, e = parse_moment_id(moment_id)
        frames = [{"t": f.timestamp, "url": f.frame_url} for f in await media.sample_frames(vid, s, e, n, max_dim=768)]
    else:
        frames = (await _remote().call("GET", "/v1/moments/frames", params={"id": moment_id, "n": n}))["frames"]
    out: list = []
    for f in frames:
        url = f.get("url") or ""
        if url.startswith("data:"):
            out.append(f"t={f['t']:.1f}s")
            out.append(Image(data=base64.b64decode(url.split(",", 1)[1]), format="jpeg"))
        elif url:
            out.append(f"t={f['t']:.1f}s {url}")
    return out or ["no frames"]


@mcp.tool()
async def get_transcript(moment_id: Optional[str] = None, video_id: Optional[str] = None,
                         start: Optional[float] = None, end: Optional[float] = None) -> str:
    """Speech transcript for a moment, or for a video (optionally a time range)."""
    if moment_id:
        from ambient.index.types import parse_moment_id
        video_id, start, end = parse_moment_id(moment_id)
    if not video_id:
        return "Give a moment_id or a video_id."
    if _is_local():
        loc = await _local()
        segs = await loc.index.list_segments(video_id, level=0, start=start, end=end)
        rows = [(s.start, s.end, s.transcript) for s in segs if s.transcript]
    else:
        params = {k: v for k, v in (("start", start), ("end", end)) if v is not None}
        data = await _remote().call("GET", f"/v1/files/{video_id}/transcript", params=params)
        rows = [(x["start"], x["end"], x["text"]) for x in data["segments"]]
    return "\n".join(f"[{a:.1f}-{b:.1f}s] {t}" for a, b, t in rows) or "No speech in that range."


@mcp.tool()
async def ingest_video(uri_or_path: str, collection: Optional[str] = None, segment_instruction: Optional[str] = None,
                       segment_thinking: Optional[bool] = None, segmenter: Optional[str] = None,
                       metadata: Optional[dict] = None, options: Optional[dict] = None,
                       dry_run: bool = False, ctx: Context = None) -> str:
    """Index a video file, folder, or dataset (file path, file://, s3://, hf://datasets/org/name,
    lerobot:///path). `options` filters datasets ({"episodes": [...], "cameras": [...]}).
    With dry_run=True, returns a cost estimate and indexes nothing."""
    override = {k: v for k, v in (("segment_instruction", segment_instruction),
                                  ("segment_thinking", segment_thinking), ("segmenter", segmenter)) if v is not None}
    uri = uri_or_path if "://" in uri_or_path else f"file://{os.path.abspath(os.path.expanduser(uri_or_path))}"
    if not _is_local():
        r = _remote()
        col = await r.collection_id(collection, create=True)
        rec = await r.call("POST", "/v1/imports", json={"uri": uri, "collection_id": col, "index": override or None,
                                                        "metadata": metadata, "options": options, "dry_run": dry_run})
        return json.dumps({k: rec.get(k) for k in ("id", "status", "counts", "estimate", "errors")}, indent=1)
    loc = await _local()
    from ambient.index import media
    from ambient.index.connectors import build_connector, materialize, video_id_for
    from ambient.index.pipeline import IndexPipeline
    from ambient.index.registry import resolve_index_config
    from ambient.server.indexing import estimate
    col = await loc.collection(collection, create=True)
    cfg = resolve_index_config(col, override)
    conn = build_connector(uri)
    refs = [ref async for ref in conn.list(uri, options=options)]
    est = estimate([r.duration_s for r in refs], cfg)
    if dry_run:
        return json.dumps({"videos": len(refs), "estimate": est}, indent=1)
    pipeline = IndexPipeline(loc.index, loc)
    done, failed = 0, []
    for i, ref in enumerate(refs, 1):
        vid = video_id_for(ref, col["id"])
        try:
            local = await materialize(await conn.open(ref), vid)
            duration = ref.duration_s or await asyncio.to_thread(media._ffprobe_duration, local)
            await loc.update(vid, {"video_id": vid, "source_uri": ref.uri, "collection_id": col["id"],
                                   "metadata": {**ref.meta, **(metadata or {})}, "duration": duration})
            await pipeline.run(vid, cfg, collection_id=col["id"], meta={**ref.meta, **(metadata or {})},
                               duration_s=duration)
            done += 1
        except Exception as exc:  # noqa: BLE001
            failed.append({"uri": ref.uri, "error": str(exc)[:300]})
        if ctx is not None:
            await ctx.report_progress(i, len(refs), f"indexed {done}/{len(refs)}")
    return json.dumps({"collection": col["name"], "indexed": done, "failed": failed[:20], "estimate": est}, indent=1)


@mcp.tool()
async def get_index_status(id: str) -> str:
    """Status of an import (imp_...) or a file/video id: per-stage statuses and counts."""
    if _is_local():
        rec = await (await _local()).get(id)
        return json.dumps({k: (rec or {}).get(k) for k in ("index_status", "index_stages", "index_error",
                                                            "segments_count")}, indent=1)
    path = f"/v1/imports/{id}" if id.startswith("imp_") else f"/v1/files/{id}"
    rec = await _remote().call("GET", path)
    keys = ("status", "counts", "errors") if id.startswith("imp_") else ("index_status", "index_stages",
                                                                          "index_error", "segments_count")
    return json.dumps({k: rec.get(k) for k in keys}, indent=1)


@mcp.tool()
async def list_collections() -> str:
    """Collections with their ids and counts."""
    if _is_local():
        loc = await _local()
        rows = []
        for c in await loc.index.list_collections():
            rows.append(f"- {c['name']} ({c['id']}): {len(await loc.index.list_videos(c['id']))} videos")
        return "\n".join(rows) or "No collections."
    data = (await _remote().call("GET", "/v1/collections"))["data"]
    return "\n".join(f"- {c['name']} ({c['id']}): {c['counts']['indexed']}/{c['counts']['files']} indexed"
                     for c in data) or "No collections."


@mcp.tool()
async def list_videos(collection: Optional[str] = None) -> str:
    """Videos in a collection with duration, metadata and index status."""
    if _is_local():
        loc = await _local()
        col = await loc.collection(collection)
        vids = await loc.index.list_videos(col["id"])
        rows = [(v["video_id"], v.get("duration_s"), v.get("metadata"), "ready") for v in vids]
    else:
        r = _remote()
        col = await r.collection_id(collection)
        data = (await r.call("GET", f"/v1/collections/{col}/videos"))["data"]
        rows = [(v["video_id"], v.get("duration_s"), v.get("metadata"), v.get("index_status")) for v in data]
    out = [f"{len(rows)} videos"]
    for vid, dur, meta, st in rows:
        m = ", ".join(f"{k}={val}" for k, val in (meta or {}).items() if k != "path")
        out.append(f"- {vid}  {dur or 0:.1f}s  {st}  [{m}]")
    return "\n".join(out)


@mcp.tool()
async def analyze_video(question: str, video_id: Optional[str] = None, collection: Optional[str] = None,
                        session_id: Optional[str] = None) -> str:
    """Delegate a question to the Ambient agent (server mode only). Give a video_id for one video,
    or a collection to let the agent search and inspect across all of its videos. Pass back
    session_id for follow-ups."""
    if _is_local():
        return "analyze_video needs the server (--server); in local mode use search_moments + inspect_moment."
    r = _remote()
    if not session_id:
        agent = await r.call("POST", "/v1/agents", json={"name": "Video Analyst",
                                                          "tools": [{"type": "agent_toolset_20260401"}]})
        env = await r.call("POST", "/v1/environments", json={"name": "mcp"})
        body = {"agent": agent["id"], "environment_id": env["id"]}
        if collection:
            body["resources"] = [{"type": "collection", "collection_id": await r.collection_id(collection)}]
        elif video_id:
            body["metadata"] = {"video_id": video_id}
        else:
            return "Give a video_id, a collection, or a session_id."
        session_id = (await r.call("POST", "/v1/sessions", json=body))["id"]
        for _ in range(120):
            if (await r.call("GET", f"/v1/sessions/{session_id}"))["status"] == "idle":
                break
            await asyncio.sleep(1)
    await r.call("POST", f"/v1/sessions/{session_id}/events",
                 json={"events": [{"type": "user.message", "content": question}]})
    answer, event = "", None
    async with httpx.AsyncClient(timeout=httpx.Timeout(1800.0)) as c:
        async with c.stream("GET", f"{r.base}/v1/sessions/{session_id}/events/stream",
                            headers={"x-api-key": r.key}) as resp:
            async for line in resp.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:") and event == "agent.message":
                    answer = "".join(b.get("text", "") for b in json.loads(line[5:].strip()).get("content") or [])
                elif line.startswith("data:") and event == "session.status_idle":
                    break
    return f"session_id: {session_id}\n\n{answer or '(no answer)'}"


def main(argv: Optional[list[str]] = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = p.add_mutually_exclusive_group()
    g.add_argument("--server", default=None, help="Ambient API base URL (default: AMBIENT_BASE_URL)")
    g.add_argument("--local", action="store_true", help="run fully locally (no server)")
    args = p.parse_args(argv)
    if args.local:
        MODE.update(mode="local", local=Local())
    else:
        base = args.server or os.getenv("AMBIENT_BASE_URL", "http://127.0.0.1:8080")
        MODE.update(mode="server", remote=Remote(base, os.getenv("AMBIENT_API_KEY", "dev-token")))
    print(f"ambient MCP: {MODE['mode']} mode", file=sys.stderr)
    mcp.run()


if __name__ == "__main__":
    main()
