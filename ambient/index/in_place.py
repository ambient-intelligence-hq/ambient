"""Querying a collection's source dataset where it lives.

A dataset imported from the Hugging Face Hub is not copied out to callers: an
agent reads its tables in place (DuckDB's ``hf://`` paths) and joins them to
this collection's ``videos`` table for our video ids. This module says where
that is: the repo, the commit we indexed, and a query guide (which files are
tables, how each joins to ``videos``, one example).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

log = logging.getLogger(__name__)

HUB = "hf://datasets/"
# Columns ``videos`` gains so a row can be traced to its source, here and in an export.
SOURCE_COLUMNS = ("source_repo", "source_revision", "source_path", "source_start_s", "source_end_s")
AUTH_NOTE = ("A private or gated dataset needs your own Hugging Face token: "
             "CREATE SECRET (TYPE HUGGINGFACE, TOKEN '<token>').")


def hub_repo(uri: Optional[str]) -> Optional[tuple[str, Optional[str], str]]:
    """(repo, revision, path inside the repo) of an ``hf://datasets/`` URI, else None."""
    if not uri or not uri.startswith(HUB):
        return None
    parts = uri[len(HUB):].strip("/").split("/")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    name, _, revision = parts[1].partition("@")
    return f"{parts[0]}/{name}", revision or None, "/".join(parts[2:])


def _when(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def commit_at(repo: str, *, revision: Optional[str] = None, at: Optional[str] = None,
              token: Optional[str] = None) -> Optional[str]:
    """The commit of ``repo`` we read: ``revision`` resolved to its commit, else the
    newest commit at or before ``at`` (an import's time), else the current one.
    None when the Hub cannot say. Blocking: call it from a worker thread."""
    from ambient.index.connectors import _hf_api
    try:
        api = _hf_api(token)
        if revision or not at:
            return api.dataset_info(repo, revision=revision).sha
        moment = _when(at)
        commits = list(api.list_repo_commits(repo, repo_type="dataset"))     # newest first
        for c in commits:
            made = _when(getattr(c, "created_at", None))
            if moment is None or made is None or made <= moment:
                return c.commit_id
        return commits[-1].commit_id if commits else None
    except Exception as exc:  # noqa: BLE001 - a missing commit must not fail an import or a build
        log.warning("could not read the commit of %s: %s", repo, exc)
        return None


def base_path(repo: str, revision: Optional[str]) -> str:
    return f"{HUB}{repo}@{revision}" if revision else f"{HUB}{repo}"


def _guide(repo: str, revision: Optional[str], layout: str, tables: list[dict], example: str) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "hub_dataset", "repo": repo, "revision": revision, "layout": layout,
                           "base": base_path(repo, revision), "tables": tables, "example": example,
                           "auth": AUTH_NOTE}
    if not revision:
        out["note"] = ("The commit this collection was indexed from is not recorded, so these paths read the "
                       "dataset as it is now.")
    return out


def lerobot_guide(repo: str, revision: Optional[str], info: dict[str, Any]) -> dict[str, Any]:
    """The query guide of a LeRobot dataset on the Hub, from its ``meta/info.json``."""
    version = str(info.get("codebase_version") or "")
    base = base_path(repo, revision)
    v3 = version.startswith("v3")
    episodes = f"{base}/meta/episodes/**/*.parquet" if v3 else f"{base}/meta/episodes.jsonl"
    tasks = f"{base}/meta/tasks.parquet" if v3 else f"{base}/meta/tasks.jsonl"
    tables = [
        {"name": "episodes", "path": episodes,
         "join": "videos on episode_index: an episode has one video per camera, so add camera to pick one"},
        {"name": "frames", "path": f"{base}/data/**/*.parquet", "join": "videos on episode_index",
         "note": "timestamp is seconds from the start of the episode, which is second 0 of that episode's videos"},
        {"name": "tasks", "path": tasks, "join": "frames on task_index"},
    ]
    example = (f"SELECT v.video_id, v.camera, e.* FROM '{episodes}' e "
               "JOIN read_parquet('<the videos link>') v USING (episode_index)")
    return _guide(repo, revision, f"lerobot {version}".strip(), tables, example)


def _reader(paths: list[str]) -> str:
    """The DuckDB call that reads these files, each row with the file it came from."""
    name = paths[0].lower()
    function = "read_parquet" if name.endswith(".parquet") else \
        "read_csv" if name.endswith((".csv", ".tsv")) else "read_json_auto"
    listed = "[" + ", ".join("'" + p.replace("'", "''") + "'" for p in paths) + "]"
    return f"{function}({listed}, filename = true)"


def _mapping_join(base: str, paths: list[str], key: str) -> str:
    """A query that joins a metadata table, read in place from every one of its
    files, to ``videos``: the key names a video file beside the table's file."""
    quoted = '"' + key.replace('"', '""') + '"'
    folder = f"regexp_replace(replace(m.filename, '{base}/', ''), '/?[^/]+$', '')"
    return (f"SELECT v.video_id, m.* FROM {_reader(paths)} m "
            f"JOIN read_parquet('<the videos link>') v "
            f"ON v.source_path = concat_ws('/', nullif({folder}, ''), m.{quoted})")


def mapping_guide(repo: str, revision: Optional[str], mapping: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The query guide of a Hub dataset whose tables came in through an import
    mapping (a metadata file beside the videos). None when it maps no tables."""
    base = base_path(repo, revision)
    tables = []
    for t in mapping.get("tables") or []:
        files = [f for f in t.get("files") or [] if isinstance(f, str)]
        if not files or not t.get("name"):
            continue
        paths = [f"{base}/{f.lstrip('/')}" for f in files]
        key = t.get("key")
        table = {"name": t["name"], "path": paths[0] if len(paths) == 1 else paths,
                 "format": t.get("format"),
                 "join": (f"column {key!r} names a row's video file, relative to the table's folder: "
                          "match it against videos.source_path") if key else "not linked to videos"}
        if key:
            # Ready to run: every file of the table, since a collection's videos may be in any of them.
            table["query"] = _mapping_join(base, paths, key)
        tables.append(table)
    if not tables:
        return None
    first = next((t for t in tables if t.get("query")), tables[0])
    path = first["path"] if isinstance(first["path"], str) else first["path"][0]
    example = first.get("query") or f"SELECT * FROM '{path}' LIMIT 5"
    return _guide(repo, revision, f"files ({mapping.get('preset') or 'custom'} mapping)", tables, example)


def source_columns(file_rec: dict[str, Any], revisions: Optional[dict[str, Optional[str]]] = None) -> dict[str, Any]:
    """Where one video came from, as the ``videos`` table's source columns. A
    video with no Hub source has them empty."""
    parsed = hub_repo(file_rec.get("source_uri"))
    span = file_rec.get("source_span") or [None, None]
    if parsed is None:
        return dict.fromkeys(SOURCE_COLUMNS)
    repo, in_uri, path = parsed
    revision = file_rec.get("source_revision") or in_uri or (revisions or {}).get(repo)
    return {"source_repo": repo, "source_revision": revision, "source_path": path or None,
            "source_start_s": span[0] if len(span) == 2 else None,
            "source_end_s": span[1] if len(span) == 2 else None}
