"""Import mappings: how a dataset's files become videos, fields and tables.

A dataset is video files, tables, and links between the two. A mapping is a
small document that states the links:

    {"version": 1, "preset": "video_folder",
     "videos": {"pattern": "{split}/{label}"},            # folder names as fields
     "tables": [{"name": "metadata", "files": ["metadata.csv"], "format": "csv",
                 "key": "file_name",                      # the column naming a row's video
                 "promote": {"domain": "domain"}}]}       # column -> field on the video

``propose`` reads a source and suggests one (a known layout, or inferred from
the files); ``resolve`` applies one and reports what matched. A proposal is
only ever a suggestion: an import applies a mapping when the caller sends it
back, so a wrong guess cannot attach labels to videos on its own.

Presets: ``lerobot`` (read by its own connector), ``video_folder`` (the Hub's
metadata.csv / metadata.jsonl convention), ``folders`` (labels from folder
names), ``inferred`` (a table whose column was found to name the videos),
``files`` (plain videos, nothing else), ``custom`` (written by hand).
"""
from __future__ import annotations

import glob as globlib
import os
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ambient.index.tables import column_name

VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi")
TABLE_FORMATS = {".csv": "csv", ".tsv": "csv", ".jsonl": "jsonl", ".ndjson": "jsonl", ".parquet": "parquet"}
PRESETS = ("lerobot", "video_folder", "folders", "inferred", "files", "custom")
SPLITS = {"train", "training", "val", "valid", "validation", "test", "testing", "dev", "eval"}
# Fields the engine sets itself on every video.
RESERVED = {"video_id", "filename", "duration_s", "path", "dataset"}
MAX_TABLE_FILES = 200
MAX_KEYS = 200_000
MIN_MATCH = 0.5
_FIELD = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SHARD = re.compile(r"-\d+-of-\d+$")
_NAME_OK = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SEP = chr(31)          # joins a table file's folder to a key value, for tables read from several folders
_PATHLIKE = re.compile(r"\.(mp4|mov|mkv|webm|avi|jpg|jpeg|png|gif|webp|wav|mp3|json|txt|npy|pt)$", re.I)


class MappingError(ValueError):
    pass


@dataclass
class Listing:
    """A source's files: every relative path with its size, and a way to get one
    as a local file. ``label`` names the dataset (a Hub repo id or a folder)."""
    label: str
    base_uri: str                       # prefix that turns a relative path into a source URI
    files: dict[str, Optional[int]]     # relative path -> size in bytes (None when unknown)
    fetch: Callable[[str], str]
    source_type: str = "file"
    etags: dict[str, str] = field(default_factory=dict)
    complete: bool = True               # False when a preview stopped listing early

    @property
    def videos(self) -> list[str]:
        return sorted(f for f in self.files if f.lower().endswith(VIDEO_EXTS))


def local_listing(root: str) -> Listing:
    root = os.path.abspath(root)
    files: dict[str, Optional[int]] = {}
    etags: dict[str, str] = {}
    for p in globlib.glob(os.path.join(root, "**", "*"), recursive=True):
        if os.path.isfile(p):
            st = os.stat(p)
            rel = os.path.relpath(p, root).replace(os.sep, "/")
            files[rel] = st.st_size
            etags[rel] = f"{st.st_size}-{int(st.st_mtime)}"
    return Listing(label=os.path.basename(root.rstrip("/")), base_uri=f"file://{root}", files=files,
                   fetch=lambda rel: os.path.join(root, rel), source_type="file", etags=etags)


