"""Connectors: list a source URI into ``SourceRef`` rows and open each one.

Schemes:
  file:///abs/dir, /abs/path      local files or folders (glob)
  s3://bucket/prefix, r2://, gs://  object-store prefixes (downloaded on open)
  hf://datasets/org/name          Hugging Face datasets (plain mp4 or LeRobot)
  lerobot:///abs/root             a local LeRobot dataset root (also auto-detected
                                  for file:// roots that contain meta/info.json)

LeRobot sources yield one ref per (episode, camera) with ``episode_index``,
``camera``, ``task`` and ``dataset`` as metadata; ``options`` can filter by
``episodes``, ``cameras`` and ``tasks``.
"""
from __future__ import annotations

import asyncio
import fnmatch
import glob as globlib
import hashlib
import json
import logging
import os
import shutil
import subprocess
from collections import Counter
from typing import AsyncIterator, Optional
from urllib.parse import unquote, urlparse

from ambient.config import settings
from ambient.index.types import SourceHandle, SourceRef

log = logging.getLogger(__name__)
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi")


def video_id_for(ref: SourceRef, collection_id: Optional[str] = None) -> str:
    """Stable id per (collection, source, span): a video belongs to one collection,
    so importing the same source into another collection makes a separate video
    indexed with that collection's recipe."""
    key = ref.uri + (f"#{ref.span[0]:.3f}-{ref.span[1]:.3f}" if ref.span else "")
    if collection_id and collection_id != "default":
        key = f"{collection_id}|{key}"
    return "vid_" + hashlib.sha256(key.encode()).hexdigest()[:16]


class Connector:
    schemes: tuple[str, ...] = ()
    detected: Optional[str] = None  # the source's format, once listed (shown in import previews)

    def list(self, uri: str, *, glob: Optional[str] = None, limit: Optional[int] = None,
             options: Optional[dict] = None) -> AsyncIterator[SourceRef]:  # pragma: no cover
        raise NotImplementedError

    async def open(self, ref: SourceRef) -> SourceHandle:  # pragma: no cover
        raise NotImplementedError


def _hf_api(token: Optional[str] = None):
    """The Hub client. ``token`` is an import's own Hugging Face token; without
    one the library falls back to the engine's HF_TOKEN, if set."""
    from huggingface_hub import HfApi
    return HfApi(token=token or None)


def _take(it, n: int) -> list:
    """Up to ``n`` items from an iterator (run in a thread: each page is a request)."""
    out = []
    for item in it:
        out.append(item)
        if len(out) >= n:
            break
    return out


def _local_path(uri: str) -> str:
    if uri.startswith(("file://", "lerobot://")):
        return unquote(urlparse(uri).path)
    return os.path.expanduser(uri)


class FileConnector(Connector):
    schemes = ("file", "")

    async def list(self, uri, *, glob=None, limit=None, options=None):
        path = _local_path(uri)
        if os.path.isdir(os.path.join(path, "meta")) and os.path.exists(os.path.join(path, "meta", "info.json")):
            inner = LeRobotConnector()
            async for ref in inner.list(f"lerobot://{path}", glob=glob, limit=limit, options=options):
                self.detected = getattr(inner, "detected", None)  # shown in import previews
                self.splits = getattr(inner, "splits", None)
                yield ref
            return
        if os.path.isfile(path):
            files = [path]
        else:
            pattern = glob or "**/*"
            files = sorted(p for p in globlib.glob(os.path.join(path, pattern), recursive=True)
                           if p.lower().endswith(VIDEO_EXTS) and os.path.isfile(p))
        for n, p in enumerate(files):
            if limit and n >= limit:
                break
            st = os.stat(p)
            yield SourceRef(uri=f"file://{os.path.abspath(p)}", source_type="file",
                            etag=f"{st.st_size}-{int(st.st_mtime)}", size_bytes=st.st_size,
                            filename=os.path.basename(p),
                            meta={"path": os.path.relpath(p, path) if os.path.isdir(path) else os.path.basename(p)})

    async def open(self, ref):
        return SourceHandle(local_path=_local_path(ref.uri), span=ref.span)


