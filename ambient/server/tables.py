"""Build, store and query a collection's tables file (``ambient.index.tables``).

The file lives under ``TABLES_FOLDER/<collection_id>/<build_id>.duckdb`` and,
when a bucket is configured, under ``tables/<collection_id>/<build_id>.duckdb``
there. The collection record points at the current build; any worker that does
not have the file downloads it before the first query.

Next to it, each table is also written as Parquet
(``<build_id>/<table>.parquet``, same place in the bucket): the copy a browser
reads to run queries on its own, so no SQL from it reaches this server.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
import uuid
from typing import Any, Optional

from ambient.config import settings
from ambient.index import tables
from ambient.index.store.base import now

log = logging.getLogger(__name__)
KEY_PREFIX = "tables"
# The tables that are ours to hand out, whatever the collection's source.
OWN_TABLES = ("videos", "segments", "annotations")
# Redis hash: collection id -> when its data last changed (epoch seconds), until its files are written again.
CHANGED_KEY = "ambient:tables:changed"
# Redis hash: collection id -> rebuilds that failed in a row since its data last changed.
FAILED_KEY = "ambient:tables:rebuild_failed"
MAX_REBUILD_TRIES = 3
_REBUILD_LOCK = "ambient:tables:rebuild:{}"


def _redis(holder: Any):
    """The Redis client of whatever has one (the broker, the ingest worker), or None."""
    return getattr(holder, "redis", None) or getattr(holder, "_redis", None)


async def mark_changed(holder: Any, collection_id: Optional[str]) -> None:
    """Note that a collection's data changed (a video was indexed, a layer was
    written), so its files are out of date. Never fails the caller."""
    r = _redis(holder)
    if r is None or not collection_id:
        return
    try:
        await r.hset(CHANGED_KEY, collection_id, f"{time.time():.0f}")
        await r.hdel(FAILED_KEY, collection_id)       # new data: a rebuild that gave up is tried again
    except Exception as exc:  # noqa: BLE001
        log.warning("tables: could not note a change to %s: %s", collection_id, type(exc).__name__)


async def changed_at(holder: Any, collection_id: str) -> Optional[float]:
    """When this collection's data last changed since its files were written, or None."""
    r = _redis(holder)
    if r is None:
        return None
    try:
        got = await r.hget(CHANGED_KEY, collection_id)
        return float(got.decode() if isinstance(got, bytes) else got) if got else None
    except Exception:  # noqa: BLE001
        return None


async def rebuild_due(index, store, holder: Any, quiet_s: Optional[float] = None) -> list[str]:
    """Write again the files of every collection whose data changed and has now
    been quiet for ``quiet_s``: one rebuild after a burst, not one per video.
    Returns the collections rebuilt."""
    r = _redis(holder)
    if r is None:
        return []
    quiet = float(settings.tables_rebuild_quiet_s if quiet_s is None else quiet_s)
    done = []
    marks = await r.hgetall(CHANGED_KEY)
    for raw_id, raw_ts in marks.items():
        cid = raw_id.decode() if isinstance(raw_id, bytes) else raw_id
        ts = raw_ts.decode() if isinstance(raw_ts, bytes) else raw_ts
        try:
            if time.time() - float(ts) < quiet:
                continue
        except (TypeError, ValueError):
            pass
        # One worker rebuilds a collection at a time; the lock outlasts a slow build.
        if not await r.set(_REBUILD_LOCK.format(cid), "1", nx=True, ex=1800):
            continue
        try:
            if await index.get_collection(cid) is not None:
                await rebuild(index, store, cid)
                done.append(cid)
            # Clear the mark only if nothing changed while the files were being written.
            now_ts = await r.hget(CHANGED_KEY, cid)
            if (now_ts.decode() if isinstance(now_ts, bytes) else now_ts) == ts:
                await r.hdel(CHANGED_KEY, cid)
            await r.hdel(FAILED_KEY, cid)
        except Exception:  # noqa: BLE001 - tried again on the next sweep, a few times
            log.exception("tables: could not rebuild %s", cid)
            try:
                if int(await r.hincrby(FAILED_KEY, cid, 1)) >= MAX_REBUILD_TRIES:
                    # Give up until its data changes again, or someone rebuilds it by hand.
                    log.error("tables: gave up rebuilding %s after %d tries", cid, MAX_REBUILD_TRIES)
                    await r.hdel(CHANGED_KEY, cid)
                    await r.hdel(FAILED_KEY, cid)
            except Exception:  # noqa: BLE001
                pass
        finally:
            await r.delete(_REBUILD_LOCK.format(cid))
    return done