def hub_listing(repo: str, sub: str = "", revision: Optional[str] = None, *,
                max_files: Optional[int] = None, seconds: Optional[float] = None) -> Listing:
    """A Hub dataset repository (blocking: call from a worker thread). With
    ``max_files`` or ``seconds`` the listing stops there (a preview of a very
    large repo), and ``complete`` says whether it got every file."""
    from huggingface_hub import hf_hub_download
    from ambient.index.connectors import _hf_api
    files: dict[str, Optional[int]] = {}
    deadline = time.monotonic() + seconds if seconds else None
    complete = True
    sub = sub.rstrip("/")
    if sub.lower().endswith(VIDEO_EXTS):
        files, entries = {sub: None}, []          # one video
    else:
        entries = _hf_api().list_repo_tree(repo, path_in_repo=sub or None, recursive=True,
                                           repo_type="dataset", revision=revision)
    for e in entries:
        path = getattr(e, "path", "")
        if getattr(e, "size", None) is not None:      # folders have no size
            files[path] = getattr(e, "size", None)
        if (max_files and len(files) >= max_files) or (deadline and time.monotonic() > deadline):
            complete = False
            break
    return Listing(label=repo, base_uri=f"hf://datasets/{repo}", files=files, source_type="hf",
                   complete=complete,
                   fetch=lambda rel: hf_hub_download(repo, rel, repo_type="dataset", revision=revision))


# ---------------------------------------------------------------- validation
def validate(mapping: Any) -> dict:
    """A mapping as the engine uses it, or ``MappingError`` saying what is wrong."""
    if not isinstance(mapping, dict):
        raise MappingError("mapping must be an object")
    preset = mapping.get("preset") or "custom"
    if preset not in PRESETS:
        raise MappingError(f"mapping.preset must be one of {', '.join(PRESETS)}")
    videos = mapping.get("videos") or {}
    if not isinstance(videos, dict):
        raise MappingError("mapping.videos must be an object")
    pattern = videos.get("pattern")
    if pattern is not None:
        if not isinstance(pattern, str) or not pattern.strip("/"):
            raise MappingError("mapping.videos.pattern must be text like '{split}/{label}'")
        for part in pattern.strip("/").split("/"):
            if part != "*" and not _FIELD.fullmatch(part):
                raise MappingError("each part of mapping.videos.pattern is a {field} or *")
        for name in _FIELD.findall(pattern):
            if column_name(name) in RESERVED:
                raise MappingError(f"'{name}' is a field the engine sets itself; pick another name")
    levels = videos.get("levels")
    if levels is not None:
        if (not isinstance(levels, list) or not levels or len(levels) > 8
                or not all(isinstance(x, str) and (x == "*" or _NAME_OK.fullmatch(x)) for x in levels)):
            raise MappingError("mapping.videos.levels is a list of field names (or *), one per folder level")
        if pattern is not None:
            raise MappingError("mapping.videos takes levels or pattern, not both")
        for name in levels:
            if name != "*" and column_name(name) in RESERVED:
                raise MappingError(f"'{name}' is a field the engine sets itself; pick another name")
        levels = [x if x == "*" else column_name(x) for x in levels]
        if all(x == "*" for x in levels):
            levels = None
    tables = mapping.get("tables") or []
    if not isinstance(tables, list):
        raise MappingError("mapping.tables must be a list")
    out_tables, seen = [], set()
    for t in tables:
        if not isinstance(t, dict) or not isinstance(t.get("files"), list) or not t["files"]:
            raise MappingError("each mapping table needs files (a list of paths)")
        if not all(isinstance(f, str) and f and ".." not in f.split("/") and not f.startswith("/")
                   for f in t["files"]):
            raise MappingError("mapping table files are paths inside the source")
        fmt = t.get("format") or TABLE_FORMATS.get(os.path.splitext(t["files"][0])[1].lower())
        if fmt not in ("csv", "jsonl", "parquet"):
            raise MappingError("mapping table format must be csv, jsonl or parquet")
        name = column_name(t.get("name") or os.path.splitext(os.path.basename(t["files"][0]))[0])
        if name in ("videos", "episodes", "frames") or name.startswith("_"):
            name = f"dataset_{name.lstrip('_')}"
        if name in seen:
            raise MappingError(f"two mapping tables are named {name}")
        seen.add(name)
        key = t.get("key")
        if key is not None and not isinstance(key, str):
            raise MappingError("mapping table key must be a column name")
        promote = t.get("promote") or {}
        if not isinstance(promote, dict) or not all(isinstance(k, str) and isinstance(v, str) and v
                                                    for k, v in promote.items()):
            raise MappingError("mapping table promote maps a column name to a field name")
        if promote and not key:
            raise MappingError("promote needs key: the column that names each row's video")
        clean = {}
        for col, fld in promote.items():
            fld = column_name(fld)
            if fld in RESERVED:
                raise MappingError(f"'{fld}' is a field the engine sets itself; pick another name for {col}")
            clean[col] = fld
        out_tables.append({"name": name, "files": list(t["files"]), "format": fmt, "key": key, "promote": clean,
                           "split_from_files": bool(t.get("split_from_files")),
                           "folder_column": bool(t.get("folder_column"))})
    out_videos = {"pattern": pattern.strip("/")} if pattern else {"levels": levels} if levels else {}
    return {"version": 1, "preset": preset, "videos": out_videos, "tables": out_tables}


