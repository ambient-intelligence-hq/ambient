"""Run a manifest on one video: the `manifest` executor for jobs.

A job's items are videos. For one video this goes through the manifest's steps
in order. For each step it selects the rows (from the source layer or an
earlier step, through the step's filter), skips rows already recorded under the
step's hash, runs the rest (many at once), checks every answer against the
step's output schema and records it. A step that publishes writes its rows to
an annotation layer when the video is done.

What it touches outside itself comes in as services, so it can be tested with
fakes: where step rows are kept, the source annotations, frames, the model, and
where published rows go (see `ambient/jobs/manifest_services.py` for the real
ones).

Failures stay with their rows: a row whose model call or code failed is
recorded as failed, and later steps that take, read or depend on that row wait
for it (they record nothing for it, so they never keep an answer made without
it). Within a run, a video is tried again only for rows that got no answer; a
row whose answer failed a check is left for a later run. Every model call is
kept as a record (what was sent, what came back, which checks it passed), and
`probe` runs one step for one row without recording anything. Only a rate limit, the
engine's spend cap, or the engine refusing calls ends the item early, so the
job can slow down or wait.
"""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import math
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol

from ambient.jobs.executors import ItemError, ItemResult
from ambient.jobs.manifest.apis import CHAT
from ambient.jobs.manifest import (
    SOURCE,
    VIDEO,
    CodeStepError,
    Manifest,
    ManifestError,
    OutputError,
    Step,
    check_row_output,
    load_manifest,
    matches,
    run_code_step,
)

log = logging.getLogger(__name__)

DEFAULT_CALLS_PER_VIDEO = 8
# How much of a prompt, an answer or the thinking a call record keeps.
MAX_KEPT_PROMPT_CHARS = 60000
MAX_KEPT_CHARS = 20000
# Set by the jobs worker from the run: only a "full" run publishes; a "trial"
# run (a sample) keeps its rows in the job tables, out of search.
RUN_KIND_KEY = "_run_kind"
# Set by the jobs worker when the run goes through a user's relay: its model
# calls are made there, on the user's key (ambient/server/relay.py).
RELAY_ID_KEY = "_relay_id"
# Set by the jobs worker for a user's run: rows and calls are theirs, nothing is
# published, and agent sessions are in the public scope.
OWNER_KEY = "_owner"
# Set by the jobs worker: the run this video is part of (for what it publishes, and
# for costs that arrive after a call was given up on).
RUN_ID_KEY = "_run_id"
MAX_SOURCE_ROWS = 20000
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)\}")
# Errors that end the item so the whole job can react (slow down or wait).
_STOP_KINDS = {"rate_limit", "spend_cap", "engine_paused", "needs_relay", "relay_refused"}
# No answer arrived (or the code ran out of time): the run tries these again by
# itself. Every other failure is an answer, or code, that did not pass a check;
# the run records it and leaves it. A later run tries all failed rows once more.
_UNANSWERED_KINDS = {"rate_limit", "timeout", "server", "error", "code_timeout"}


class RowsFailed(ItemError):
    """Some rows failed: the video is tried again later. `summary` has the
    counts per step, as a finished video's output does."""

    def __init__(self, message: str, summary: dict[str, Any], cost_usd: float,
                 kind: str = "rows_failed") -> None:
        super().__init__(kind, message, cost_usd=cost_usd)
        self.summary = summary


# --- services ---------------------------------------------------------------

class RowStore(Protocol):
    async def get_step_rows(self, step_hash: str, row_ids: list[str]) -> dict[str, dict[str, Any]]: ...
    async def put_step_rows(self, rows: list[dict[str, Any]]) -> None: ...
    async def put_calls(self, calls: list[dict[str, Any]]) -> None: ...


class OwnedRows:
    """A user's view of the row store: their rows only, and everything written
    stamped as theirs (ambient/jobs/store.py)."""

    def __init__(self, rows: Any, owner: str) -> None:
        self.rows = rows
        self.owner = owner

    async def get_step_rows(self, step_hash: str, row_ids: list[str]) -> dict[str, dict[str, Any]]:
        return await self.rows.get_step_rows(step_hash, row_ids, owner=self.owner)

    async def put_step_rows(self, rows: list[dict[str, Any]]) -> None:
        await self.rows.put_step_rows([{**r, "owner": self.owner} for r in rows])

    async def put_calls(self, calls: list[dict[str, Any]]) -> None:
        await self.rows.put_calls([{**c, "owner": self.owner} for c in calls])


@dataclass
class ModelAnswer:
    output: Any               # parsed JSON
    cost_usd: float = 0.0
    # What came back, as it came: finish_reason, usage, answer, thinking, seconds.
    call: Optional[dict[str, Any]] = None