async def _own_rows(index, videos: list[dict]) -> tuple[list[dict], list[dict]]:
    """Every segment and annotation of these videos, as rows for the two files."""
    from ambient.index import own_tables
    from ambient.index.layers import INDEX_LAYERS
    names = {level: name for name, level in INDEX_LAYERS.items()}
    segments: list[dict] = []
    annotations: list[dict] = []

    async def one(video_id: str) -> None:
        for seg in await index.list_segments(video_id):
            if seg.level in names:
                segments.append(own_tables.segment_row(seg, names[seg.level]))
        for a in await index.list_annotations(video_id, limit=1_000_000):
            annotations.append(own_tables.annotation_row(a))

    ids = [v["video_id"] for v in videos if v.get("video_id")]
    for i in range(0, len(ids), 20):
        await asyncio.gather(*(one(v) for v in ids[i:i + 20]))
    return segments, annotations


def _local(collection_id: str, build_id: str) -> str:
    return os.path.join(settings.tables_folder, collection_id, f"{build_id}.duckdb")


def _files_dir(collection_id: str, build_id: str) -> str:
    return os.path.join(settings.tables_folder, collection_id, build_id)


def _bucket():
    try:
        from ambient.utils.s3 import get_s3_client
        client = get_s3_client()
        return client if client.bucket else None
    except Exception:  # noqa: BLE001 - no bucket configured
        return None


def _upload(path: str, key: str) -> Optional[str]:
    client = _bucket()
    if client is None:
        return None
    try:
        client.upload_file(path, key, extra_args={"ContentType": "application/octet-stream"})
        return key
    except Exception as exc:  # noqa: BLE001 - the local copy still serves this host
        log.warning("could not upload tables file %s: %s", key, exc)
        return None


def _download(key: str, dest: str) -> None:
    client = _bucket()
    if client is None:
        raise FileNotFoundError(key)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = f"{dest}.{uuid.uuid4().hex[:8]}.part"
    try:
        client.s3.download_file(client.bucket, key, tmp)
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _prune(collection_id: str, keep: str) -> None:
    folder = os.path.join(settings.tables_folder, collection_id)
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        if name in (f"{keep}.duckdb", keep):
            continue
        path = os.path.join(folder, name)
        if os.path.isdir(path):
            shutil.rmtree(path, True)
            continue
        try:
            os.remove(path)
        except OSError:
            pass


async def note_source(index, collection_id: str, uri: Optional[str], revision: Optional[str],
                      imported_at: Optional[str] = None) -> None:
    """Remember that this collection holds videos from ``uri`` and which commit
    of it was indexed (a Hub dataset; other sources have no commit)."""
    from ambient.index import in_place
    parsed = in_place.hub_repo(uri)
    rec = await index.get_collection(collection_id)
    if parsed is None or rec is None:
        return
    repo = parsed[0]
    kept = [s for s in rec.get("sources") or [] if s.get("repo") != repo]
    rec["sources"] = [*kept, {"uri": uri, "repo": repo, "revision": revision, "imported_at": imported_at or now()}]
    await index.put_collection(rec)


async def _sources(index, rec: dict) -> list[dict]:
    """The collection's Hub sources with their commits. One recorded before
    commits were kept gets the commit that was current when it was imported."""
    from ambient.index import in_place
    known = {s["repo"]: dict(s) for s in rec.get("sources") or [] if s.get("repo")}
    uris = [*(rec.get("tables_sources") or []), *[m.get("uri") for m in rec.get("tables_mappings") or []]]
    for uri in uris:
        parsed = in_place.hub_repo(uri)
        if parsed and parsed[0] not in known:
            known[parsed[0]] = {"uri": uri, "repo": parsed[0], "revision": parsed[1], "imported_at": None}
    missing = [s for s in known.values() if not s.get("revision")]
    if missing:
        imports = [i for i in await index.list_imports(limit=1000) if i.get("collection_id") == rec.get("id")]
        for s in missing:
            when = s.get("imported_at") or max(
                (i.get("created_at") or "" for i in imports
                 if (in_place.hub_repo(i.get("uri")) or [None])[0] == s["repo"]), default="") or None
            s["imported_at"] = when
            s["revision"] = await asyncio.to_thread(in_place.commit_at, s["repo"], at=when)
    return list(known.values())