# ------------------------------------------------------------------- reading
def _reader(fmt: str, paths: list[str]) -> str:
    files = "[" + ",".join("'" + p.replace("'", "''") + "'" for p in paths) + "]"
    if fmt == "parquet":
        return f"read_parquet({files}, union_by_name=true)"
    if fmt == "jsonl":
        return f"read_json_auto({files}, format='newline_delimited', union_by_name=true)"
    return f"read_csv_auto({files}, union_by_name=true, header=true)"


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def file_split(path: str) -> Optional[str]:
    """The split a table file holds, from its name: ``train-00000-of-00002.parquet``
    and ``test.csv`` are train and test; ``metadata.csv`` is none."""
    stem = _SHARD.sub("", os.path.splitext(os.path.basename(path))[0])
    first = re.split(r"[-_.]", stem, maxsplit=1)[0]
    return first.lower() if first.lower() in SPLITS else None


def table_source(fmt: str, paths: list[str], extras: Optional[list[dict]] = None) -> str:
    """A DuckDB relation over a table's files. ``extras`` (one dict per path)
    adds columns that say where a row came from: its file's ``split`` and/or
    ``folder``."""
    if not extras or not any(extras):
        return _reader(fmt, paths)
    names = sorted({k for e in extras for k in e})
    groups: dict[tuple, list[str]] = {}
    for p, e in zip(paths, extras):
        groups.setdefault(tuple(e.get(k) for k in names), []).append(p)
    parts = []
    for values, ps in groups.items():
        cols = ", ".join(("NULL::VARCHAR" if v is None else "'" + str(v).replace("'", "''") + "'") + f" AS {_q(k)}"
                         for k, v in zip(names, values))
        parts.append(f"SELECT {cols}, * FROM {_reader(fmt, ps)}")
    return "(" + " UNION ALL BY NAME ".join(parts) + ")"


def _extras(t: dict) -> Optional[list[dict]]:
    """The where-from columns a mapping table asks for, per file."""
    if not (t.get("split_from_files") or t.get("folder_column")):
        return None
    return [{**({"split": file_split(f)} if t.get("split_from_files") else {}),
             **({"folder": os.path.dirname(f)} if t.get("folder_column") else {})} for f in t["files"]]


def _folder_sql(t: dict) -> str:
    """SQL for the folder a row's file sits in: key values are read relative to it."""
    if t.get("folder_column"):
        return _q("folder")
    return "'" + os.path.dirname(t["files"][0]).replace("'", "''") + "'"


class _VideoIndex:
    """Find the video file a table value points at: a path from the source's
    root or from the table's folder, a bare file name, or a name without its
    extension (only when that is unambiguous)."""

    def __init__(self, videos: list[str]) -> None:
        self.paths = set(videos)
        names, stems = Counter(os.path.basename(v) for v in videos), Counter(
            os.path.splitext(os.path.basename(v))[0] for v in videos)
        self.by_name = {os.path.basename(v): v for v in videos if names[os.path.basename(v)] == 1}
        self.by_stem = {os.path.splitext(os.path.basename(v))[0]: v for v in videos
                        if stems[os.path.splitext(os.path.basename(v))[0]] == 1}

    def find(self, value: Any, table_dir: str = "") -> Optional[str]:
        if value is None:
            return None
        v = str(value).strip().replace("\\", "/")
        if not v:
            return None
        v = v[2:] if v.startswith("./") else v.lstrip("/")
        if v in self.paths:
            return v
        if table_dir and f"{table_dir}/{v}" in self.paths:
            return f"{table_dir}/{v}"
        return self.by_name.get(os.path.basename(v)) or self.by_stem.get(v)