class ModelCallError(Exception):
    """`kind`: rate_limit, timeout, server, spend_cap, engine_paused, bad_answer,
    rejected (the provider refused this request itself: asking again changes nothing)."""

    def __init__(self, kind: str, message: str, cost_usd: float = 0.0,
                 call: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.cost_usd = cost_usd
        self.call = call                    # what came back, if anything did
        self.call_ids: list[str] = []       # the records of the calls made


@dataclass
class Services:
    rows: RowStore
    # (video_id, layer) -> the layer's annotations on that video
    source: Callable[[str, str], Awaitable[list[dict[str, Any]]]]
    # (video_id, start, end, fps, max_side, max_frames) -> frames; start/end None = the whole video
    frames: Callable[..., Awaitable[list[Any]]]
    # (model, text, frames, schema, options) -> ModelAnswer, raising ModelCallError.
    # options: system, max_tokens, thinking, temperature, params; and for a step whose
    # model takes another request than a chat completion, api and api_files
    model: Callable[[str, str, list[Any], dict[str, Any], dict[str, Any]], Awaitable[ModelAnswer]]
    # (video_id, layer, rows, source) -> None; rows are {start, end, text, data}
    publish: Callable[[str, str, list[dict[str, Any]], dict[str, Any]], Awaitable[None]]
    # (model, frames) -> the frames that model takes in one request (thinned if it takes fewer)
    fit: Optional[Callable[[str, list[Any]], list[Any]]] = None
    # (video_id, text, schema, options) -> ModelAnswer, raising ModelCallError: one session of
    # the engine's agent on that video. options: system, model, max_turns, timeout
    agent: Optional[Callable[[str, str, dict[str, Any], dict[str, Any]], Awaitable[ModelAnswer]]] = None
    # (video_id) -> {"duration": seconds or None, "filename": str}; for rows made from the video itself
    video: Optional[Callable[[str], Awaitable[dict[str, Any]]]] = None
    # (relay_id) -> what that relay reported about itself, or None when it is not connected
    relay: Optional[Callable[[str], Awaitable[Optional[dict[str, Any]]]]] = None
    # (video_id) -> the video's metadata, read by steps as video.<key>
    meta: Optional[Callable[[str], Awaitable[dict[str, Any]]]] = None
    # (video_id, layer, note) -> None: a full run could not replace that video's published
    # rows; the note (run, version, why) is put on the rows that stay
    stale: Optional[Callable[[str, str, dict[str, Any]], Awaitable[None]]] = None
    # (video_id, query) -> {"columns": [...], "rows": [[...]]}: the query's rows for that video,
    # from its collection's tables; raises ItemError when the query cannot be run
    table: Optional[Callable[[str, str], Awaitable[dict[str, Any]]]] = None


# --- rows --------------------------------------------------------------------

@dataclass
class Row:
    id: str
    start: Optional[float]
    end: Optional[float]
    values: dict[str, Any] = field(default_factory=dict)   # "<layer>.<field>" -> value


def source_rows(video_id: str, layer: str, annotations: list[dict[str, Any]]) -> list[Row]:
    """The source layer's annotations as rows. A row's id comes from the video,
    the layer, its times and its place among rows with the same times, so it
    stays the same as long as the source layer does."""
    ordered = sorted(annotations, key=lambda a: (a.get("start") is not None, a.get("start") or 0.0,
                                                  a.get("end") or 0.0, a.get("id") or 0))
    seen: dict[tuple, int] = {}
    rows: list[Row] = []
    for a in ordered:
        times = (a.get("start"), a.get("end"))
        n = seen.get(times, 0)
        seen[times] = n + 1
        rid = hashlib.sha256(f"{video_id}|{layer}|{times[0]}|{times[1]}|{n}".encode()).hexdigest()[:24]
        values: dict[str, Any] = {f"{SOURCE}.{k}": v for k, v in (a.get("data") or {}).items()}
        values[f"{SOURCE}.text"] = a.get("text") or ""
        values[f"{SOURCE}.start"] = a.get("start")
        values[f"{SOURCE}.end"] = a.get("end")
        rows.append(Row(id=rid, start=a.get("start"), end=a.get("end"), values=values))
    return rows


def table_rows(video_id: str, result: dict[str, Any], duration: Optional[float] = None) -> list[Row]:
    """A table query's rows for one video. video_id, start, end and text place
    and describe a row; every other column is the field source.<column>. Rows
    for another video are left out, whatever the query returned. A row's id
    comes from the video, its times and its place among rows with the same
    times, in an order that depends only on the rows' values. With `duration`,
    a row that has a start and no end ends where the video does."""
    columns = [str(c) for c in result.get("columns") or []]
    if "video_id" not in columns:
        raise ItemError("rejected", "the table source's query must return a video_id column")
    found: list[tuple[Optional[float], Optional[float], str, dict[str, Any]]] = []
    for raw in result.get("rows") or []:
        rec = dict(zip(columns, raw))
        if rec.get("video_id") != video_id:
            continue
        try:
            start = None if rec.get("start") is None else float(rec["start"])
            end = None if rec.get("end") is None else float(rec["end"])
        except (TypeError, ValueError):
            raise ItemError("rejected", "the table source's start and end must be numbers (seconds)") from None
        if start is not None and end is None and duration:
            end = float(duration)
        if start is not None and end is not None and end < start:
            raise ItemError("rejected", f"the table source returned a row that ends ({end:g}) before it starts ({start:g})")
        fields = {k: v for k, v in rec.items() if k not in ("video_id", "start", "end", "text")}
        text = "" if rec.get("text") is None else str(rec["text"])
        found.append((start, end, text, fields))
    found.sort(key=lambda r: (r[0] is not None, r[0] or 0.0, r[1] or 0.0, r[2],
                              json.dumps(r[3], sort_keys=True, default=str)))
    seen: dict[tuple, int] = {}
    rows: list[Row] = []
    for start, end, text, fields in found[:MAX_SOURCE_ROWS]:
        n = seen.get((start, end), 0)
        seen[(start, end)] = n + 1
        rid = hashlib.sha256(f"{video_id}|@table|{start}|{end}|{n}".encode()).hexdigest()[:24]
        values: dict[str, Any] = {f"{SOURCE}.{k}": v for k, v in fields.items()}
        values.update({f"{SOURCE}.text": text, f"{SOURCE}.start": start, f"{SOURCE}.end": end})
        rows.append(Row(id=rid, start=start, end=end, values=values))
    return rows


def video_rows(video_id: str, source: dict[str, Any], info: dict[str, Any]) -> list[Row]:
    """Rows made from the video itself: one for all of it, or one per window of
    a fixed length (the last one ends where the video does). Ids come from the
    video and the row's times, so they stay the same from run to run."""
    duration = float(info.get("duration") or 0)
    if duration <= 0:
        raise ItemError("no_duration", "the video's length is not known, so rows cannot be made from it")
    if "video" in source:
        spans, tag = [(0.0, duration)], "@video"
    else:
        size = float(source["windows"])
        count = math.ceil(duration / size - 1e-9)
        if count > MAX_SOURCE_ROWS:
            raise ItemError("too_many_rows", f"{count} windows of {size:g}s is more than {MAX_SOURCE_ROWS} rows")
        spans = [(round(i * size, 3), round(min((i + 1) * size, duration), 3)) for i in range(count)]
        tag = f"@windows:{size:g}"
    rows: list[Row] = []
    for i, (start, end) in enumerate(spans):
        rid = hashlib.sha256(f"{video_id}|{tag}|{start}|{end}|0".encode()).hexdigest()[:24]
        values: dict[str, Any] = {f"{SOURCE}.start": start, f"{SOURCE}.end": end,
                                  f"{SOURCE}.duration": round(duration, 3),
                                  f"{SOURCE}.filename": info.get("filename") or ""}
        if "windows" in source:
            values[f"{SOURCE}.index"] = i
        rows.append(Row(id=rid, start=start, end=end, values=values))
    return rows


def _getter(row: Row, rows_from: str, layers: set[str]) -> Callable[[str], Any]:
    """Field lookup for filters: `layer.field` when the prefix is a layer,
    otherwise a field of the layer the step takes its rows from."""
    def get(name: str) -> Any:
        prefix = name.split(".", 1)[0]
        key = name if "." in name and prefix in layers else f"{rows_from}.{name}"
        if key not in row.values:
            raise KeyError(key)
        return row.values[key]
    return get


def _fill(template: str, row: Row) -> tuple[str, set[str]]:
    used: set[str] = set()

    def sub(m: re.Match) -> str:
        key = m.group(1)
        used.add(key)
        value = row.values.get(key)
        if value is None:
            return "(none)"
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)

    return _PLACEHOLDER.sub(sub, template), used


