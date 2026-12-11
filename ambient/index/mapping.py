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


def hub_listing(repo: str, sub: str = "", revision: Optional[str] = None) -> Listing:
    """A Hub dataset repository (blocking: call from a worker thread)."""
    from huggingface_hub import HfApi, hf_hub_download
    files: dict[str, Optional[int]] = {}
    for e in HfApi().list_repo_tree(repo, recursive=True, repo_type="dataset", revision=revision):
        path = getattr(e, "path", "")
        if hasattr(e, "size") and (not sub or path.startswith(sub.rstrip("/") + "/") or path == sub):
            files[path] = getattr(e, "size", None)
    return Listing(label=repo, base_uri=f"hf://datasets/{repo}", files=files, source_type="hf",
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
                           "split_from_files": bool(t.get("split_from_files"))})
    return {"version": 1, "preset": preset, "videos": {"pattern": pattern.strip("/")} if pattern else {},
            "tables": out_tables}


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


def table_source(fmt: str, paths: list[str], splits: Optional[list[Optional[str]]] = None) -> str:
    """A DuckDB relation over a table's files. With ``splits`` (one per path) the
    rows also carry a ``split`` column saying which file they came from."""
    if not splits or not any(splits):
        return _reader(fmt, paths)
    groups: dict[Optional[str], list[str]] = {}
    for p, sp in zip(paths, splits):
        groups.setdefault(sp, []).append(p)
    parts = []
    for sp, ps in groups.items():
        value = "NULL::VARCHAR" if sp is None else "'" + sp.replace("'", "''") + "'"
        parts.append(f"SELECT {value} AS split, * FROM {_reader(fmt, ps)}")
    return "(" + " UNION ALL BY NAME ".join(parts) + ")"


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


def _find_key(db, src: str, cols: list[tuple[str, str]], index: _VideoIndex, table_dir: str
              ) -> tuple[Optional[str], float]:
    """The text column whose values best name video files, with the share of
    its distinct values that do."""
    best, best_share = None, 0.0
    for name, typ in cols:
        if not _is_text(typ):
            continue
        values = [r[0] for r in db.execute(
            f"SELECT DISTINCT {_q(name)} FROM {src} WHERE {_q(name)} IS NOT NULL LIMIT 5000").fetchall()]
        if not values:
            continue
        share = sum(1 for v in values if index.find(v, table_dir)) / len(values)
        # A tie goes to the column that looks like a file reference.
        if share > best_share or (share == best_share and share > 0 and name.lower() in ("file_name", "path", "video")):
            best, best_share = name, share
    return best, best_share


def _promotable(db, src: str, cols: list[tuple[str, str]], key: str) -> dict[str, str]:
    """Columns that say something about the video: the same value on all of a
    video's rows, and not a different value for every video (ids, captions)."""
    k = _q(key)
    n_keys = db.execute(f"SELECT count(DISTINCT {k}) FROM {src} WHERE {k} IS NOT NULL").fetchone()[0]
    out: dict[str, str] = {}
    for name, typ in cols:
        if name == key or not _is_scalar(typ):
            continue
        c = _q(name)
        per_key, distinct = db.execute(
            f"SELECT max(n), (SELECT count(DISTINCT {c}) FROM {src}) FROM "
            f"(SELECT count(DISTINCT {c}) AS n FROM {src} WHERE {k} IS NOT NULL GROUP BY {k})").fetchone()
        if per_key is None or per_key > 1 or distinct == 0:
            continue
        if n_keys > 1 and distinct >= n_keys:
            continue
        fld = column_name(name)
        out[name] = f"source_{fld}" if fld in RESERVED else fld
    return out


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
            for g in groups:
                try:
                    paths = [listing.fetch(f) for f in g["files"]]
                    cols = _columns(db, _reader(g["format"], paths))
                    # Files named after splits: keep which one each row came from,
                    # unless the table already says.
                    splits = [file_split(f) for f in g["files"]]
                    g["split_from_files"] = any(splits) and "split" not in {column_name(c) for c, _ in cols}
                    src = table_source(g["format"], paths, splits if g["split_from_files"] else None)
                    cols = _columns(db, src)
                except Exception as exc:  # noqa: BLE001 - an unreadable file is left out
                    notes.append(f"{g['files'][0]} could not be read as a table ({type(exc).__name__}).")
                    continue
                if any(t.upper().startswith("STRUCT") and "bytes" in t.lower() for _, t in cols):
                    notes.append(f"{g['name']}: videos stored inside the table are not imported yet.")
                key, share = _find_key(db, src, cols, index, os.path.dirname(g["files"][0]))
                if key is None or share < MIN_MATCH:
                    tables.append({**g, "key": None, "promote": {}})
                    notes.append(f"{g['name']}: no column names the video files, so it loads as a table "
                                 "without a link to videos.")
                    continue
                convention = (os.path.splitext(os.path.basename(g["files"][0]))[0] == "metadata"
                              and key == "file_name")
                preset = "video_folder" if convention and preset != "inferred" else "inferred"
                tables.append({**g, "key": key, "promote": _promotable(db, src, cols, key)})
        finally:
            db.close()
    elif groups:
        notes.append("This source has tables but no video files (videos may be links or inside archives).")
    pattern = _folder_pattern(videos)
    if pattern:
        preset = "folders" if not any(t.get("key") for t in tables) else preset
        notes.append("Folder names are offered as fields: rename or drop them in the pattern.")
    if any(t.get("split_from_files") for t in tables):
        notes.append("Table files are named after splits, so rows get a split column.")
    if not videos:
        notes.append("No video files were found.")
    return {"version": 1, "preset": preset, "videos": {"pattern": pattern} if pattern else {},
            "tables": tables, "notes": notes}


