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
recorded as failed, later steps go on without it, and every later attempt at
the video (a retry in the same run, or a new run) runs only rows that are
missing or failed. Only a rate limit, the
engine's spend cap, or the engine refusing calls ends the item early, so the
job can slow down or wait.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol

from ambient.jobs.executors import ItemError, ItemResult
from ambient.jobs.manifest import (
    SOURCE,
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
MAX_FRAMES_PER_CALL = 64
# Set by the jobs worker from the run: only a "full" run publishes; a "trial"
# run (a sample) keeps its rows in the job tables, out of search.
RUN_KIND_KEY = "_run_kind"
MAX_SOURCE_ROWS = 20000
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)\}")
# Errors that end the item so the whole job can react (slow down or wait).
_STOP_KINDS = {"rate_limit", "spend_cap", "engine_paused"}


class RowsFailed(ItemError):
    """Some rows failed: the video is tried again later. `summary` has the
    counts per step, as a finished video's output does."""

    def __init__(self, message: str, summary: dict[str, Any], cost_usd: float) -> None:
        super().__init__("rows_failed", message, cost_usd=cost_usd)
        self.summary = summary


# --- services ---------------------------------------------------------------

class RowStore(Protocol):
    async def get_step_rows(self, step_hash: str, row_ids: list[str]) -> dict[str, dict[str, Any]]: ...
    async def put_step_rows(self, rows: list[dict[str, Any]]) -> None: ...


@dataclass
class ModelAnswer:
    output: Any               # parsed JSON
    cost_usd: float = 0.0


class ModelCallError(Exception):
    """`kind`: rate_limit, timeout, server, spend_cap, engine_paused, bad_answer."""

    def __init__(self, kind: str, message: str, cost_usd: float = 0.0) -> None:
        super().__init__(message)
        self.kind = kind
        self.cost_usd = cost_usd


@dataclass
class Services:
    rows: RowStore
    # (video_id, layer) -> the layer's annotations on that video
    source: Callable[[str, str], Awaitable[list[dict[str, Any]]]]
    # (video_id, start, end, fps, max_side, max_frames) -> frames; start/end None = the whole video
    frames: Callable[..., Awaitable[list[Any]]]
    # (model, text, frames, schema) -> ModelAnswer, raising ModelCallError
    model: Callable[[str, str, list[Any], dict[str, Any]], Awaitable[ModelAnswer]]
    # (video_id, layer, rows, source) -> None; rows are {start, end, text, data}
    publish: Callable[[str, str, list[dict[str, Any]], dict[str, Any]], Awaitable[None]]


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


def _fmt_time(t: Optional[float]) -> str:
    return "the whole video" if t is None else f"{t:.1f}s"


# --- the executor -------------------------------------------------------------

@dataclass
class _Tally:
    ok: int = 0
    reused: int = 0
    dropped: int = 0
    failed: int = 0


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
                        publish=spec.get(RUN_KIND_KEY, "full") == "full")
        try:
            return await asyncio.wait_for(run.go(), timeout)
        except asyncio.TimeoutError:
            raise ItemError("timeout", f"the video took longer than {timeout:g} s; finished rows are kept",
                            cost_usd=run.cost) from None