def _clip(text: Optional[str], limit: int) -> dict[str, Any]:
    text = text or ""
    return {"text": text[:limit], "chars": len(text), "cut": len(text) > limit}


def _fmt_time(t: Optional[float]) -> str:
    return "the whole video" if t is None else f"{t:.1f}s"


# --- the executor -------------------------------------------------------------

@dataclass
class _Tally:
    ok: int = 0
    reused: int = 0
    dropped: int = 0
    failed: int = 0
    waiting: int = 0          # not run: an earlier step it needs has not settled the row


class ManifestExecutor:
    """Recipe spec: {"executor": "manifest", "manifest": {path: text},
    "calls_per_video": 8, "timeout_seconds": 1800}."""

    def __init__(self, services: Services) -> None:
        self.s = services
        self._manifests: dict[str, Manifest] = {}

    def manifest(self, spec: dict[str, Any]) -> Manifest:
        files = spec.get("manifest") or {}
        key = hashlib.sha256(json.dumps(sorted(files.items())).encode()).hexdigest()
        if key not in self._manifests:
            try:
                self._manifests[key] = load_manifest(files)
            except ManifestError as exc:
                raise ItemError("rejected", f"the manifest has problems: {exc}") from None
        return self._manifests[key]

    async def run(self, spec: dict[str, Any], item_id: str, attempt: int) -> ItemResult:
        manifest = self.manifest(spec)
        timeout = float(spec.get("timeout_seconds") or 1800)
        run = _VideoRun(self.s, manifest, item_id, int(spec.get("calls_per_video") or DEFAULT_CALLS_PER_VIDEO),
                        publish=spec.get(RUN_KIND_KEY, "full") == "full" and not spec.get(OWNER_KEY),
                        attempt=attempt, relay_id=spec.get(RELAY_ID_KEY), owner=spec.get(OWNER_KEY),
                        run_id=spec.get(RUN_ID_KEY))
        try:
            return await asyncio.wait_for(run.go(), timeout)
        except asyncio.TimeoutError:
            raise ItemError("timeout", f"the video took longer than {timeout:g} s; finished rows are kept",
                            cost_usd=run.cost) from None

    async def probe(self, spec: dict[str, Any], video_id: str, step_id: str, *, row_id: Optional[str] = None,
                    call: bool = False, relay_id: Optional[str] = None,
                    owner: Optional[str] = None,
                    on_progress: Optional[Callable[[dict[str, Any]], None]] = None) -> dict[str, Any]:
        """What one step would send for one row of a video (or, for a group step,
        for the rows of one call), from the rows earlier steps already recorded.
        With `call`, also make the call (or run the code) and return what came
        back. Nothing is recorded either way. `on_progress` hears how the call
        is going (ambient/jobs/probes.py)."""
        manifest = self.manifest(spec)
        run = _VideoRun(self.s, manifest, video_id, 1, publish=False, relay_id=relay_id, owner=owner)
        run.on_progress = on_progress
        limit = float(spec.get("timeout_seconds") or 600)
        step = next((st for st in manifest.steps if st.id == step_id), None)
        if step is not None and step.uses == "agent":
            # An agent step's session may take its own timeout; leave room for it to end.
            limit = max(limit, step.timeout_seconds + 120)
        return await asyncio.wait_for(run.probe(step_id, row_id, call), limit)