# ------------------------------------------------------------------ resolving
@dataclass
class TableSpec:
    name: str
    format: str
    paths: list[str]                       # local files
    key: Optional[str] = None
    links: dict[str, str] = field(default_factory=dict)   # key value -> video path in the source
    source: str = ""
    splits: Optional[list[Optional[str]]] = None           # per path, when rows carry their file's split

    @property
    def reader(self) -> str:
        return table_source(self.format, self.paths, self.splits)


@dataclass
class Resolved:
    videos: list[tuple[str, dict]]         # (path in the source, fields from the mapping)
    tables: list[TableSpec]
    report: dict[str, Any]


def _pattern_fields(pattern: str, path: str) -> dict[str, str]:
    parts, dirs = pattern.split("/"), os.path.dirname(path).split("/") if os.path.dirname(path) else []
    if len(parts) != len(dirs):
        return {}
    return {column_name(m.group(1)): d for p, d in zip(parts, dirs) if (m := _FIELD.fullmatch(p))}


def resolve(mapping: dict, listing: Listing) -> Resolved:
    """Apply a mapping to a source: every video with the fields it gets, the
    tables to load, and a report of what matched. Blocking."""
    mapping = validate(mapping)
    videos = listing.videos
    index = _VideoIndex(videos)
    fields: dict[str, dict] = {v: {} for v in videos}
    pattern = (mapping.get("videos") or {}).get("pattern")
    unplaced = 0
    if pattern:
        for v in videos:
            got = _pattern_fields(pattern, v)
            unplaced += 0 if got else 1
            fields[v].update(got)
    specs: list[TableSpec] = []
    table_reports: list[dict] = []
    if mapping["tables"]:
        import duckdb
        db = duckdb.connect()
        try:
            for t in mapping["tables"]:
                missing = [f for f in t["files"] if f not in listing.files]
                if missing:
                    raise MappingError(f"the source has no file {missing[0]}")
                paths = [listing.fetch(f) for f in t["files"]]
                splits = [file_split(f) for f in t["files"]] if t["split_from_files"] else None
                src = table_source(t["format"], paths, splits)
                try:
                    cols = _columns(db, src)
                except Exception as exc:  # noqa: BLE001
                    raise MappingError(f"{t['files'][0]} could not be read as {t['format']}: {exc}") from exc
                names = [c for c, _ in cols]
                rows = db.execute(f"SELECT count(*) FROM {src}").fetchone()[0]
                spec = TableSpec(name=t["name"], format=t["format"], paths=paths, key=t["key"], splits=splits,
                                 source=t["files"][0] if len(t["files"]) == 1 else os.path.dirname(t["files"][0]))
                rep: dict[str, Any] = {"name": t["name"], "files": len(t["files"]), "format": t["format"],
                                       "rows": rows, "columns": [{"name": c, "type": ty} for c, ty in cols],
                                       "key": t["key"], "promote": t["promote"],
                                       "splits": sorted({x for x in splits or [] if x})}
                if t["key"]:
                    if t["key"] not in names:
                        raise MappingError(f"table {t['name']} has no column {t['key']}")
                    for col in t["promote"]:
                        if col not in names:
                            raise MappingError(f"table {t['name']} has no column {col}")
                    k = _q(t["key"])
                    picks = "".join(f", any_value({_q(c)})" for c in t["promote"])
                    by_key = db.execute(f"SELECT {k}, count(*){picks} FROM {src} WHERE {k} IS NOT NULL "
                                        f"GROUP BY {k} LIMIT {MAX_KEYS}").fetchall()
                    table_dir = os.path.dirname(t["files"][0])
                    matched_rows, unmatched, seen = 0, [], set()
                    for row in by_key:
                        path = index.find(row[0], table_dir)
                        if path is None:
                            unmatched.append(str(row[0]))
                            continue
                        matched_rows += row[1]
                        seen.add(path)
                        spec.links[str(row[0])] = path
                        for (col, fld), value in zip(t["promote"].items(), row[2:]):
                            if value is not None:
                                fields[path][fld] = value if isinstance(value, (str, int, float, bool)) \
                                    else str(value)
                    rep.update({"rows_matched": matched_rows, "rows_unmatched": rows - matched_rows,
                                "videos_matched": len(seen), "videos_without_rows": len(videos) - len(seen),
                                "unmatched_sample": unmatched[:5]})
                specs.append(spec)
                table_reports.append(rep)
        finally:
            db.close()
    report = {"videos_found": len(videos), "tables": table_reports}
    if pattern:
        report["videos_outside_pattern"] = unplaced
    return Resolved(videos=[(v, fields[v]) for v in videos], tables=specs, report=report)
