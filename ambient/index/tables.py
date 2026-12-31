"""A collection's tables: its videos' metadata and the tables a dataset ships
with (episodes, per-frame values), in one DuckDB file per collection that
callers query with SQL.

The file is built from the sources and can be rebuilt at any time; nothing is
edited in it. Queries run in a separate process with an empty environment on a
read-only file with file and network access switched off (``tables_worker``).
"""
from __future__ import annotations

import glob as globlib
import json
import logging
import os
import re
import subprocess
import sys
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Optional

log = logging.getLogger(__name__)

try:
    # On the importing thread, not first inside a worker thread: a build runs in
    # worker threads, and pyarrow first imported in one that later ends makes the
    # next thread's build crash the process.
    import pyarrow  # noqa: F401
except ImportError:     # the `index` extra is not installed; available() says so
    pass

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tables_worker.py")
MAX_FRAME_FILES = 2000
_NAME = re.compile(r"[^A-Za-z0-9_]+")


class TablesError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def available() -> bool:
    try:
        import duckdb  # noqa: F401
        return True
    except ImportError:
        return False


@dataclass
class DatasetFiles:
    """What one dataset ships with: its episode rows and per-frame Parquet files."""
    name: str
    episodes: list[dict] = field(default_factory=list)
    frame_files: list[str] = field(default_factory=list)
    frames_skipped: Optional[str] = None     # why the frames table was left out


@dataclass
class MappedTable:
    """A table a dataset ships with, loaded whole. ``links`` gives the video in
    this collection for a value of ``key`` (the column naming a row's video)."""
    name: str
    reader: str                               # a DuckDB table function call over local files
    key: Optional[str] = None
    links: dict[str, str] = field(default_factory=dict)
    source: str = ""
    key_folder: bool = False                  # links are keyed by the row's ``folder`` column, chr(31), then key


# Names our own output's files take (see ``own_tables``). A dataset's table with
# one of them is loaded as ``dataset_<name>``, so neither file replaces the other.
RESERVED_TABLES = ("segments", "annotations")


def column_name(name: str) -> str:
    """A dataset column as a plain SQL name: ``next.reward`` -> ``next_reward``."""
    out = _NAME.sub("_", str(name)).strip("_").lower() or "col"
    return f"c_{out}" if out[0].isdigit() else out