class ObjectStoreConnector(Connector):
    """s3:// (AWS or S3-compatible via S3_ENDPOINT), r2:// (S3_ENDPOINT), gs:// (S3 interop)."""
    schemes = ("s3", "r2", "gs")

    def _client(self, scheme: str):
        import boto3
        endpoint = settings.s3_endpoint
        if scheme == "gs":
            endpoint = "https://storage.googleapis.com"
        return boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=settings.aws_access_key_id,
                            aws_secret_access_key=settings.aws_secret_access_key)

    async def list(self, uri, *, glob=None, limit=None, options=None):
        u = urlparse(uri)
        bucket, prefix = u.netloc, u.path.lstrip("/")
        client = self._client(u.scheme)

        def _list() -> list[dict]:
            out, token = [], None
            while True:
                kw = {"Bucket": bucket, "Prefix": prefix, **({"ContinuationToken": token} if token else {})}
                page = client.list_objects_v2(**kw)
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    if not key.lower().endswith(VIDEO_EXTS):
                        continue
                    if glob and not fnmatch.fnmatch(key[len(prefix):].lstrip("/"), glob):
                        continue
                    out.append(obj)
                    if limit and len(out) >= limit:
                        return out
                if not page.get("IsTruncated"):
                    return out
                token = page.get("NextContinuationToken")

        for obj in await asyncio.to_thread(_list):
            key = obj["Key"]
            yield SourceRef(uri=f"{u.scheme}://{bucket}/{key}", source_type=u.scheme,
                            etag=str(obj.get("ETag", "")).strip('"'), size_bytes=obj.get("Size"),
                            filename=os.path.basename(key), meta={"path": key})

    async def open(self, ref):
        u = urlparse(ref.uri)
        dest = os.path.join(settings.video_folder, "_imports", hashlib.sha1(ref.uri.encode()).hexdigest()[:16]
                            + os.path.splitext(u.path)[1])
        if not os.path.exists(dest):
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            client = self._client(u.scheme)
            await asyncio.to_thread(client.download_file, u.netloc, u.path.lstrip("/"), dest + ".part")
            os.replace(dest + ".part", dest)
        # Downloaded for this video: materialize moves it into VIDEO_FOLDER, where
        # the cache can remove it, instead of linking to a copy nothing cleans up.
        return SourceHandle(local_path=dest, span=ref.span, owned=not ref.span)


def lerobot_splits(info: dict):
    """A function giving an episode's split from ``info.json``'s ``splits``
    (``{"train": "0:40", "test": "40:50"}``: ranges of episodes, end not
    included), or None for an episode in no range."""
    ranges = []
    for name, spec in (info.get("splits") or {}).items():
        for part in str(spec).split(","):
            lo, _, hi = part.strip().partition(":")
            try:
                ranges.append((int(lo or 0), int(hi) if hi else None, str(name)))
            except ValueError:
                continue

    def of(episode: int) -> Optional[str]:
        for lo, hi, name in ranges:
            if episode >= lo and (hi is None or episode < hi):
                return name
        return None
    return of


# An episode's own text (a task's title or instructions, a setting, a country): kept on
# each of its videos as metadata, so it can be filtered on and can make the task line.
# Bookkeeping columns and per-feature statistics ("observation.state/min") are left out.
_EPISODE_SKIP_PREFIXES = ("stats/", "videos/", "data/", "meta/")
_EPISODE_SKIP_KEYS = {"episode_index", "tasks", "length", "dataset_from_index", "dataset_to_index",
                      "chunk_index", "file_index"}
MAX_EPISODE_TEXT = 1000          # characters per field
EPISODE_EXAMPLES = 5             # example episodes an import preview shows
MAX_EXAMPLE_COLUMN_BYTES = 20_000_000   # a text column larger than this is not fetched for examples


def episode_text(ep: dict) -> dict[str, str]:
    """The episode's text fields (non-empty strings), capped at MAX_EPISODE_TEXT."""
    out: dict[str, str] = {}
    for k, v in ep.items():
        if k in _EPISODE_SKIP_KEYS or k.startswith(_EPISODE_SKIP_PREFIXES) or "/" in k:
            continue
        if isinstance(v, str) and v.strip():
            out[k] = " ".join(v.split())[:MAX_EPISODE_TEXT]
    return out


def _first_task(ep: dict) -> Optional[str]:
    tasks = ep.get("tasks") or []
    return tasks[0] if isinstance(tasks, list) and tasks else (tasks if isinstance(tasks, str) else None)