class _VideoRun:
    def __init__(self, services: Services, manifest: Manifest, video_id: str, calls: int,
                 publish: bool = True) -> None:
        self.s = services
        self.publish = publish
        self.m = manifest
        self.video_id = video_id
        self.calls = asyncio.Semaphore(max(1, calls))
        self.cost = 0.0
        self.rows: dict[str, Row] = {}
        self.order: list[str] = []
        self.present: dict[str, set[str]] = {}            # step id -> row ids it answered (ok)
        self.tally: dict[str, _Tally] = {}
        self.stop: Optional[ModelCallError] = None
        self.layers = {SOURCE, *(st.id for st in manifest.steps)}
        self._frames: dict[tuple, list[Any]] = {}
        self._frame_locks: dict[tuple, asyncio.Lock] = {}

    async def go(self) -> ItemResult:
        started = time.monotonic()
        try:
            annotations = await self.s.source(self.video_id, self.m.source_layer)
        except FileNotFoundError as exc:
            raise ItemError("missing", f"no such video: {exc}") from None
        for row in source_rows(self.video_id, self.m.source_layer, annotations[:MAX_SOURCE_ROWS]):
            self.rows[row.id] = row
            self.order.append(row.id)
        self.present[SOURCE] = set(self.order)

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
            # Not finished: the job tries the video again (only its failed rows run),
            # and a video that still has failed rows is never reused as done.
            worst = max(self.tally.items(), key=lambda kv: kv[1].failed)
            raise RowsFailed(f"{failed} row(s) failed, most at step {worst[0]}: "
                             + json.dumps(summary["steps"]), summary, self.cost)
        return ItemResult(cost_usd=self.cost, output=summary)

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
        # Missing rows, and rows that failed before: every attempt at the video tries
        # those again. The job's max_attempts bounds the tries within a run.
        todo = [rid for rid in selected if rid not in recorded or recorded[rid]["state"] == "failed"]
        tally.reused = sum(1 for rid in selected if rid in recorded and rid not in todo
                           and recorded[rid]["state"] == "ok")
        if todo:
            if step.uses == "code":
                results = await self._run_code(step, todo)
            elif step.group:
                results = await self._run_groups(step, todo)
            else:
                results = await asyncio.gather(*(self._run_model_row(step, rid) for rid in todo))
            await self.s.rows.put_step_rows([r for r in results if r is not None])
            recorded = await self.s.rows.get_step_rows(step.hash, selected)

        ok = set()
        for rid in selected:
            rec = recorded.get(rid)
            if rec is None:
                continue
            if rec["state"] == "ok":
                ok.add(rid)
                for k, v in (rec["output"] or {}).items():
                    self.rows[rid].values[f"{step.id}.{k}"] = v
            elif rec["state"] == "dropped":
                tally.dropped += 1
            else:
                tally.failed += 1
        tally.ok = len(ok)
        self.present[step.id] = ok

    def _record(self, step: Step, rid: str, state: str, output: Any = None, kind: Optional[str] = None,
                error: Optional[str] = None, cost: float = 0.0) -> dict[str, Any]:
        row = self.rows[rid]
        return {"step_hash": step.hash, "row_id": rid, "video_id": self.video_id, "step": step.id,
                "manifest": self.m.name, "state": state, "output": output, "error_kind": kind,
                "error": (error or "")[:2000] or None, "cost_usd": cost, "start": row.start, "end": row.end}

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
                n = MAX_FRAMES_PER_CALL if span is None else max(1, min(MAX_FRAMES_PER_CALL, round(span * f.fps)))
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
        parts.append("Answer with one JSON object that matches the required schema.")
        return "\n\n".join(parts)

    async def _call(self, step: Step, text: str, frames: list[Any], schema: dict[str, Any]) -> tuple[Any, float]:
        """One model call, plus one more try if the answer does not match the schema."""
        cost = 0.0
        prompt = text
        for tries in range(2):
            if self.stop is not None:
                raise self.stop
            async with self.calls:
                try:
                    answer = await self.s.model(step.model, prompt, frames, schema)
                except ModelCallError as exc:
                    self.cost += exc.cost_usd
                    if exc.kind in _STOP_KINDS:
                        self.stop = self.stop or exc
                    exc.cost_usd += cost
                    raise
            cost += answer.cost_usd
            self.cost += answer.cost_usd
            try:
                return check_row_output(answer.output, schema), cost
            except OutputError as exc:
                if tries == 1:
                    raise ModelCallError("bad_answer", f"the answer does not match the schema: {exc}", cost)
                prompt = (f"{text}\n\nYour previous answer did not match the schema ({exc}). "
                          "Answer again with one JSON object that matches it.")
        raise AssertionError("unreachable")

    async def _run_model_row(self, step: Step, rid: str) -> Optional[dict[str, Any]]:
        row = self.rows[rid]
        try:
            frames = await self._frames_for(step, row.start, row.end)
            output, cost = await self._call(step, self._prompt(step, rid), frames, step.output_schema)
        except ModelCallError as exc:
            if exc.kind in _STOP_KINDS:
                return None             # not recorded: the row runs again on the next attempt
            return self._record(step, rid, "failed", kind=exc.kind, error=str(exc), cost=exc.cost_usd)
        except Exception as exc:        # frames could not be read, and the like
            return self._record(step, rid, "failed", kind="error", error=f"{type(exc).__name__}: {exc}")
        return self._record(step, rid, "ok", output=output, cost=cost)

    async def _run_groups(self, step: Step, todo: list[str]) -> list[dict[str, Any]]:
        size = step.max_rows or len(todo)
        chunks = [todo[i:i + size] for i in range(0, len(todo), size)]
        done = await asyncio.gather(*(self._run_group(step, chunk) for chunk in chunks))
        return [r for chunk in done for r in chunk]

    async def _run_group(self, step: Step, rids: list[str]) -> list[dict[str, Any]]:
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
        try:
            frames = await self._frames_for(step, min(starts), max(ends)) if starts else \
                await self._frames_for(step, None, None)
            answer, cost = await self._call(step, text, frames, schema)
        except ModelCallError as exc:
            if exc.kind in _STOP_KINDS:
                return []
            share = exc.cost_usd / len(rids)
            return [self._record(step, rid, "failed", kind=exc.kind, error=str(exc), cost=share) for rid in rids]
        except Exception as exc:
            return [self._record(step, rid, "failed", kind="error", error=f"{type(exc).__name__}: {exc}")
                    for rid in rids]
        share = cost / len(rids)
        by_id = {}
        for entry in answer.get("rows") or []:
            if isinstance(entry, dict) and entry.get("row_id") in rids:
                by_id.setdefault(entry["row_id"], entry)
        out = []
        for rid in rids:
            entry = by_id.get(rid)
            if entry is None:
                out.append(self._record(step, rid, "failed", kind="bad_answer",
                                        error="the answer had no entry for this row", cost=share))
                continue
            try:
                out.append(self._record(step, rid, "ok", output=check_row_output(entry, step.output_schema),
                                        cost=share))
            except OutputError as exc:
                out.append(self._record(step, rid, "failed", kind="bad_answer", error=str(exc), cost=share))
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
        if not self.present.get(step.id) and any(t.failed for t in self.tally.values()):
            return              # nothing came through, because rows failed: leave what is published alone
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