def _guides(rec: dict, sources: list[dict]) -> list[dict]:
    """A query guide per Hub source: where its tables are and how they join to videos. Blocking."""
    from ambient.index import in_place
    from ambient.index.connectors import LeRobotConnector
    commit = {s["repo"]: s.get("revision") for s in sources}
    out, seen = [], set()
    for uri in rec.get("tables_sources") or []:
        parsed = in_place.hub_repo(uri)
        if parsed is None or parsed[0] in seen:
            continue
        repo = parsed[0]
        try:
            with open(LeRobotConnector(repo, commit.get(repo))._fetch(None, "meta/info.json")) as fh:
                out.append(in_place.lerobot_guide(repo, commit.get(repo), json.load(fh)))
            seen.add(repo)
        except Exception as exc:  # noqa: BLE001 - the guide is a help; the tables still build
            log.warning("tables: no query guide for %s: %s", uri, exc)
    for m in rec.get("tables_mappings") or []:
        parsed = in_place.hub_repo(m.get("uri"))
        if parsed is None or parsed[0] in seen:
            continue
        guide = in_place.mapping_guide(parsed[0], commit.get(parsed[0]), m.get("mapping") or {})
        if guide:
            out.append(guide)
            seen.add(parsed[0])
    return out


def _pinned(uri: str, sources: list[dict]) -> str:
    """``uri`` at the commit indexed, so the tables match the videos."""
    from ambient.index import in_place
    parsed = in_place.hub_repo(uri)
    if parsed is None or parsed[1] or parsed[2]:
        return uri
    commit = next((s.get("revision") for s in sources if s.get("repo") == parsed[0]), None)
    return f"{in_place.HUB}{parsed[0]}@{commit}" if commit else uri