class LeRobotConnector(Connector):
    """LeRobot v2.1 / v3.0 datasets, local (lerobot:///root) or on the Hub (hf://datasets/org/name)."""
    schemes = ("lerobot",)

    def __init__(self, repo_id: Optional[str] = None, revision: Optional[str] = None,
                 token: Optional[str] = None) -> None:
        self.repo_id = repo_id
        self.revision = revision
        self.token = token

    def _fetch(self, root: Optional[str], rel: str) -> str:
        if root:
            return os.path.join(root, rel)
        from huggingface_hub import hf_hub_download
        return hf_hub_download(self.repo_id, rel, repo_type="dataset", revision=self.revision,
                               token=self.token or None)

    def _episodes(self, root: Optional[str], info: dict) -> list[dict]:
        version = str(info.get("codebase_version", "v2.1"))
        if version.startswith("v3"):
            import pyarrow.parquet as pq
            if root:
                files = sorted(globlib.glob(os.path.join(root, "meta", "episodes", "*", "*.parquet")))
            else:
                # Only the episodes folder: listing the whole repo takes minutes on
                # large datasets (tens of thousands of video files).
                rels = sorted(e.path for e in _hf_api(self.token).list_repo_tree(
                    self.repo_id, path_in_repo="meta/episodes", recursive=True,
                    repo_type="dataset", revision=self.revision)
                    if e.path.endswith(".parquet"))
                files = [self._fetch(None, r) for r in rels]
            rows: list[dict] = []
            for f in files:
                tbl = pq.read_table(f, columns=None)
                keep = [c for c in tbl.column_names if not c.startswith("stats/")]
                rows.extend(tbl.select(keep).to_pylist())
            return rows
        rows = []
        with open(self._fetch(root, "meta/episodes.jsonl")) as fh:
            for line in fh:
                if line.strip():
                    rows.append(json.loads(line))
        return rows

    def _tasks(self, root: Optional[str], info: dict) -> list[str]:
        """The dataset's task texts, from its small tasks file (no episodes read)."""
        version = str(info.get("codebase_version", "v2.1"))
        try:
            if version.startswith("v3"):
                import pyarrow.parquet as pq
                tbl = pq.read_table(self._fetch(root, "meta/tasks.parquet"))
                for name in ("task", "__index_level_0__", *tbl.column_names):
                    if name in tbl.column_names:
                        values = tbl.column(name).to_pylist()
                        if values and all(isinstance(v, str) for v in values):
                            return values
                return []
            out = []
            with open(self._fetch(root, "meta/tasks.jsonl")) as fh:
                for line in fh:
                    if line.strip():
                        task = json.loads(line).get("task")
                        if isinstance(task, str):
                            out.append(task)
            return out
        except Exception:  # noqa: BLE001 - a preview without task names is still a preview
            log.info("no task list for %s", self.repo_id or root)
            return []

    def _open_remote(self, rel: str):
        """A file of the Hub dataset opened for ranged reads (only the bytes asked for are fetched)."""
        from huggingface_hub import HfFileSystem
        from urllib.parse import quote
        rev = f"@{quote(self.revision, safe='')}" if self.revision else ""
        return HfFileSystem(token=self.token or None).open(f"datasets/{self.repo_id}{rev}/{rel}", "rb",
                                                           block_size=256 * 1024)

    def examples(self, root: Optional[str], info: dict, n: int = EPISODE_EXAMPLES) -> list[dict]:
        """The first ``n`` episodes' task and text fields, for a preview to show. On the
        Hub only the text columns of the first episode file are read (a few hundred KB
        even when the file is 100 MB). [] when they cannot be read."""
        version = str(info.get("codebase_version", "v2.1"))
        try:
            if version.startswith("v3"):
                import pyarrow as pa
                import pyarrow.parquet as pq
                if root:
                    files = sorted(globlib.glob(os.path.join(root, "meta", "episodes", "*", "*.parquet")))
                    opener = (lambda: open(files[0], "rb")) if files else None
                else:
                    rels = sorted(e.path for e in _hf_api(self.token).list_repo_tree(
                        self.repo_id, path_in_repo="meta/episodes", recursive=True,
                        repo_type="dataset", revision=self.revision) if e.path.endswith(".parquet"))
                    opener = (lambda: self._open_remote(rels[0])) if rels else None
                if opener is None:
                    return []
                with opener() as fh:
                    pf = pq.ParquetFile(fh)
                    if pf.metadata.num_row_groups == 0:
                        return []
                    schema = pf.schema_arrow
                    rg = pf.metadata.row_group(0)
                    size = {rg.column(i).path_in_schema.split(".")[0]: rg.column(i).total_compressed_size
                            for i in range(rg.num_columns)}

                    def texty(t) -> bool:
                        return (pa.types.is_string(t) or pa.types.is_large_string(t)
                                or (pa.types.is_list(t) and pa.types.is_string(t.value_type)))
                    cols = [c for c in schema.names
                            if c == "episode_index" or (texty(schema.field(c).type)
                                                        and (c == "tasks" or episode_text({c: "x"}))
                                                        and size.get(c, 0) <= MAX_EXAMPLE_COLUMN_BYTES)]
                    rows = pf.read_row_group(0, columns=cols).slice(0, n).to_pylist()
            else:
                rows = []
                with open(self._fetch(root, "meta/episodes.jsonl")) as fh:
                    for line in fh:
                        if line.strip():
                            rows.append(json.loads(line))
                        if len(rows) >= n:
                            break
        except Exception as exc:  # noqa: BLE001 - examples are a help, not a requirement
            log.info("no example episodes for %s: %s", self.repo_id or root, exc)
            return []
        out = []
        for r in rows:
            task = _first_task(r)
            out.append({"episode_index": r.get("episode_index"), **({"task": task} if task else {}),
                        **episode_text(r)})
        return out

    async def overview(self, uri: str, options: Optional[dict] = None) -> Optional[dict]:
        """What the dataset holds, from ``meta/info.json`` (and its tasks file)
        alone: video count, footage, cameras, tasks. Seconds even for datasets
        with tens of thousands of episodes. None when the preview narrows by
        episode or task, which needs the episode list (``list``)."""
        options = options or {}
        if options.get("episodes") or options.get("tasks"):
            return None
        root = None if self.repo_id else _local_path(uri)
        if root:
            return None  # a local copy may be partial: only list() knows what is on disk
        with open(await asyncio.to_thread(self._fetch, root, "meta/info.json")) as fh:
            info = json.load(fh)
        version = str(info.get("codebase_version", "v2.1"))
        video_keys = [k for k, v in (info.get("features") or {}).items() if (v or {}).get("dtype") == "video"]
        want_cams = options.get("cameras")
        if want_cams:
            video_keys = [k for k in video_keys if k in want_cams or k.split(".")[-1] in want_cams]
        episodes = int(info.get("total_episodes") or 0)
        fps = float(info.get("fps") or 0)
        frames = float(info.get("total_frames") or 0)
        if not episodes or not fps or not frames:
            return None
        seconds_per_video = frames / fps / episodes
        split_of = lerobot_splits(info)
        splits: dict[str, int] = {}     # episodes per split, before any filter
        for i in range(episodes):
            if split_of(i):
                splits[split_of(i)] = splits.get(split_of(i), 0) + 1
        want_splits = set(options.get("splits") or [])
        if want_splits:
            episodes = sum(n for name, n in splits.items() if name in want_splits)
        tasks = await asyncio.to_thread(self._tasks, root, info)
        try:
            examples = await asyncio.wait_for(asyncio.to_thread(self.examples, root, info), 20.0)
        except asyncio.TimeoutError:
            examples = []
        cams = [k.split(".")[-1] for k in video_keys]
        dataset = self.repo_id
        videos = episodes * len(video_keys)
        metadata = {
            "dataset": {"count": videos, "distinct": 1, "values": [{"value": dataset, "count": videos}]},
            "episode_index": {"count": videos, "distinct": episodes,
                              "values": [{"value": str(i), "count": len(video_keys)} for i in range(min(50, episodes))]},
        }
        if cams:
            metadata["camera"] = {"count": videos, "distinct": len(cams),
                                  "values": [{"value": c, "count": episodes} for c in cams]}
        if tasks:
            # How many episodes each task has is in the episode list, not read here.
            metadata["task"] = {"count": None, "distinct": len(tasks),
                                "values": [{"value": t, "count": None} for t in tasks[:500]]}
        chosen = {k: v for k, v in splits.items() if not want_splits or k in want_splits}
        if chosen:
            metadata["split"] = {"count": sum(chosen.values()) * len(video_keys), "distinct": len(chosen),
                                 "values": [{"value": k, "count": v * len(video_keys)}
                                            for k, v in sorted(chosen.items(), key=lambda kv: -kv[1])]}
        return {"detected": f"LeRobot {version}", "videos": videos, "splits": splits,
                "seconds_per_video": seconds_per_video, "metadata": metadata, "examples": examples}

    async def list(self, uri, *, glob=None, limit=None, options=None):
        root = None if self.repo_id else _local_path(uri)
        options = options or {}
        with open(self._fetch(root, "meta/info.json")) as fh:
            info = json.load(fh)
        version = str(info.get("codebase_version", "v2.1"))
        self.detected = f"LeRobot {version}"  # shown in import previews
        video_keys = [k for k, v in (info.get("features") or {}).items() if (v or {}).get("dtype") == "video"]
        want_cams = options.get("cameras")
        if want_cams:
            video_keys = [k for k in video_keys if k in want_cams or k.split(".")[-1] in want_cams]
        want_eps = set(int(e) for e in options.get("episodes") or [])
        want_tasks = set(options.get("tasks") or [])
        want_splits = set(options.get("splits") or [])
        split_of = lerobot_splits(info)
        counts: dict[str, int] = {}
        for i in range(int(info.get("total_episodes") or 0)):
            if split_of(i):
                counts[split_of(i)] = counts.get(split_of(i), 0) + 1
        self.splits = counts            # episodes per split, before any filter
        tmpl = info.get("video_path") or "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4"
        chunks_size = int(info.get("chunks_size") or 1000)
        episodes = await asyncio.to_thread(self._episodes, root, info)
        dataset = self.repo_id or os.path.basename(os.path.normpath(root or ""))
        # v3 packs several episodes into one mp4 per camera; such episodes are spans.
        shared = Counter((k, ep.get(f"videos/{k}/chunk_index"), ep.get(f"videos/{k}/file_index"))
                         for ep in episodes for k in video_keys) if version.startswith("v3") else Counter()
        n = 0
        for ep in sorted(episodes, key=lambda e: int(e["episode_index"])):
            idx = int(ep["episode_index"])
            if want_eps and idx not in want_eps:
                continue
            task = _first_task(ep)
            if want_tasks and task not in want_tasks:
                continue
            split = split_of(idx)
            if want_splits and split not in want_splits:
                continue
            text = episode_text(ep)
            for key in video_keys:
                if version.startswith("v3"):
                    rel = tmpl.format(video_key=key, chunk_index=int(ep.get(f"videos/{key}/chunk_index", 0)),
                                      file_index=int(ep.get(f"videos/{key}/file_index", 0)))
                    t0 = float(ep.get(f"videos/{key}/from_timestamp") or 0.0)
                    t1 = ep.get(f"videos/{key}/to_timestamp")
                    packed = shared[(key, ep.get(f"videos/{key}/chunk_index"),
                                     ep.get(f"videos/{key}/file_index"))] > 1
                else:
                    rel = tmpl.format(video_key=key, episode_index=idx, episode_chunk=idx // chunks_size)
                    t0, t1, packed = 0.0, None, False
                if root and not os.path.exists(os.path.join(root, rel)):
                    continue  # partial local copy: only index what is on disk
                span = (t0, float(t1)) if ((t0 > 0 or packed) and t1 is not None) else None
                base = f"hf://datasets/{self.repo_id}" if self.repo_id else f"lerobot://{root}"
                yield SourceRef(uri=f"{base}/{rel}", source_type="hf" if self.repo_id else "lerobot",
                                duration_s=(float(t1) - t0) if t1 is not None else None, span=span,
                                filename=f"episode_{idx:06d}_{key.split('.')[-1]}.mp4",
                                meta={**text, "dataset": dataset, "episode_index": idx, "camera": key.split(".")[-1],
                                      **({"task": task} if task else {}),
                                      **({"split": split} if split else {})})
                n += 1
                if limit and n >= limit:
                    return

    async def open(self, ref):
        if ref.uri.startswith("hf://"):
            rel = ref.uri.split(f"hf://datasets/{self.repo_id}/", 1)[1]
            path = await asyncio.to_thread(self._fetch, None, rel)
        else:
            path = _local_path(ref.uri)
        return SourceHandle(local_path=path, span=ref.span, owned=ref.uri.startswith("hf://") and not ref.span)


class HFConnector(Connector):
    schemes = ("hf",)

    def __init__(self, token: Optional[str] = None) -> None:
        self.token = token  # an import's own Hugging Face token, never stored

    @staticmethod
    def _repo(uri: str) -> tuple[str, str, Optional[str]]:
        rest = uri[len("hf://"):]
        if rest.startswith("datasets/"):
            rest = rest[len("datasets/"):]
        parts = rest.split("/")
        repo, sub = "/".join(parts[:2]), "/".join(parts[2:])
        revision = None
        if "@" in repo:
            repo, revision = repo.split("@", 1)
        return repo, sub, revision

    def _is_lerobot(self, repo: str, revision: Optional[str]) -> bool:
        # One request for the one file that marks a LeRobot dataset, instead of
        # listing the whole repo to look for it.
        return _hf_api(self.token).file_exists(repo, "meta/info.json", repo_type="dataset", revision=revision)

    async def overview(self, uri: str, options: Optional[dict] = None) -> Optional[dict]:
        repo, sub, revision = self._repo(uri)
        if sub or not await asyncio.to_thread(self._is_lerobot, repo, revision):
            return None
        return await LeRobotConnector(repo, revision, self.token).overview(uri, options)

    async def list(self, uri, *, glob=None, limit=None, options=None):
        repo, sub, revision = self._repo(uri)
        if not sub and await asyncio.to_thread(self._is_lerobot, repo, revision):
            inner = LeRobotConnector(repo, revision, self.token)
            async for ref in inner.list(uri, glob=glob, limit=limit, options=options):
                self.detected = inner.detected
                self.splits = getattr(inner, "splits", None)
                yield ref
            self.detected = inner.detected
            self.splits = getattr(inner, "splits", None)
            return
        if sub.lower().endswith(VIDEO_EXTS):
            yield SourceRef(uri=f"hf://datasets/{repo}/{sub}", source_type="hf", filename=os.path.basename(sub),
                            meta={"dataset": repo, "path": sub})
            return
        # Only the folder asked for, read a page at a time, so a preview or a
        # limit stops early instead of waiting for the whole repo to be listed.
        entries = iter(_hf_api(self.token).list_repo_tree(repo, path_in_repo=sub or None, recursive=True,
                                                repo_type="dataset", revision=revision))
        n = 0
        while True:
            batch = await asyncio.to_thread(_take, entries, 500)
            if not batch:
                return
            for e in batch:
                f = getattr(e, "path", "")
                if not f.lower().endswith(VIDEO_EXTS) or getattr(e, "size", None) is None:
                    continue  # folders have no size
                if glob and not fnmatch.fnmatch(f, glob):
                    continue
                yield SourceRef(uri=f"hf://datasets/{repo}/{f}", source_type="hf", filename=os.path.basename(f),
                                size_bytes=getattr(e, "size", None), meta={"dataset": repo, "path": f})
                n += 1
                if limit and n >= limit:
                    return

    async def open(self, ref):
        repo, sub, revision = self._repo(ref.uri)
        if ref.meta.get("episode_index") is not None:
            return await LeRobotConnector(repo, revision, self.token).open(ref)
        from huggingface_hub import hf_hub_download
        path = await asyncio.to_thread(hf_hub_download, repo, sub, repo_type="dataset", revision=revision,
                                       token=self.token or None)
        return SourceHandle(local_path=path, span=ref.span, owned=not ref.span)


def source_listing(uri: str, *, max_files: Optional[int] = None, seconds: Optional[float] = None):
    """Every file of a source a mapping can describe (a local folder or a Hub
    dataset), or None for the rest (one file, a bucket). Blocking. A Hub
    listing stops at ``max_files`` or after ``seconds`` when they are given
    (``complete`` is then False)."""
    from ambient.index import mapping
    scheme = urlparse(uri).scheme.lower() if "://" in uri else ""
    if scheme in ("", "file", "lerobot"):
        path = _local_path(uri)
        return mapping.local_listing(path) if os.path.isdir(path) else None
    if scheme == "hf":
        repo, sub, revision = HFConnector._repo(uri)
        return mapping.hub_listing(repo, sub, revision, max_files=max_files, seconds=seconds)
    return None


def mappable(uri: str) -> bool:
    """Whether a mapping can describe this source (see ``source_listing``),
    without listing it."""
    scheme = urlparse(uri).scheme.lower() if "://" in uri else ""
    if scheme in ("", "file", "lerobot"):
        return os.path.isdir(_local_path(uri))
    return scheme == "hf"


class MappedConnector(Connector):
    """A source read through an import mapping: every video file, with the
    fields the mapping gives it (from folder names and from table rows)."""

    def __init__(self, listing, resolved) -> None:
        self.listing = listing
        self.resolved = resolved
        self.splits: dict[str, int] = {}     # videos per split, before any filter
        for _, fields in resolved.videos:
            if fields.get("split"):
                self.splits[str(fields["split"])] = self.splits.get(str(fields["split"]), 0) + 1

    async def list(self, uri, *, glob=None, limit=None, options=None):
        videos = [v for v in self.resolved.videos if not glob or fnmatch.fnmatch(v[0], glob)]
        want = set((options or {}).get("splits") or [])
        if want:
            videos = [v for v in videos if v[1].get("split") in want]
        groups = set((options or {}).get("groups") or [])
        if groups:
            videos = [v for v in videos if v[1].get("group") in groups]
        if limit and limit < len(videos):
            # A limit takes videos spread evenly over the source, not the first
            # few, so a small import still covers its folders and labels.
            videos = [videos[i * len(videos) // limit] for i in range(limit)]
        n = 0
        for path, fields in videos:
            base = {"dataset": self.listing.label} if self.listing.source_type == "hf" else {}
            yield SourceRef(uri=f"{self.listing.base_uri}/{path}", source_type=self.listing.source_type,
                            etag=self.listing.etags.get(path), size_bytes=self.listing.files.get(path),
                            filename=os.path.basename(path), meta={**base, "path": path, **fields})
            n += 1
            if limit and n >= limit:
                return

    async def open(self, ref):
        rel = ref.uri[len(self.listing.base_uri) + 1:]
        return SourceHandle(local_path=await asyncio.to_thread(self.listing.fetch, rel), span=ref.span,
                            owned=self.listing.source_type == "hf" and not ref.span)


def build_connector(uri: str, hf_token: Optional[str] = None) -> Connector:
    """The connector for a URI. ``hf_token`` is used for hf:// sources only."""
    scheme = urlparse(uri).scheme.lower() if "://" in uri else ""
    if scheme in ("", "file"):
        return FileConnector()
    if scheme in ("s3", "r2", "gs"):
        return ObjectStoreConnector()
    if scheme == "hf":
        return HFConnector(token=hf_token)
    if scheme == "lerobot":
        return LeRobotConnector()
    raise ValueError(f"unsupported source URI scheme {scheme!r} (file, s3, r2, gs, hf, lerobot)")


async def materialize(handle: SourceHandle, video_id: str) -> str:
    """Make the source readable as ``VIDEO_FOLDER/<video_id>.<ext>``: a symlink to
    a user's local file, the file itself when it was downloaded for this video
    (``handle.owned``), or an ffmpeg cut for a span of a packed file (LeRobot v3)."""
    os.makedirs(settings.video_folder, exist_ok=True)
    src = handle.local_path
    if not src or not os.path.exists(src):
        raise FileNotFoundError(f"source not found: {src}")
    ext = os.path.splitext(src)[1].lower() or ".mp4"
    dest = os.path.join(settings.video_folder, f"{video_id}{ext}")
    if os.path.exists(dest) or os.path.islink(dest):
        if os.path.exists(dest):
            return dest
        os.remove(dest)
    if handle.span:
        start, end = handle.span
        def _cut():
            r = subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-ss", f"{start:.3f}",
                                "-to", f"{end:.3f}", "-i", src, "-c", "copy", "-movflags", "+faststart",
                                dest], capture_output=True)
            if r.returncode != 0:
                raise RuntimeError(f"cutting span failed: {r.stderr[:200]!r}")
        await asyncio.to_thread(_cut)
        return dest
    if handle.owned:
        # Out of the download cache (where the path is a link to the real file)
        # and into VIDEO_FOLDER: the cache may not outlive this container.
        await asyncio.to_thread(shutil.move, os.path.realpath(src), dest)
        return dest
    try:
        os.symlink(os.path.abspath(src), dest)
    except OSError:
        await asyncio.to_thread(shutil.copyfile, src, dest)
    return dest


__all__ = ["Connector", "FileConnector", "ObjectStoreConnector", "LeRobotConnector", "HFConnector",
           "build_connector", "materialize", "video_id_for", "VIDEO_EXTS"]