def _table_groups(listing: Listing) -> list[dict]:
    """Table files grouped into tables: files of one format in one folder are
    one table (a split across shards), named after the file or the folder."""
    groups: dict[tuple[str, str], list[str]] = {}
    for f in sorted(listing.files):
        fmt = TABLE_FORMATS.get(os.path.splitext(f)[1].lower())
        if fmt and not f.startswith(("meta/", ".")) and "/." not in f:
            groups.setdefault((os.path.dirname(f), fmt), []).append(f)
    out, used = [], set()
    for (folder, fmt), files in groups.items():
        if len(files) > MAX_TABLE_FILES:
            continue
        # "test-00000-of-00001" is a shard of a split, not a name: such a file is
        # called after its folder, or the dataset.
        stem = _SHARD.sub("", os.path.splitext(os.path.basename(files[0]))[0])
        if len(files) == 1 and stem.lower() not in SPLITS | {"data", ""}:
            name = stem
        else:
            name = os.path.basename(folder) or listing.label.split("/")[-1]
        name = column_name(name)
        if name in ("videos", "episodes", "frames"):
            name = f"dataset_{name}"
        while name in used:
            name += "_2"
        used.add(name)
        out.append({"name": name, "files": files, "format": fmt})
    return out


def _columns(db, src: str) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in db.execute(f"DESCRIBE SELECT * FROM {src}").fetchall()]


def _is_text(t: str) -> bool:
    return t.upper().startswith(("VARCHAR", "TEXT"))


def _is_scalar(t: str) -> bool:
    t = t.upper()
    return not (t.endswith("]") or t.startswith(("STRUCT", "MAP", "UNION", "BLOB", "LIST")))


def _find_key(db, src: str, cols: list[tuple[str, str]], index: _VideoIndex, folder_sql: str
              ) -> tuple[Optional[str], float]:
    """The text column whose values best name video files, with the share of
    its distinct values that do."""
    best, best_share = None, 0.0
    for name, typ in cols:
        if not _is_text(typ) or name == "folder" and folder_sql == _q("folder"):
            continue
        values = db.execute(f"SELECT DISTINCT {folder_sql}, {_q(name)} FROM {src} "
                            f"WHERE {_q(name)} IS NOT NULL LIMIT 5000").fetchall()
        if not values:
            continue
        share = sum(1 for d, v in values if index.find(v, d or "")) / len(values)
        # A tie goes to the column that looks like a file reference.
        if share > best_share or (share == best_share and share > 0 and name.lower() in ("file_name", "path", "video")):
            best, best_share = name, share
    return best, best_share


def _promotable(db, src: str, cols: list[tuple[str, str]], key: str, folder_sql: str) -> dict[str, str]:
    """Columns worth filtering videos by: the same value on all of a video's
    rows, shared by several videos, and neither a file path nor free text."""
    k = f"({folder_sql} || chr(31) || CAST({_q(key)} AS VARCHAR))"
    n_keys = db.execute(f"SELECT count(DISTINCT {k}) FROM {src} WHERE {_q(key)} IS NOT NULL").fetchone()[0]
    out: dict[str, str] = {}
    for name, typ in cols:
        if name == key or not _is_scalar(typ) or name == "folder" and folder_sql == _q("folder"):
            continue
        c = _q(name)
        per_key, distinct = db.execute(
            f"SELECT max(n), (SELECT count(DISTINCT {c}) FROM {src}) FROM "
            f"(SELECT count(DISTINCT {c}) AS n FROM {src} WHERE {_q(key)} IS NOT NULL GROUP BY {k})").fetchone()
        if per_key is None or per_key > 1 or distinct == 0:
            continue
        # Different for (nearly) every video: an id, a caption, a prompt.
        if n_keys > 1 and distinct >= n_keys or n_keys >= 4 and distinct > n_keys / 2:
            continue
        if _is_text(typ):
            length, sample = db.execute(f"SELECT avg(length({c})), any_value({c}) FROM {src} "
                                        f"WHERE {c} IS NOT NULL").fetchone()
            if (length or 0) > 60 or _PATHLIKE.search(str(sample or "")):
                continue
        fld = column_name(name)
        out[name] = f"source_{fld}" if fld in RESERVED else fld
    return out