def _uri_parts(uri: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """(local root, hub repo, revision) for a LeRobot dataset URI."""
    if uri.startswith("hf://"):
        from ambient.index.connectors import HFConnector
        repo, _, revision = HFConnector._repo(uri)
        return None, repo, revision
    from ambient.index.connectors import _local_path
    return _local_path(uri), None, None


def lerobot_dataset_files(uri: str, *, max_frame_bytes: int) -> Optional[DatasetFiles]:
    """The tables of a LeRobot dataset (local or on the Hub), or None when
    ``uri`` is not one. Blocking: call it from a worker thread."""
    from ambient.index.connectors import LeRobotConnector
    root, repo, revision = _uri_parts(uri)
    conn = LeRobotConnector(repo, revision)
    try:
        with open(conn._fetch(root, "meta/info.json")) as fh:
            info = json.load(fh)
    except Exception:  # noqa: BLE001 - not a LeRobot dataset
        return None
    name = repo or os.path.basename(os.path.normpath(root or ""))
    from ambient.index.connectors import lerobot_splits
    split_of = lerobot_splits(info)
    episodes = []
    for ep in conn._episodes(root, info):
        row = {k: v for k, v in ep.items() if not k.startswith(("stats/", "videos/", "meta/", "data/"))}
        split = split_of(int(ep["episode_index"])) if ep.get("episode_index") is not None else None
        episodes.append({**row, "split": split} if split and "split" not in row else row)
    out = DatasetFiles(name=name, episodes=episodes)
    if root:
        files = sorted(globlib.glob(os.path.join(root, "data", "**", "*.parquet"), recursive=True))
    else:
        from huggingface_hub import HfApi
        entries = [e for e in HfApi().list_repo_tree(repo, "data", recursive=True, repo_type="dataset",
                                                     revision=revision)
                   if getattr(e, "path", "").endswith(".parquet")]
        if sum(getattr(e, "size", 0) or 0 for e in entries) > max_frame_bytes or len(entries) > MAX_FRAME_FILES:
            out.frames_skipped = "the per-frame tables are larger than this server loads"
            return out
        files = [conn._fetch(None, e.path) for e in sorted(entries, key=lambda e: e.path)]
    if len(files) > MAX_FRAME_FILES or sum(os.path.getsize(f) for f in files) > max_frame_bytes:
        out.frames_skipped = "the per-frame tables are larger than this server loads"
        return out
    out.frame_files = files
    return out


def _rows_table(db, name: str, rows: list[dict]) -> bool:
    """Create ``name`` from dict rows (columns are the union of keys)."""
    if not rows:
        return False
    import pyarrow as pa
    cols: dict[str, str] = {}
    for r in rows:
        for k in r:
            cols.setdefault(column_name(k), k)
    data = {c: [_plain(r.get(k)) for r in rows] for c, k in cols.items()}
    try:
        tbl = pa.table(data)
    except (pa.ArrowInvalid, pa.ArrowTypeError):   # mixed types in a column: keep it as text
        tbl = pa.table({c: (v if _uniform(v) else [None if x is None else str(x) for x in v])
                        for c, v in data.items()})
    db.register("_rows", tbl)
    db.execute(f'CREATE OR REPLACE TABLE "{name}" AS SELECT * FROM _rows')
    db.unregister("_rows")
    return True


def _plain(v: Any) -> Any:
    return json.dumps(v) if isinstance(v, dict) else v


def _uniform(values: list) -> bool:
    return len({type(v) for v in values if v is not None}) <= 1


def build(out_path: str, videos: list[dict], datasets: list[DatasetFiles],
          mapped: Optional[list[MappedTable]] = None,
          revisions: Optional[dict[str, Optional[str]]] = None) -> list[str]:
    """Write the tables file. ``videos`` are file rows (``video_id``,
    ``filename``, ``duration``, ``metadata``, and where each came from).
    ``revisions`` gives the commit indexed for a Hub repo, for videos that do
    not carry their own. Returns the table names."""
    import duckdb
    from ambient.index.in_place import SOURCE_COLUMNS, source_columns
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tmp = f"{out_path}.{uuid.uuid4().hex[:8]}.part"
    db = duckdb.connect(tmp)
    notes: dict[str, str] = {}
    try:
        own = ("video_id", "filename", "duration_s", *SOURCE_COLUMNS)
        rows = [{"video_id": v.get("video_id"), "filename": v.get("filename"),
                 "duration_s": v.get("duration"), **{k: x for k, x in (v.get("metadata") or {}).items()
                                                      if column_name(k) not in own},
                 **source_columns(v, revisions)}
                for v in videos]
        # No empty columns: none of the source ones when no video came from the Hub,
        # and no start and end when every video is a whole file.
        empty = [c for c in SOURCE_COLUMNS if all(r[c] is None for r in rows)]
        if empty:
            drop = set(SOURCE_COLUMNS) if "source_repo" in empty else set(empty)
            rows = [{k: x for k, x in r.items() if k not in drop} for r in rows]
        if _rows_table(db, "videos", rows):
            notes["videos"] = ("One row per video in this collection, with its metadata. video_id is what "
                               "search and frame tools take. The source_ columns say where the video came from: "
                               "the Hub repo, the commit indexed, the file, and the seconds of it used.")
        ep_rows = [{"dataset": d.name, **ep} for d in datasets for ep in d.episodes]
        if _rows_table(db, "episodes", ep_rows):
            notes["episodes"] = ("One row per episode, as the dataset describes it. Join videos on "
                                 "(dataset, episode_index): an episode has one video per camera.")
        parts, skipped = [], [d.frames_skipped for d in datasets if d.frames_skipped]
        for d in datasets:
            if not d.frame_files:
                continue
            files = "[" + ",".join("'" + f.replace("'", "''") + "'" for f in d.frame_files) + "]"
            names = [r[0] for r in db.execute(f"DESCRIBE SELECT * FROM read_parquet({files}, union_by_name=true)").fetchall()]
            cols = ", ".join(f'"{n}" AS "{column_name(n)}"' for n in names)
            t = ', "timestamp" AS t' if "timestamp" in names else ""
            parts.append(f"SELECT '{d.name.replace(chr(39), chr(39) * 2)}' AS dataset, {cols}{t} "
                         f"FROM read_parquet({files}, union_by_name=true)")
        if parts:
            db.execute("CREATE TABLE frames AS " + " UNION ALL BY NAME ".join(parts))
            notes["frames"] = ("One row per recorded frame. t is seconds from the start of the episode, which "
                               "is second 0 of that episode's videos. Join videos on (dataset, episode_index).")
        for m in mapped or []:
            if m.name in RESERVED_TABLES:
                m = replace(m, name=f"dataset_{m.name}")
            if m.name in notes:
                continue
            names = [r[0] for r in db.execute(f"DESCRIBE SELECT * FROM {m.reader}").fetchall()]
            used: set[str] = {"video_id"}
            cols = []
            for n in names:
                c = column_name(n)
                c = f"source_{c}" if c in used else c
                used.add(c)
                cols.append('t."' + n.replace('"', '""') + f'" AS "{c}"')
            if m.key and m.key in names:
                import pyarrow as pa
                db.register("_links", pa.table({"k": pa.array(list(m.links), pa.string()),
                                                "video_id": pa.array(list(m.links.values()), pa.string())}))
                key = 't."' + m.key.replace('"', '""') + '"'
                prefix = 't."folder" || chr(31) || ' if m.key_folder and "folder" in names else ""
                db.execute(f'CREATE TABLE "{m.name}" AS SELECT l.video_id, {", ".join(cols)} FROM {m.reader} t '
                           f"LEFT JOIN _links l ON {prefix}CAST({key} AS VARCHAR) = l.k")
                db.unregister("_links")
                notes[m.name] = (f"The dataset's own table ({m.source}), as published. video_id is set on rows "
                                 "whose video is in this collection; join videos on it.")
            else:
                db.execute(f'CREATE TABLE "{m.name}" AS SELECT {", ".join(cols)} FROM {m.reader} t')
                notes[m.name] = f"The dataset's own table ({m.source}), as published. It is not linked to videos."
        db.execute("CREATE TABLE _about (table_name VARCHAR, note VARCHAR)")
        for name, note in notes.items():
            if name == "frames" and skipped:
                note += " Some datasets are missing here: " + skipped[0] + "."
            db.execute("INSERT INTO _about VALUES (?, ?)", [name, note])
        db.close()
        os.replace(tmp, out_path)
    except BaseException:
        db.close()
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return list(notes)


def export_parquet(db_path: str, out_dir: str) -> list[dict]:
    """Write every table of a tables file as ``<out_dir>/<table>.parquet``, for
    readers that take Parquet (a browser). Returns one entry per table: ``table``,
    ``file``, ``rows``, ``size_bytes``, ``columns`` (name and type) and ``note``."""
    import duckdb
    os.makedirs(out_dir, exist_ok=True)
    db = duckdb.connect(db_path, read_only=True)
    try:
        names = [r[0] for r in db.execute("SELECT table_name FROM information_schema.tables "
                                          "WHERE table_schema = 'main' ORDER BY table_name").fetchall()]
        notes = dict(db.execute("SELECT table_name, note FROM _about").fetchall()) if "_about" in names else {}
        out = []
        for name in [n for n in notes if n in names] + [n for n in names if n not in notes and n != "_about"]:
            file = f"{name}.parquet"
            path = os.path.join(out_dir, file).replace("'", "''")
            # Small row groups, so a reader that fetches byte ranges can skip most of a large table.
            db.execute(f'COPY "{name}" TO \'{path}\' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 20000)')
            out.append({"table": name, "file": file, "note": notes.get(name),
                        "rows": db.execute(f'SELECT count(*) FROM "{name}"').fetchall()[0][0],
                        "size_bytes": os.path.getsize(os.path.join(out_dir, file)),
                        "columns": [{"name": r[0], "type": r[1]}
                                    for r in db.execute(f'DESCRIBE "{name}"').fetchall()]})
        return out
    finally:
        db.close()


def run(db_path: str, op: str, sql: Optional[str] = None, *, max_rows: int = 500, timeout_s: float = 5.0,
        memory_mb: int = 256) -> dict:
    """Run one request in the worker process. Blocking."""
    req = {"db": db_path, "op": op, "sql": sql, "max_rows": max_rows, "timeout_s": timeout_s,
           "memory_mb": memory_mb}
    try:
        proc = subprocess.run([sys.executable, "-I", WORKER], input=json.dumps(req), capture_output=True,
                              text=True, env={}, timeout=timeout_s + 10, cwd=os.path.dirname(db_path) or "/")
    except subprocess.TimeoutExpired:
        raise TablesError("timeout", "the query took too long and was stopped")
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        log.warning("tables worker failed (exit %s): %s", proc.returncode, proc.stderr[-500:])
        raise TablesError("query_failed", "the query could not be run")
    if "error" in out:
        raise TablesError(out.get("code") or "query_failed", out["error"])
    return out
