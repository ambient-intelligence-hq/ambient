"""Build, store and query a collection's tables file (``ambient.index.tables``).

The file lives under ``TABLES_FOLDER/<collection_id>/<build_id>.duckdb`` and,
when a bucket is configured, under ``tables/<collection_id>/<build_id>.duckdb``
there. The collection record points at the current build; any worker that does
not have the file downloads it before the first query.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import uuid
from typing import Any, Optional

from ambient.config import settings
from ambient.index import tables
from ambient.index.store.base import now

log = logging.getLogger(__name__)
KEY_PREFIX = "tables"


def _local(collection_id: str, build_id: str) -> str:
    return os.path.join(settings.tables_folder, collection_id, f"{build_id}.duckdb")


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
        if name != f"{keep}.duckdb":
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass


async def add_source(index, collection_id: str, uri: str) -> None:
    """Remember a dataset whose own tables belong in this collection's file."""
    rec = await index.get_collection(collection_id)
    if rec is None or uri in (rec.get("tables_sources") or []):
        return
    rec["tables_sources"] = [*(rec.get("tables_sources") or []), uri]
    await index.put_collection(rec)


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
    datasets = []
    for uri in rec.get("tables_sources") or []:
        try:
            d = await asyncio.to_thread(tables.lerobot_dataset_files, uri, max_frame_bytes=limit)
        except Exception as exc:  # noqa: BLE001 - keep the other tables
            log.warning("tables: could not read dataset %s: %s", uri, exc)
            continue
        if d is not None:
            datasets.append(d)
    build_id = f"{now().replace(':', '').replace('-', '')}_{uuid.uuid4().hex[:6]}"
    path = _local(collection_id, build_id)
    names = await asyncio.to_thread(tables.build, path, videos, datasets)
    key = await asyncio.to_thread(_upload, path, f"{KEY_PREFIX}/{collection_id}/{build_id}.duckdb")
    entry = {"build_id": build_id, "key": key, "size_bytes": os.path.getsize(path), "built_at": now(),
             "tables": names}
    rec = await index.get_collection(collection_id) or rec     # it may have changed meanwhile
    old = rec.get("tables") or {}
    rec["tables"] = entry
    await index.put_collection(rec)
    await asyncio.to_thread(_prune, collection_id, build_id)
    if old.get("key") and old.get("key") != key:
        await asyncio.to_thread(_delete_key, old["key"])
    return entry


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
    key = (collection.get("tables") or {}).get("key")
    if key:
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