def _dirs(path: str) -> list[str]:
    d = os.path.dirname(path)
    return d.split("/") if d else []


def _folder_levels(videos: list[str]) -> Optional[list[str]]:
    """Field names for the folder levels videos sit under: a ``split`` level
    (train/val/test folders), then ``group`` (the folder that sorts videos into
    kinds), then ``variant`` (sub-folders of a group). Videos need not sit at
    one depth. None when folders say nothing."""
    dirs = [_dirs(v) for v in videos]
    if len(videos) < 2:
        return None
    levels: list[str] = []
    i = 0
    # A wrapper every video shares ("videos/", "data/") names nothing.
    while all(len(d) > i for d in dirs) and len({d[i] for d in dirs}) == 1 \
            and dirs[0][i].lower() not in SPLITS and i < 4:
        levels.append("*")
        i += 1
    at = lambda n: {d[n] for d in dirs if len(d) > n}       # noqa: E731
    if at(i) and {v.lower() for v in at(i)} <= SPLITS:
        levels.append("split")
        i += 1
    values = at(i)
    if 1 < len(values) < len(videos):
        levels.append("group")
        i += 1
        children: dict[tuple, set] = {}
        for d in dirs:
            if len(d) > i:
                children.setdefault(tuple(d[:i]), set()).add(d[i])
        if any(len(c) > 1 for c in children.values()) and len(at(i)) < len(videos) / 2:
            levels.append("variant")
    return levels if any(x != "*" for x in levels) else None


def _folder_pattern(videos: list[str]) -> Optional[str]:
    """Field names for the folders videos sit in, when every video is at the
    same depth and a level has few enough values to be a label."""
    dirs = [os.path.dirname(v).split("/") if os.path.dirname(v) else [] for v in videos]
    depth = len(dirs[0]) if dirs else 0
    if depth == 0 or any(len(d) != depth for d in dirs) or len(videos) < 2:
        return None
    parts, named = [], False
    for level in range(depth):
        values = {d[level] for d in dirs}
        last = level == depth - 1
        if values and {v.lower() for v in values} <= SPLITS:
            parts.append("{split}")
            named = True
        elif len(values) > 1 and len(values) < len(videos):
            parts.append("{label}" if last and "{label}" not in parts else f"{{folder_{level + 1}}}")
            named = True
        else:
            parts.append("*")
    return "/".join(parts) if named else None


def _merge_same_tables(listing: Listing, groups: list[dict], db) -> list[dict]:
    """One table for files that are the same table kept in several folders
    (a ``metadata.jsonl`` per folder): same file name, same columns. Its rows
    get a ``folder`` column."""
    buckets: dict[tuple[str, str], list[dict]] = {}
    for g in groups:
        if len(g["files"]) == 1:
            buckets.setdefault((os.path.basename(g["files"][0]), g["format"]), []).append(g)
    out = [g for g in groups if len(g["files"]) != 1]
    for (base, fmt), same in buckets.items():
        merged = False
        if len(same) > 1:
            try:
                cols = [tuple(c for c, _ in _columns(db, _reader(fmt, [listing.fetch(g["files"][0])])))
                        for g in same]
                merged = len(set(cols)) == 1 and "folder" not in {column_name(c) for c in cols[0]}
            except Exception:  # noqa: BLE001 - left apart; each is reported on its own
                merged = False
        if merged:
            name = column_name(os.path.splitext(base)[0])
            out.append({"name": f"dataset_{name}" if name in ("videos", "episodes", "frames") else name,
                        "files": [g["files"][0] for g in same], "format": fmt, "folder_column": True})
        else:
            out.extend(same)
    used: set[str] = set()
    for g in sorted(out, key=lambda g: g["files"][0]):
        base = g["name"].removesuffix("_2")
        g["name"] = base
        while g["name"] in used:
            g["name"] += "_2"
        used.add(g["name"])
    return sorted(out, key=lambda g: g["files"][0])