class _VideoRun:
    def __init__(self, services: Services, manifest: Manifest, video_id: str, calls: int,
                 publish: bool = True, attempt: int = 0, relay_id: Optional[str] = None,
                 owner: Optional[str] = None, run_id: Optional[str] = None) -> None:
        self.run_id = run_id
        if owner:
            services = dataclasses.replace(services, rows=OwnedRows(services.rows, owner))
        self.s = services
        self.owner = owner
        self.publish = publish and not owner
        self.relay_id = relay_id
        self.relay_base: Optional[str] = None             # the provider the relay calls, as it reported
        self.first = attempt <= 1                         # the run's first try at this video
        self.frozen = False                               # probe: read recorded rows, run nothing
        self.call_log: dict[str, dict[str, Any]] = {}     # call id -> its record, until kept
        self.failed_kinds: set[str] = set()
        self.m = manifest
        self.video_id = video_id
        self.calls = asyncio.Semaphore(max(1, calls))
        self._agent_slots: dict[str, asyncio.Semaphore] = {}   # agent step id -> its rows at once
        self.cost = 0.0
        self.rows: dict[str, Row] = {}
        self.order: list[str] = []
        self.present: dict[str, set[str]] = {}            # step id -> row ids it answered (ok)
        self.unsettled: dict[str, set[str]] = {}          # step id -> row ids failed or waiting
        self.tally: dict[str, _Tally] = {}
        self.stop: Optional[ModelCallError] = None
        self.layers = {SOURCE, VIDEO, *(st.id for st in manifest.steps)}
        self._frames: dict[tuple, list[Any]] = {}
        self._frame_locks: dict[tuple, asyncio.Lock] = {}
        self.on_progress: Optional[Callable[[dict[str, Any]], None]] = None   # a probe following along

    def _charge(self) -> dict[str, Any]:
        """For a run's calls on a relay: the item they are for, so an answer that
        comes after the call was given up on is still charged to the run."""
        if not self.run_id:
            return {}
        return {"charge": {"run_id": self.run_id, "item_id": self.video_id, "owner": self.owner or ""}}

    async def _find_relay(self, required: bool) -> None:
        """For a run on a relay: what provider it calls, so frames are fitted to
        that provider's limits. `required`: no relay means the video waits."""
        if not self.relay_id:
            return
        details = await self.s.relay(self.relay_id) if self.s.relay is not None else None
        if details is None:
            if required:
                raise ItemError("needs_relay", f"no relay is connected for {self.relay_id}")
            return
        self.relay_base = details.get("provider_base_url") or None

    async def go(self) -> ItemResult:
        started = time.monotonic()
        # A manifest of code steps only makes no model call, so it needs no relay.
        await self._find_relay(required=any(st.uses != "code" for st in self.m.steps))
        await self._load_source()

        for step in self.m.steps:
            await self._step(step)
            if self.stop is not None:
                raise ItemError(self.stop.kind, f"{step.id}: {self.stop}", cost_usd=self.cost)

        published = []
        if self.publish:
            for step in self.m.published:
                await self._publish(step)
                published.append(step.publish)

        failed = sum(t.failed for t in self.tally.values())
        summary = {"manifest": self.m.name, "version": self.m.version, "rows": len(self.order),
                   "steps": {sid: t.__dict__ for sid, t in self.tally.items()},
                   "failed_rows": failed, "published": published,
                   "seconds": round(time.monotonic() - started, 1)}
        if failed:
            # Not finished, and a video with failed rows is never reused as done. The
            # run tries it again only if some row got no answer; rows whose answer
            # failed a check stay as they are until a later run.
            worst = max(self.tally.items(), key=lambda kv: kv[1].failed)
            again = bool(self.failed_kinds & _UNANSWERED_KINDS)
            raise RowsFailed(f"{failed} row(s) failed, most at step {worst[0]}"
                             f" (kinds: {', '.join(sorted(k or 'unknown' for k in self.failed_kinds))}): "
                             + json.dumps(summary["steps"]), summary, self.cost,
                             kind="rows_failed" if again else "rows_rejected")
        return ItemResult(cost_usd=self.cost, output=summary)

    async def _load_source(self) -> None:
        try:
            if self.m.source_layer:
                annotations = await self.s.source(self.video_id, self.m.source_layer)
                rows = source_rows(self.video_id, self.m.source_layer, annotations[:MAX_SOURCE_ROWS])
            elif "table" in self.m.source:
                if self.s.table is None:
                    raise ItemError("unavailable", "this engine cannot read a collection's tables")
                spec = self.m.source["table"]
                duration = None
                if spec.get("fill_end") and self.s.video is not None:
                    duration = (await self.s.video(self.video_id)).get("duration")
                rows = table_rows(self.video_id, await self.s.table(self.video_id, spec["query"]), duration)
            else:
                if self.s.video is None:
                    raise ItemError("unavailable", "this engine cannot make rows from a video")
                rows = video_rows(self.video_id, self.m.source, await self.s.video(self.video_id))
        except FileNotFoundError as exc:
            raise ItemError("missing", f"no such video: {exc}") from None
        # The video's metadata, as video.<key> on every row (read like a field;
        # a key the video lacks reads as none and fails a filter on it).
        meta = await self.s.meta(self.video_id) if self.s.meta is not None else {}
        video_fields = {f"{VIDEO}.{k}": v for k, v in (meta or {}).items()
                        if k != "path" and isinstance(v, (str, int, float, bool))}
        for row in rows:
            row.values.update(video_fields)
            self.rows[row.id] = row
            self.order.append(row.id)
        self.present[SOURCE] = set(self.order)

    # -- one step on its own ----------------------------------------------------

    async def probe(self, step_id: str, row_id: Optional[str], call: bool) -> dict[str, Any]:
        try:
            target = self.m.step(step_id)
        except KeyError:
            raise ItemError("rejected", f"the manifest has no step {step_id!r}; it has: "
                            + ", ".join(s.id for s in self.m.steps)) from None
        await self._find_relay(required=call)
        await self._load_source()
        self.frozen = True
        for step in self.m.steps:
            if step.id == step_id:
                break
            await self._step(step)
        selected = self._selected(target)
        out: dict[str, Any] = {
            "step": target.id, "uses": target.uses, "step_hash": target.hash, "video_id": self.video_id,
            "source_rows": len(self.order), "rows_selected": len(selected),
            # What the earlier steps have recorded for this video, which is all this step can see.
            "earlier_steps": {sid: t.__dict__ for sid, t in self.tally.items()},
        }
        if target.uses != "code":
            out["settings"] = target.call_settings()
        if row_id is not None and row_id not in selected:
            out["row"] = {"row_id": row_id, "known": row_id in self.rows, "selected": False}
            return out
        if not selected:
            return out
        if target.group:
            size = target.max_rows or len(selected)
            at = selected.index(row_id) // size * size if row_id else 0
            rids = selected[at:at + size]
        elif target.uses == "code":
            rids = [row_id] if row_id else selected[:target.rows_per_call or len(selected)]
        else:
            rids = [row_id or selected[0]]
        out["row_ids"] = rids
        self.frozen = False
        if target.uses == "code":
            out["input"] = [{"row_id": rid, **self._inputs(target, rid)} for rid in rids]
            if call:
                out["rows"] = [self._row_view(r) for r in await self._run_code(target, rids)]
            return out
        if not call:
            req = await self._request(target, rids)
            out["request"] = self._new_call(target, req, req["text"])["request"]
            return out
        if target.group:
            rows = await self._run_group(target, rids)
        else:
            rows = [r for r in [await self._run_model_row(target, rids[0])] if r is not None]
        if self.stop is not None:
            raise ItemError(self.stop.kind, f"{target.id}: {self.stop}", cost_usd=self.cost)
        out["rows"] = [self._row_view(r) for r in rows]
        out["calls"] = list(self.call_log.values())
        out["cost_usd"] = round(self.cost, 6)
        return out

    @staticmethod
    def _row_view(rec: dict[str, Any]) -> dict[str, Any]:
        return {k: rec.get(k) for k in ("row_id", "start", "end", "state", "output", "error_kind", "error",
                                         "cost_usd", "call_ids")}

    # -- selecting rows --------------------------------------------------------

    def _selected(self, step: Step) -> list[str]:
        base = self.present.get(step.rows_from, set())
        out = []
        for rid in self.order:
            if rid not in base:
                continue
            if step.where is not None and not matches(step.where, _getter(self.rows[rid], step.rows_from,
                                                                          self.layers)):
                continue
            out.append(rid)
        return out

    def _inputs(self, step: Step, rid: str) -> dict[str, Any]:
        row = self.rows[rid]
        out = {}
        for layer, name in step.read:
            key = f"{layer}.{name}"
            if key in row.values:
                out[key] = row.values[key]
        return out

    async def _step(self, step: Step) -> None:
        tally = self.tally.setdefault(step.id, _Tally())
        selected = self._selected(step)
        recorded = await self.s.rows.get_step_rows(step.hash, selected)
        # Missing rows, and rows that failed before, are run. The job's max_attempts
        # bounds the tries within a run.
        # After the run's first try at the video, only rows that got no answer.
        todo = [rid for rid in selected if rid not in recorded or recorded[rid]["state"] == "failed"
                and (self.first or recorded[rid].get("error_kind") in _UNANSWERED_KINDS)]
        if self.frozen:
            todo = []
        tally.reused = sum(1 for rid in selected if rid in recorded and rid not in todo
                           and recorded[rid]["state"] == "ok")
        # A row waits while a step it takes rows from, reads or depends on has not
        # settled it (failed, or itself waiting). Running it without that answer
        # would record an ok row that is then reused after the answer comes in.
        upstream = ({layer for layer, _ in step.read} | set(step.depends_on) | {step.rows_from}) - {SOURCE}
        waiting = {rid for rid in self.order if any(rid in self.unsettled.get(u, ()) for u in upstream)}
        if waiting and step.group:
            # A group call sees the video's rows together: hold all of it, not part.
            waiting |= set(todo)
        todo = [rid for rid in todo if rid not in waiting]
        if todo:
            if step.uses == "code":
                results = await self._run_code(step, todo)
            elif step.group:
                results = await self._run_groups(step, todo)
            else:
                results = await asyncio.gather(*(self._run_model_row(step, rid) for rid in todo))
            await self.s.rows.put_step_rows([r for r in results if r is not None])
            if self.call_log:
                calls, self.call_log = list(self.call_log.values()), {}
                try:
                    await self.s.rows.put_calls(calls)
                except Exception:  # noqa: BLE001 - the rows are kept; the record of the calls is extra
                    log.exception("could not keep %d call record(s) for %s", len(calls), step.id)
            recorded = await self.s.rows.get_step_rows(step.hash, selected)

        ok = set()
        failed = set()
        for rid in selected:
            rec = recorded.get(rid)
            if rec is None or rid in waiting and rec["state"] != "ok":
                continue
            if rec["state"] == "ok":
                ok.add(rid)
                for k, v in (rec["output"] or {}).items():
                    self.rows[rid].values[f"{step.id}.{k}"] = v
            elif rec["state"] == "dropped":
                tally.dropped += 1
            else:
                tally.failed += 1
                failed.add(rid)
                self.failed_kinds.add(rec.get("error_kind") or "")
        tally.ok = len(ok)
        tally.waiting = len(waiting - ok)
        self.present[step.id] = ok
        self.unsettled[step.id] = (waiting - ok) | failed

    def _record(self, step: Step, rid: str, state: str, output: Any = None, kind: Optional[str] = None,
                error: Optional[str] = None, cost: float = 0.0,
                calls: Optional[list[str]] = None) -> dict[str, Any]:
        row = self.rows[rid]
        return {"step_hash": step.hash, "row_id": rid, "video_id": self.video_id, "step": step.id,
                "manifest": self.m.name, "state": state, "output": output, "error_kind": kind,
                "error": (error or "")[:2000] or None, "cost_usd": cost, "start": row.start, "end": row.end,
                "call_ids": list(calls or [])}

    # -- model steps ---------------------------------------------------------

    async def _frames_for(self, step: Step, start: Optional[float], end: Optional[float]) -> list[Any]:
        f = step.frames
        if f is None:
            return []
        if start is None:
            lo, hi = None, None
        else:
            lo = max(0.0, start - f.before)
            hi = (end if end is not None else start) + f.after
            hi = max(hi, lo + 1.0 / f.fps)
        key = (lo, hi, f.fps, f.max_side)
        lock = self._frame_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key not in self._frames:
                span = None if lo is None else hi - lo
                n = f.max if span is None else max(1, min(f.max, round(span * f.fps)))
                self._frames[key] = await self.s.frames(self.video_id, lo, hi, f.fps, f.max_side, n)
        return self._frames[key]

    def _prompt(self, step: Step, rid: str) -> str:
        row = self.rows[rid]
        text, used = _fill(self.m.files[step.prompt_path], row)
        extra = {k: v for k, v in self._inputs(step, rid).items() if k not in used}
        when = (f"This row is about {_fmt_time(row.start)}" +
                ("" if row.end is None or row.end == row.start else f" to {_fmt_time(row.end)}") + ".")
        parts = [text.strip(), when]
        if extra:
            parts.append("Fields for this row:\n" + json.dumps(extra, ensure_ascii=False, indent=1))
        if step.api == CHAT:
            parts.append("Answer with one JSON object that matches the required schema.")
        return "\n\n".join(parts)

    async def _request(self, step: Step, rids: list[str]) -> dict[str, Any]:
        """What a call for these rows is made of: the text, the frames, the schema
        the answer must match. One row, or the rows of one group call."""
        if not step.group:
            row = self.rows[rids[0]]
            return {"row_ids": rids, "text": self._prompt(step, rids[0]), "schema": step.output_schema,
                    "frames": await self._frames_for(step, row.start, row.end)}
        row_schema = dict(step.output_schema)
        props = {"row_id": {"type": "string"}, **(row_schema.get("properties") or {})}
        item = {**row_schema, "properties": props,
                "required": ["row_id", *[r for r in row_schema.get("required") or [] if r != "row_id"]]}
        schema = {"type": "object", "required": ["rows"], "additionalProperties": False,
                  "properties": {"rows": {"type": "array", "items": item}}}
        prompt_text, _ = _fill(self.m.files[step.prompt_path], self.rows[rids[0]])
        listing = [{"row_id": rid, "start": self.rows[rid].start, "end": self.rows[rid].end,
                    **self._inputs(step, rid)} for rid in rids]
        text = "\n\n".join([prompt_text.strip(),
                            f"Rows ({len(rids)}), in time order:\n" + json.dumps(listing, ensure_ascii=False, indent=1),
                            'Answer with {"rows": [...]}: one entry per row, each with its row_id.'])
        starts = [self.rows[r].start for r in rids if self.rows[r].start is not None]
        ends = [self.rows[r].end or self.rows[r].start for r in rids if self.rows[r].start is not None]
        frames = await self._frames_for(step, min(starts), max(ends)) if starts else \
            await self._frames_for(step, None, None)
        return {"row_ids": rids, "text": text, "schema": schema, "frames": frames}

    def _new_call(self, step: Step, req: dict[str, Any], prompt: str) -> dict[str, Any]:
        """The record of one call, before it is made. Fills in `sent` and the
        final prompt on the request (a model that takes fewer frames gets them
        thinned, and is told so)."""
        if step.uses == "agent":
            req["sent"], req["prompt"] = [], prompt
            return {
                "call_id": f"call_{uuid.uuid4().hex[:16]}", "step_hash": step.hash, "step": step.id,
                "manifest": self.m.name, "video_id": self.video_id, "row_ids": list(req["row_ids"]),
                "model": step.model,
                "request": {
                    "kind": "agent", "system": step.system or None,
                    "prompt": _clip(prompt, MAX_KEPT_PROMPT_CHARS),
                    "settings": {"max_turns": step.max_turns, "timeout": step.timeout_seconds},
                    "schema": req["schema"],
                },
                "response": None, "error": None, "checks": [], "cost_usd": 0.0,
            }
        frames = req["frames"]
        if self.s.fit is None:
            sent = frames
        elif self.relay_base:
            sent = self.s.fit(step.model, frames, base_url=self.relay_base)
        else:
            sent = self.s.fit(step.model, frames)
        if len(sent) < len(frames):
            prompt = (f"{prompt}\n\n(The frames below are {len(sent)} of the {len(frames)} in this window, "
                      "evenly spaced: the model takes no more in one request.)")
        req["sent"], req["prompt"] = sent, prompt
        stamps = lambda fs: [getattr(f, "timestamp", None) for f in fs]
        return {
            "call_id": f"call_{uuid.uuid4().hex[:16]}", "step_hash": step.hash, "step": step.id,
            "manifest": self.m.name, "video_id": self.video_id, "row_ids": list(req["row_ids"]),
            "model": step.model,
            "request": {
                **({"kind": step.api} if step.api != CHAT else {}),
                "system": step.system if step.api == CHAT else None,
                "prompt": _clip(prompt, MAX_KEPT_PROMPT_CHARS),
                "settings": {"max_tokens": step.max_tokens, "thinking": step.thinking,
                             "temperature": step.temperature, "params": step.params, "repair": step.repair}
                if step.api == CHAT else {"api": step.api, "params": step.params, **step.api_files},
                "schema": req["schema"],
                "frames": {"taken": len(frames), "sent": len(sent), "taken_at": stamps(frames),
                           "sent_at": stamps(sent), "max_side": step.frames.max_side if step.frames else None},
            },
            "response": None, "error": None, "checks": [], "cost_usd": 0.0,
        }

    @staticmethod
    def _response(call: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if not call:
            return None
        out = {k: v for k, v in call.items() if k not in ("answer", "thinking", "checks")}
        out["answer"] = _clip(call.get("answer"), MAX_KEPT_CHARS)
        out["thinking"] = _clip(call.get("thinking"), MAX_KEPT_CHARS)
        return out

    async def _call(self, step: Step, req: dict[str, Any]) -> tuple[Any, float, list[str]]:
        """The call for a request, recorded. With `repair` on the step, one more
        call if the answer does not match the schema. Returns the output, the
        cost and the ids of the call records."""
        cost = 0.0
        ids: list[str] = []
        prompt = req["text"]
        schema = req["schema"]
        agent = step.uses == "agent"
        if agent:
            if self.s.agent is None:
                raise ModelCallError("unavailable", "this engine cannot run agent steps")
            options = {"system": step.system or None, "model": step.model, "max_turns": step.max_turns,
                       "timeout": step.timeout_seconds}
            if self.relay_id:
                options["relay_id"] = self.relay_id
                options.update(self._charge())
            if self.owner:
                options["public"] = True      # a user's session sees public videos only
                options["owner"] = self.owner  # and is theirs
            if self.on_progress is not None:
                options["on_progress"] = self.on_progress
            slots = self._agent_slots.setdefault(step.id, asyncio.Semaphore(step.at_once))
        else:
            options = {"system": step.system, "max_tokens": step.max_tokens, "thinking": step.thinking,
                       "temperature": step.temperature, "params": step.params}
            if step.api != CHAT:
                options.update(api=step.api, api_files=step.api_files)
            if self.relay_id:
                options["relay_id"] = self.relay_id
                options.update(self._charge())
            slots = self.calls
        tries = 2 if step.repair and not agent else 1
        for n in range(tries):
            if self.stop is not None:
                self.stop.call_ids = ids
                raise self.stop
            async with slots:
                rec = self._new_call(step, req, prompt)
                began = time.monotonic()
                try:
                    if self.on_progress is not None:
                        self.on_progress({"phase": "starting" if agent else "model", "phase_since": time.time(),
                                          "model": step.model})
                    if agent:
                        answer = await self.s.agent(self.video_id, req["prompt"], schema, options)
                    else:
                        answer = await self.s.model(step.model, req["prompt"], req["sent"], schema, options)
                except ModelCallError as exc:
                    self.cost += exc.cost_usd
                    if exc.kind in _STOP_KINDS:
                        self.stop = self.stop or exc
                    else:
                        rec.update(response=self._response(exc.call), cost_usd=exc.cost_usd,
                                   error={"kind": exc.kind, "message": str(exc)[:2000],
                                          "seconds": round(time.monotonic() - began, 2)},
                                   checks=list((exc.call or {}).get("checks") or []))
                        self.call_log[rec["call_id"]] = rec
                        ids.append(rec["call_id"])
                    exc.cost_usd += cost
                    exc.call_ids = ids
                    raise
            cost += answer.cost_usd
            self.cost += answer.cost_usd
            if self.on_progress is not None and not agent:
                self.on_progress({"turns": n + 1, "cost_usd": self.cost})
            rec.update(response=self._response(answer.call), cost_usd=answer.cost_usd,
                       checks=list((answer.call or {}).get("checks") or []))
            self.call_log[rec["call_id"]] = rec
            ids.append(rec["call_id"])
            try:
                output = check_row_output(answer.output, schema)
                rec["checks"].append({"check": "schema", "ok": True})
                return output, cost, ids
            except OutputError as exc:
                rec["checks"].append({"check": "schema", "ok": False, "message": str(exc)})
                if n == tries - 1:
                    err = ModelCallError("bad_answer", f"the answer does not match the schema: {exc}", cost)
                    err.call_ids = ids
                    raise err from None
                prompt = (f"{req['text']}\n\nYour previous answer did not match the schema ({exc}). "
                          "Answer again with one JSON object that matches it.")
        raise AssertionError("unreachable")

    async def _run_model_row(self, step: Step, rid: str) -> Optional[dict[str, Any]]:
        try:
            req = await self._request(step, [rid])
            output, cost, ids = await self._call(step, req)
        except ModelCallError as exc:
            if exc.kind in _STOP_KINDS:
                return None             # not recorded: the row runs again on the next attempt
            return self._record(step, rid, "failed", kind=exc.kind, error=str(exc), cost=exc.cost_usd,
                                calls=exc.call_ids)
        except Exception as exc:        # frames could not be read, and the like
            return self._record(step, rid, "failed", kind="error", error=f"{type(exc).__name__}: {exc}")
        return self._record(step, rid, "ok", output=output, cost=cost, calls=ids)

    async def _run_groups(self, step: Step, todo: list[str]) -> list[dict[str, Any]]:
        size = step.max_rows or len(todo)
        chunks = [todo[i:i + size] for i in range(0, len(todo), size)]
        done = await asyncio.gather(*(self._run_group(step, chunk) for chunk in chunks))
        return [r for chunk in done for r in chunk]

    async def _run_group(self, step: Step, rids: list[str]) -> list[dict[str, Any]]:
        try:
            req = await self._request(step, rids)
            answer, cost, ids = await self._call(step, req)
        except ModelCallError as exc:
            if exc.kind in _STOP_KINDS:
                return []
            share = exc.cost_usd / len(rids)
            return [self._record(step, rid, "failed", kind=exc.kind, error=str(exc), cost=share,
                                 calls=exc.call_ids) for rid in rids]
        except Exception as exc:
            return [self._record(step, rid, "failed", kind="error", error=f"{type(exc).__name__}: {exc}")
                    for rid in rids]
        share = cost / len(rids)
        checks = self.call_log[ids[-1]]["checks"] if ids and ids[-1] in self.call_log else []
        by_id = {}
        for entry in answer.get("rows") or []:
            if isinstance(entry, dict) and entry.get("row_id") in rids:
                by_id.setdefault(entry["row_id"], entry)
        out = []
        for rid in rids:
            entry = by_id.get(rid)
            if entry is None:
                checks.append({"check": "row_present", "row_id": rid, "ok": False,
                               "message": "the answer had no entry for this row"})
                out.append(self._record(step, rid, "failed", kind="bad_answer",
                                        error="the answer had no entry for this row", cost=share, calls=ids))
                continue
            try:
                out.append(self._record(step, rid, "ok", output=check_row_output(entry, step.output_schema),
                                        cost=share, calls=ids))
            except OutputError as exc:
                checks.append({"check": "row_schema", "row_id": rid, "ok": False, "message": str(exc)})
                out.append(self._record(step, rid, "failed", kind="bad_answer", error=str(exc), cost=share,
                                        calls=ids))
        return out

    # -- code steps --------------------------------------------------------------

    async def _run_code(self, step: Step, todo: list[str]) -> list[dict[str, Any]]:
        size = step.rows_per_call or len(todo)
        out: list[dict[str, Any]] = []
        for i in range(0, len(todo), size):
            batch = todo[i:i + size]
            rows = [{"row_id": rid, **self._inputs(step, rid)} for rid in batch]
            answer = None
            for tries in range(2):      # one more try after a timeout or an exception
                try:
                    answer = await run_code_step(self.m.files, step.entry_path, step.entry_function, rows,
                                                 seconds=step.code_seconds, memory_mb=step.code_memory_mb)
                    break
                except CodeStepError as exc:
                    if tries == 1 or exc.kind == "bad_output":
                        out += [self._record(step, rid, "failed", kind=f"code_{exc.kind}", error=str(exc))
                                for rid in batch]
                        break
            if answer is None:
                continue
            kept = {r["row_id"]: r for r in answer}
            for rid in batch:
                if rid not in kept:
                    out.append(self._record(step, rid, "dropped"))
                    continue
                try:
                    out.append(self._record(step, rid, "ok", output=check_row_output(kept[rid], step.output_schema)))
                except OutputError as exc:
                    out.append(self._record(step, rid, "failed", kind="bad_answer", error=str(exc)))
        return out

    # -- publishing ---------------------------------------------------------------

    async def _publish(self, step: Step) -> None:
        if self.unsettled.get(step.id):
            # Some rows failed or wait on failed ones: leave what is published alone
            # until they settle, but say on it that this run could not replace it.
            if self.s.stale is not None:
                kinds = sorted(k or "unknown" for k in self.failed_kinds)
                await self.s.stale(self.video_id, step.publish, {
                    "run_id": self.run_id, "manifest": self.m.name, "version": self.m.version,
                    "manifest_hash": self.m.hash, "step": step.id, "rows_not_settled": len(self.unsettled[step.id]),
                    "error_kinds": kinds, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
            return
        rows = []
        for rid in self.order:
            if rid not in self.present.get(step.id, set()):
                continue
            row = self.rows[rid]
            data = {k.split(".", 1)[1]: v for k, v in row.values.items() if k.startswith(f"{step.id}.")}
            text = next((data[k] for k in ("text", "line", "label", "caption") if isinstance(data.get(k), str)), "")
            rows.append({"start": row.start, "end": row.end, "text": text, "data": {**data, "row_id": rid}})
        await self.s.publish(self.video_id, step.publish, rows, {
            "origin": "job", "manifest": self.m.name, "version": self.m.version,
            "manifest_hash": self.m.hash, "step": step.id, "step_hash": step.hash})