def published(collection: dict, changed: Optional[float] = None) -> Optional[dict[str, Any]]:
    """What a caller needs to query this collection's data itself: a signed link
    to each table file we hand out and to the dataset card, and the query guides
    of its Hub sources. None when it has no tables. A Hub dataset's own tables
    are not handed out: the guide says where they are. ``changed`` is when the
    collection's data last changed since the files were written, if it has."""
    entry = collection.get("tables") or {}
    if not entry.get("build_id"):
        return None
    guides = entry.get("sources") or []
    in_place_only = bool(guides)
    client = _bucket()
    files = []
    for f in entry.get("files") or []:
        if in_place_only and f.get("table") not in OWN_TABLES:
            continue
        item = {k: v for k, v in f.items() if k != "key"}
        if client is not None and f.get("key"):
            try:
                item["url"] = client.get_presigned_url(f["key"], expires_in=int(settings.tables_link_ttl_s))
            except Exception as exc:  # noqa: BLE001 - the listing is still worth having
                log.warning("tables: could not sign %s: %s", f.get("key"), exc)
        files.append(item)
    out = {"built_at": entry.get("built_at"), "build_id": entry.get("build_id"),
           "link_ttl_s": int(settings.tables_link_ttl_s), "files": files, "sources": guides,
           # Newer data (an indexed video, a published layer) that these files do not hold yet.
           "newer_data_since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(changed)) if changed else None}
    card = entry.get("card") or {}
    if client is not None and card.get("key"):
        try:
            out["card"] = {"file": card.get("file"),
                           "url": client.get_presigned_url(card["key"], expires_in=int(settings.tables_link_ttl_s))}
        except Exception as exc:  # noqa: BLE001
            log.warning("tables: could not sign %s: %s", card.get("key"), exc)
    return out


async def add_source(index, collection_id: str, uri: str) -> None:
    """Remember a dataset whose own tables belong in this collection's file."""
    rec = await index.get_collection(collection_id)
    if rec is None or uri in (rec.get("tables_sources") or []):
        return
    rec["tables_sources"] = [*(rec.get("tables_sources") or []), uri]
    await index.put_collection(rec)


async def add_mapping(index, collection_id: str, uri: str, mapping: dict) -> None:
    """Remember a source whose tables load through an import mapping (the
    newest mapping for a source replaces the earlier one)."""
    rec = await index.get_collection(collection_id)
    if rec is None:
        return
    kept = [m for m in rec.get("tables_mappings") or [] if m.get("uri") != uri]
    rec["tables_mappings"] = [*kept, {"uri": uri, "mapping": mapping}]
    await index.put_collection(rec)


def _mapped_tables(uri: str, mapping: dict, collection_id: str, present: set[str], limit: int) -> list:
    """The tables of one mapped source, with each row's video resolved to an id
    in this collection. Blocking."""
    from ambient.index import mapping as mp
    from ambient.index.connectors import source_listing, video_id_for
    from ambient.index.types import SourceRef
    listing = source_listing(uri)
    if listing is None:
        return []
    size = sum(listing.files.get(f) or 0 for t in mapping.get("tables") or [] for f in t.get("files") or [])
    if size > limit:
        log.warning("tables: %s has tables larger than this server loads", uri)
        return []
    out = []
    for spec in mp.resolve(mapping, listing).tables:
        links = {}
        for value, path in spec.links.items():
            vid = video_id_for(SourceRef(uri=f"{listing.base_uri}/{path}", source_type=listing.source_type),
                               collection_id)
            if vid in present:
                links[value] = vid
        out.append(tables.MappedTable(name=spec.name, reader=spec.reader, key=spec.key,
                                      links=links, source=spec.source, key_folder=spec.key_folder))
    return out


async def rebuild(index, store, collection_id: str) -> Optional[dict]:
    """Build the collection's tables file from its videos and datasets, and make
    it the current one. Returns the new ``tables`` entry, or None when the
    feature is unavailable (duckdb not installed)."""
    if not tables.available():
        return None
    rec = await index.get_collection(collection_id)
    if rec is None:
        return None
    videos = await store.find_files(collection_id=collection_id, limit=1_000_000)
    limit = int(settings.tables_max_frames_mb) * 1024 * 1024
    sources = await _sources(index, rec)
    datasets = []
    for uri in rec.get("tables_sources") or []:
        try:
            d = await asyncio.to_thread(tables.lerobot_dataset_files, _pinned(uri, sources),
                                        max_frame_bytes=limit)
        except Exception as exc:  # noqa: BLE001 - keep the other tables
            log.warning("tables: could not read dataset %s: %s", uri, exc)
            continue
        if d is not None:
            datasets.append(d)
    mapped = []
    present = {v.get("video_id") for v in videos}
    for m in rec.get("tables_mappings") or []:
        try:
            mapped += await asyncio.to_thread(_mapped_tables, m["uri"], m["mapping"], collection_id, present, limit)
        except Exception as exc:  # noqa: BLE001 - keep the other tables
            log.warning("tables: could not read mapped source %s: %s", m.get("uri"), exc)
    build_id = f"{now().replace(':', '').replace('-', '')}_{uuid.uuid4().hex[:6]}"
    path = _local(collection_id, build_id)
    revisions = {s["repo"]: s.get("revision") for s in sources}
    names = await asyncio.to_thread(tables.build, path, videos, datasets, mapped, revisions)
    guides = await asyncio.to_thread(_guides, rec, sources)
    key = await asyncio.to_thread(_upload, path, f"{KEY_PREFIX}/{collection_id}/{build_id}.duckdb")
    out_dir = _files_dir(collection_id, build_id)
    files = await asyncio.to_thread(tables.export_parquet, path, out_dir)
    # Our own output, from the live index: what the index wrote and every layer.
    from ambient.index import own_tables
    from ambient.index.registry import collection_index
    segments, annotations = await _own_rows(index, videos)
    for table, rows in (("segments", segments), ("annotations", annotations)):
        written = await asyncio.to_thread(own_tables.write, out_dir, table, rows)
        if written:
            files.append(written)
    for f in files:
        f["key"] = await asyncio.to_thread(_upload, os.path.join(out_dir, f["file"]),
                                           f"{KEY_PREFIX}/{collection_id}/{build_id}/{f['file']}")
    built_at = now()
    shown = [f for f in files if f["table"] in OWN_TABLES] if guides else files
    with open(os.path.join(out_dir, "README.md"), "w") as fh:
        fh.write(own_tables.card(rec, shown, guides, collection_index(rec), built_at=built_at,
                                 caption_model=settings.caption_model or settings.llm_model))
    card_key = await asyncio.to_thread(_upload, os.path.join(out_dir, "README.md"),
                                       f"{KEY_PREFIX}/{collection_id}/{build_id}/README.md")
    entry = {"build_id": build_id, "key": key, "size_bytes": os.path.getsize(path), "built_at": built_at,
             "tables": names, "files": files, "sources": guides,
             "card": {"file": "README.md", "key": card_key}}
    rec = await index.get_collection(collection_id) or rec     # it may have changed meanwhile
    old = rec.get("tables") or {}
    rec["tables"] = entry
    if sources:
        rec["sources"] = sources
    await index.put_collection(rec)
    await asyncio.to_thread(_prune, collection_id, build_id)
    for stale in _keys(old):
        if stale not in _keys(entry):
            await asyncio.to_thread(_delete_key, stale)
    return entry


def _keys(entry: dict) -> list[str]:
    return [k for k in [entry.get("key"), (entry.get("card") or {}).get("key"),
                        *(f.get("key") for f in entry.get("files") or [])] if k]


def _delete_key(key: str) -> None:
    client = _bucket()
    if client is None:
        return
    try:
        client.s3.delete_object(Bucket=client.bucket, Key=key)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not delete tables file %s: %s", key, exc)


async def remove(collection: dict) -> None:
    """Delete a collection's tables file everywhere."""
    await asyncio.to_thread(shutil.rmtree, os.path.join(settings.tables_folder, collection["id"]), True)
    for key in _keys(collection.get("tables") or {}):
        await asyncio.to_thread(_delete_key, key)


async def _path(collection: dict) -> str:
    entry = collection.get("tables") or {}
    if not entry.get("build_id"):
        raise tables.TablesError("no_tables", "this collection has no tables yet")
    path = _local(collection["id"], entry["build_id"])
    if not os.path.exists(path):
        if not entry.get("key"):
            raise tables.TablesError("no_tables", "this collection's tables need to be rebuilt")
        try:
            await asyncio.to_thread(_download, entry["key"], path)
        except Exception as exc:  # noqa: BLE001
            log.warning("tables: could not fetch %s: %s", entry["key"], exc)
            raise tables.TablesError("no_tables", "this collection's tables need to be rebuilt")
        await asyncio.to_thread(_prune, collection["id"], entry["build_id"])
    return path


def files(collection: dict) -> Optional[list[dict]]:
    """The Parquet copies of the current build's tables, or None when this
    build has none (it was made before they were written: rebuild it)."""
    entry = collection.get("tables") or {}
    if not entry.get("build_id"):
        raise tables.TablesError("no_tables", "this collection has no tables yet")
    if entry.get("files") is None:
        return None
    return [{k: v for k, v in f.items() if k != "key"} for f in entry["files"]]


async def file_path(collection: dict, name: str) -> str:
    """Local path of one table's Parquet file, fetched from the bucket if this
    host does not have it."""
    entry = collection.get("tables") or {}
    f = next((f for f in entry.get("files") or [] if f["file"] == name), None)
    if f is None:
        raise tables.TablesError("no_tables", f"no table file named {name}")
    path = os.path.join(_files_dir(collection["id"], entry["build_id"]), f["file"])
    if not os.path.exists(path):
        try:
            if not f.get("key"):
                raise FileNotFoundError(name)
            await asyncio.to_thread(_download, f["key"], path)
        except Exception as exc:  # noqa: BLE001
            log.warning("tables: could not fetch %s: %s", f.get("key") or name, exc)
            raise tables.TablesError("no_tables", "this collection's tables need to be rebuilt")
    return path


async def describe(collection: dict) -> dict[str, Any]:
    path = await _path(collection)
    return await asyncio.to_thread(tables.run, path, "describe", timeout_s=settings.tables_query_timeout_s)


async def query(collection: dict, sql: str, max_rows: Optional[int] = None) -> dict[str, Any]:
    path = await _path(collection)
    cap = int(settings.tables_max_rows)
    rows = cap if max_rows is None else max(1, min(cap, int(max_rows)))
    return await asyncio.to_thread(tables.run, path, "query", sql, max_rows=rows,
                                   timeout_s=settings.tables_query_timeout_s,
                                   memory_mb=settings.tables_query_memory_mb)