def propose(listing: Listing) -> dict:
    """Suggest a mapping for a source, with ``notes`` on what was and was not
    understood. Blocking (reads table files): call from a worker thread."""
    notes: list[str] = []
    if "meta/info.json" in listing.files:
        return {"version": 1, "preset": "lerobot", "videos": {}, "tables": [],
                "notes": ["LeRobot dataset: episodes, cameras and tasks are read from its own files."]}
    videos = listing.videos
    index = _VideoIndex(videos)
    tables: list[dict] = []
    preset = "files"
    groups = _table_groups(listing)
    if groups and videos:
        import duckdb
        db = duckdb.connect()
        try:
            for g in _merge_same_tables(listing, groups, db):
                try:
                    paths = [listing.fetch(f) for f in g["files"]]
                    cols = _columns(db, _reader(g["format"], paths))
                    # Files named after splits: keep which one each row came from,
                    # unless the table already says.
                    g["split_from_files"] = (any(file_split(f) for f in g["files"])
                                             and "split" not in {column_name(c) for c, _ in cols})
                    g.setdefault("folder_column", False)
                    src = table_source(g["format"], paths, _extras(g))
                    cols = _columns(db, src)
                except Exception as exc:  # noqa: BLE001 - an unreadable file is left out
                    notes.append(f"{g['files'][0]} could not be read as a table ({type(exc).__name__}).")
                    continue
                if any(t.upper().startswith("STRUCT") and "bytes" in t.lower() for _, t in cols):
                    notes.append(f"{g['name']}: videos stored inside the table are not imported yet.")
                key, share = _find_key(db, src, cols, index, _folder_sql(g))
                if key is None or share < MIN_MATCH:
                    tables.append({**g, "key": None, "promote": {}})
                    continue
                convention = (os.path.splitext(os.path.basename(g["files"][0]))[0] == "metadata"
                              and key == "file_name")
                preset = "video_folder" if convention and preset != "inferred" else "inferred"
                tables.append({**g, "key": key, "promote": _promotable(db, src, cols, key, _folder_sql(g))})
        finally:
            db.close()
    elif groups:
        notes.append("This source has tables but no video files (videos may be links or inside archives).")
    levels = _folder_levels(videos)
    if levels:
        preset = "folders" if not any(t.get("key") for t in tables) else preset
    if not videos:
        notes.append("No video files were found.")
    unread = Counter(os.path.splitext(f)[1].lower() for f in listing.files
                     if os.path.splitext(f)[1].lower() in (".json", ".txt", ".zip", ".tar", ".gz")
                     and not f.startswith(("meta/", ".")) and os.path.basename(f).lower() not in ("readme.txt",))
    if unread and videos:
        notes.append("Not read yet: " + ", ".join(f"{n} {ext} file{'s' if n != 1 else ''}"
                                                   for ext, n in sorted(unread.items())) + ".")
    return {"version": 1, "preset": preset, "videos": {"levels": levels} if levels else {},
            "tables": tables, "notes": notes}


# ------------------------------------------------------------------ resolving
@dataclass
class TableSpec:
    name: str
    format: str
    paths: list[str]                       # local files
    key: Optional[str] = None
    # Key value -> video path in the source. With ``key_folder`` the key value
    # is prefixed by the row's folder and chr(31), as the same value can name
    # different videos in different folders.
    links: dict[str, str] = field(default_factory=dict)
    source: str = ""
    extras: Optional[list[dict]] = None    # per path: the where-from columns rows carry
    key_folder: bool = False

    @property
    def reader(self) -> str:
        return table_source(self.format, self.paths, self.extras)


@dataclass
class Resolved:
    videos: list[tuple[str, dict]]         # (path in the source, fields from the mapping)
    tables: list[TableSpec]
    report: dict[str, Any]


def _pattern_fields(pattern: str, path: str) -> dict[str, str]:
    parts, dirs = pattern.split("/"), _dirs(path)
    if len(parts) != len(dirs):
        return {}
    return {column_name(m.group(1)): d for p, d in zip(parts, dirs) if (m := _FIELD.fullmatch(p))}


def _level_fields(levels: list[str], videos: list[str]) -> dict[str, dict]:
    """Fields from folder levels. A video gets as many as it has folders for,
    and a folder with no siblings (a lone ``videos/`` inside a group) names
    nothing."""
    children: dict[tuple, set] = {}
    for v in videos:
        d = _dirs(v)
        for i in range(len(d)):
            children.setdefault(tuple(d[:i]), set()).add(d[i])
    out: dict[str, dict] = {}
    for v in videos:
        d, got = _dirs(v), {}
        for i, name in enumerate(levels):
            if name == "*" or i >= len(d):
                continue
            if i > 0 and levels[i - 1] != "*" and len(children[tuple(d[:i])]) == 1:
                continue
            got[name] = d[i]
        out[v] = got
    return out


def _cell(value: Any) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    return text if len(text) <= 160 else text[:157] + "…"


def resolve(mapping: dict, listing: Listing) -> Resolved:
    """Apply a mapping to a source: every video with the fields it gets, the
    tables to load, and a report of what matched. Blocking."""
    mapping = validate(mapping)
    videos = listing.videos
    index = _VideoIndex(videos)
    fields: dict[str, dict] = {v: {} for v in videos}
    pattern = (mapping.get("videos") or {}).get("pattern")
    levels = (mapping.get("videos") or {}).get("levels")
    unplaced = 0
    if pattern:
        for v in videos:
            got = _pattern_fields(pattern, v)
            unplaced += 0 if got else 1
            fields[v].update(got)
    elif levels:
        for v, got in _level_fields(levels, videos).items():
            fields[v].update(got)
    folder_fields = {v: dict(f) for v, f in fields.items()}
    specs: list[TableSpec] = []
    table_reports: list[dict] = []
    labelled: set[str] = set()
    # Per group: rows that name no video, and a few rows of its table to look at.
    unmatched_by_folder: dict[str, list[str]] = {}
    samples: dict[str, dict] = {}
    if mapping["tables"]:
        import duckdb
        db = duckdb.connect()
        try:
            for t in mapping["tables"]:
                missing = [f for f in t["files"] if f not in listing.files]
                if missing:
                    raise MappingError(f"the source has no file {missing[0]}")
                paths = [listing.fetch(f) for f in t["files"]]
                extras = _extras(t)
                src = table_source(t["format"], paths, extras)
                try:
                    cols = _columns(db, src)
                except Exception as exc:  # noqa: BLE001
                    raise MappingError(f"{t['files'][0]} could not be read as {t['format']}: {exc}") from exc
                names = [c for c, _ in cols]
                rows = db.execute(f"SELECT count(*) FROM {src}").fetchone()[0]
                spec = TableSpec(name=t["name"], format=t["format"], paths=paths, key=t["key"], extras=extras,
                                 key_folder=bool(t["folder_column"]),
                                 source=t["files"][0] if len(t["files"]) == 1
                                 else f"{len(t['files'])} files named {os.path.basename(t['files'][0])}"
                                 if t["folder_column"] else os.path.dirname(t["files"][0]))
                rep: dict[str, Any] = {"name": t["name"], "files": len(t["files"]), "format": t["format"],
                                       "paths": t["files"][:20],
                                       "rows": rows, "columns": [{"name": c, "type": ty} for c, ty in cols],
                                       "key": t["key"], "promote": t["promote"],
                                       "splits": sorted({e["split"] for e in extras or [] if e.get("split")})}
                if t["key"]:
                    if t["key"] not in names:
                        raise MappingError(f"table {t['name']} has no column {t['key']}")
                    for col in t["promote"]:
                        if col not in names:
                            raise MappingError(f"table {t['name']} has no column {col}")
                    k, fsql = _q(t["key"]), _folder_sql(t)
                    picks = "".join(f", any_value({_q(c)})" for c in t["promote"])
                    by_key = db.execute(f"SELECT {fsql}, {k}, count(*){picks} FROM {src} WHERE {k} IS NOT NULL "
                                        f"GROUP BY 1, 2 LIMIT {MAX_KEYS}").fetchall()
                    matched_rows, unmatched, seen = 0, [], set()
                    for row in by_key:
                        folder = row[0] or ""
                        path = index.find(row[1], folder)
                        if path is None:
                            unmatched.append(str(row[1]))
                            unmatched_by_folder.setdefault(folder, []).append(str(row[1]))
                            continue
                        matched_rows += row[2]
                        seen.add(path)
                        spec.links[f"{folder}{_SEP}{row[1]}" if spec.key_folder else str(row[1])] = path
                        for (col, fld), value in zip(t["promote"].items(), row[3:]):
                            if value is not None:
                                fields[path][fld] = value if isinstance(value, (str, int, float, bool)) \
                                    else str(value)
                    labelled |= seen
                    rep.update({"rows_matched": matched_rows, "rows_unmatched": rows - matched_rows,
                                "videos_matched": len(seen), "videos_without_rows": len(videos) - len(seen),
                                "unmatched_sample": unmatched[:5]})
                    show = [c for c, ty in cols if _is_scalar(ty) and not (c == "folder" and spec.key_folder)][:6]
                    for folder in sorted({r[0] or "" for r in by_key}):
                        where = f"WHERE {fsql} = ?" if spec.key_folder else ""
                        got = db.execute(f"SELECT {', '.join(_q(c) for c in show)} FROM {src} {where} LIMIT 3",
                                         [folder] if spec.key_folder else []).fetchall()
                        samples.setdefault(folder, {"table": t["name"], "columns": show,
                                                    "rows": [[_cell(x) for x in r] for r in got]})
                specs.append(spec)
                table_reports.append(rep)
        finally:
            db.close()
    report: dict[str, Any] = {"videos_found": len(videos), "videos_labelled": len(labelled),
                              "tables": table_reports}
    if pattern:
        report["videos_outside_pattern"] = unplaced
    # What every video would carry, counted over the whole source.
    summary: dict[str, Counter] = {}
    for v in videos:
        for name, value in fields[v].items():
            summary.setdefault(name, Counter())[str(value)] += 1
    report["fields"] = {name: {"distinct": len(c), "videos": sum(c.values()),
                               "from": "folder" if any(name in f for f in folder_fields.values()) else "table",
                               "values": [{"value": x, "count": n} for x, n in c.most_common(6)]}
                        for name, c in sorted(summary.items())}
    report["splits"] = dict(sorted((summary.get("split") or Counter()).items()))
    # The folders that sort the videos into kinds, with what each one has.
    groups: dict[str, dict] = {}
    for v in videos:
        f = fields[v]
        if "group" not in folder_fields[v]:
            continue
        g = groups.setdefault(f["group"], {"name": f["group"], "videos": 0, "labelled": 0, "variants": set(),
                                           "splits": Counter(), "folders": set()})
        g["videos"] += 1
        g["labelled"] += 1 if v in labelled else 0
        g["folders"].add(os.path.dirname(v))
        if folder_fields[v].get("variant"):
            g["variants"].add(folder_fields[v]["variant"])
        if f.get("split"):
            g["splits"][str(f["split"])] += 1
    out_groups = []
    for name in sorted(groups):
        g = groups[name]
        inside = lambda folder: any(d == folder or d.startswith(folder + "/") for d in g["folders"]) \
            if folder else False                                                        # noqa: E731
        missing = [x for folder, xs in unmatched_by_folder.items() if inside(folder) for x in xs]
        sample = next((smp for folder, smp in samples.items() if inside(folder)), None)
        out_groups.append({"name": name, "videos": g["videos"], "labelled": g["labelled"],
                           "variants": sorted(g["variants"]), "splits": dict(sorted(g["splits"].items())),
                           "rows_unmatched": len(missing), "unmatched_sample": missing[:3], "sample": sample})
    report["groups"] = out_groups
    return Resolved(videos=[(v, fields[v]) for v in videos], tables=specs, report=report)
