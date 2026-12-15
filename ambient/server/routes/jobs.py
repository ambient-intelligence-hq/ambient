"""Jobs REST API: run one recipe over many videos.

  recipe   a versioned prompt + model settings + output schema
  sample   a named, fixed list of video ids
  run      one recipe version over a list of videos, with a concurrency limit and a budget

Full key only: these routes are not available in the public scope.
"""
from __future__ import annotations

import random
import re
from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, Query, Request

from ambient.config import settings
from ambient.server import pricing
from ambient.server.auth import require_api_key
from ambient.jobs.manifest import ManifestError, load_manifest, recipe_spec
from ambient.server.errors import APIError, bad_request, conflict, not_found
from ambient.server.scope import require_scope_allows

router = APIRouter(prefix="/v1/jobs", dependencies=[Depends(require_api_key), Depends(require_scope_allows)])

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_EXECUTORS = ("engine", "manifest", "fake")
_MAX_ITEMS = 200_000


def _jobs(request: Request):
    svc = getattr(request.app.state, "jobs", None)
    if svc is None:
        raise APIError(503, "unavailable", "jobs are not running on this server")
    return svc.store


def _plain(row: dict[str, Any]) -> dict[str, Any]:
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in row.items()}


def _name(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _NAME.match(value):
        raise bad_request(f"{what} must be 1-64 characters: letters, digits, '_', '.', '-'")
    return value


def _check_spec(spec: Any) -> dict:
    if not isinstance(spec, dict):
        raise bad_request("spec must be an object")
    executor = spec.get("executor") or "engine"
    if executor not in _EXECUTORS:
        raise bad_request(f"spec.executor must be one of: {', '.join(_EXECUTORS)}")
    if executor == "engine":
        if not isinstance(spec.get("prompt"), str) or not spec["prompt"].strip():
            raise bad_request("spec.prompt is required: the message sent for every video")
        if spec.get("mode", "fast") not in ("fast", "agent"):
            raise bad_request("spec.mode must be 'fast' or 'agent'")
        if spec.get("output_schema") is not None and not isinstance(spec["output_schema"], dict):
            raise bad_request("spec.output_schema must be a JSON schema object")
    if executor == "manifest":
        files = spec.get("manifest")
        if not isinstance(files, dict) or not files:
            raise bad_request("spec.manifest must be the manifest's files: {path: text}")
        try:
            return {**spec, **recipe_spec(files)}
        except ManifestError as exc:
            raise APIError(400, "invalid_manifest", f"the manifest has {len(exc.problems)} problem(s)",
                           {"problems": [{"where": w, "problem": p} for w, p in exc.problems]})
    return {**spec, "executor": executor}


async def _collection_items(request: Request, ref: str) -> list[str]:
    index = getattr(request.app.state, "index", None)
    col = await index.get_collection(ref) if index is not None else None
    if col is None:
        raise not_found("collection", str(ref))
    files = await request.app.state.store.find_files(collection_id=col["id"], limit=_MAX_ITEMS)
    return sorted(f["video_id"] for f in files)


async def _items_from(request: Request, body: dict) -> tuple[list[str], Optional[str]]:
    """The item list a sample or run names, and where it came from."""
    given = [k for k in ("items", "collection_id", "sample") if body.get(k)]
    if len(given) != 1:
        raise bad_request("pass exactly one of: items, collection_id, sample")
    if body.get("sample"):
        sample = await _jobs(request).get_sample(str(body["sample"]))
        if sample is None:
            raise not_found("sample", str(body["sample"]))
        return sample["items"], f"sample:{sample['name']}"
    if body.get("collection_id"):
        items = await _collection_items(request, str(body["collection_id"]))
        count = body.get("count")
        if count is not None:
            if not isinstance(count, int) or count < 1:
                raise bad_request("count must be a positive integer")
            if count < len(items):
                items = sorted(random.Random(int(body.get("seed") or 0)).sample(items, count))
        source = f"collection:{body['collection_id']}"
    else:
        items = body["items"]
        if not isinstance(items, list) or not all(isinstance(x, str) and x for x in items):
            raise bad_request("items must be a list of video ids")
        source = None
    if not items:
        raise bad_request("there are no videos to run on")
    if len(items) > _MAX_ITEMS:
        raise bad_request(f"at most {_MAX_ITEMS} videos per run")
    return list(items), source


# --- recipes -----------------------------------------------------------------

@router.post("/recipes", status_code=201)
async def save_recipe(request: Request, body: dict[str, Any] = Body(...)) -> dict:
    """Save a recipe. A changed spec becomes the next version; the same spec returns the current one."""
    name = _name(body.get("name"), "name")
    spec = _check_spec(body.get("spec"))
    version = await _jobs(request).save_recipe(name, spec)
    return {"type": "job_recipe", "name": name, "version": version, "spec": spec}


@router.get("/recipes/{name}")
async def get_recipe(name: str, request: Request, version: Optional[int] = Query(None)) -> dict:
    rec = await _jobs(request).get_recipe(name, version)
    if rec is None:
        raise not_found("recipe", name if version is None else f"{name}@{version}")
    return {"type": "job_recipe", **_plain(rec)}


# --- samples -----------------------------------------------------------------

@router.post("/samples", status_code=201)
async def save_sample(request: Request, body: dict[str, Any] = Body(...)) -> dict:
    """Save a fixed list of videos under a name: `items`, or `collection_id` with optional `count` and `seed`."""
    name = _name(body.get("name"), "name")
    items, source = await _items_from(request, {k: v for k, v in body.items() if k != "sample"})
    try:
        await _jobs(request).save_sample(name, items)
    except ValueError as exc:
        raise conflict(str(exc))
    return {"type": "job_sample", "name": name, "count": len(items), "source": source, "items": items}


@router.get("/samples/{name}")
async def get_sample(name: str, request: Request) -> dict:
    rec = await _jobs(request).get_sample(name)
    if rec is None:
        raise not_found("sample", name)
    return {"type": "job_sample", "count": len(rec["items"]), **_plain(rec)}


# --- runs --------------------------------------------------------------------

async def _run_resource(request: Request, run_id: str) -> dict:
    p = await _jobs(request).progress(run_id)
    if p is None:
        raise not_found("run", run_id)
    return {"type": "job_run", **_plain(p)}


@router.post("/runs", status_code=201)
async def start_run(request: Request, body: dict[str, Any] = Body(...)) -> dict:
    """Start a run. Body: `recipe` (and optional `version`), one of `sample` / `collection_id` / `items`,
    and `kind`, `concurrency`, `budget_usd`, `max_attempts`, `reuse`."""
    store = _jobs(request)
    rec = await store.get_recipe(_name(body.get("recipe"), "recipe"), body.get("version"))
    if rec is None:
        raise not_found("recipe", str(body.get("recipe")))
    items, source = await _items_from(request, body)
    kind = body.get("kind") or "trial"
    if kind not in ("trial", "full"):
        raise bad_request("kind must be 'trial' or 'full'")
    try:
        concurrency = int(body.get("concurrency") or 4)
        budget = float(body.get("budget_usd") or 0)
        max_attempts = int(body.get("max_attempts") or 3)
    except (TypeError, ValueError):
        raise bad_request("concurrency, budget_usd and max_attempts must be numbers")
    if not 1 <= concurrency <= settings.jobs_max_concurrency:
        raise bad_request(f"concurrency must be between 1 and {settings.jobs_max_concurrency}")
    if not 1 <= max_attempts <= 10:
        raise bad_request("max_attempts must be between 1 and 10")
    spec = rec["spec"]
    warnings = []
    if spec.get("executor") == "engine":
        if budget <= 0:
            raise bad_request("budget_usd is required for a run that calls a model; the run pauses when it is reached")
        mode = spec.get("mode") or "fast"
        model = spec.get("model") or (settings.llm_model if mode == "fast" else settings.agent_model)
        if not spec.get("price") and not pricing.is_priced(model):
            raise bad_request(
                f"model {model!r} has no price, so this run's budget could not count its calls. "
                "Set MODEL_PRICES on the server, or add spec.price "
                "({'input_per_mtok': ..., 'output_per_mtok': ...}) to the recipe.")
    elif spec.get("executor") == "manifest":
        manifest = load_manifest(spec["manifest"])
        models = sorted({st.model for st in manifest.steps if st.uses == "model"})
        if models and budget <= 0:
            raise bad_request("budget_usd is required for a manifest with model steps; the run pauses when it is reached")
        unpriced = [m for m in models if not pricing.is_priced(m)]
        if unpriced:
            raise bad_request(
                f"no price for {', '.join(unpriced)}, so this run's budget could not count their calls. "
                "Set MODEL_PRICES on the server.")
    elif budget <= 0:
        warnings.append("no budget_usd: this run has no spend limit")
    # A manifest reuses its finished work row by row (step rows), so reusing a
    # whole video from an earlier run adds nothing, and would stop a full run
    # from publishing a video that a trial run already did.
    reuse = body.get("reuse", True) is not False and spec.get("executor") != "manifest"
    run_id = await store.create_run(
        rec["name"], rec["version"], items, concurrency=concurrency, budget_usd=budget, kind=kind,
        source=source, max_attempts=max_attempts, reuse=reuse)
    return {**await _run_resource(request, run_id), "warnings": warnings}


@router.get("/runs")
async def list_runs(request: Request, status: Optional[str] = Query(None), limit: int = Query(50, ge=1, le=200)) -> dict:
    rows = await _jobs(request).list_runs(status, limit)
    return {"data": [{"type": "job_run", **_plain(r)} for r in rows]}


@router.get("/runs/{run_id}")
async def get_run(run_id: str, request: Request) -> dict:
    """Progress, spend so far, cost and time per item, and failures by kind."""
    return await _run_resource(request, run_id)


@router.get("/runs/{run_id}/items")
async def list_items(run_id: str, request: Request, state: Optional[str] = Query(None),
                     after: int = Query(-1), limit: int = Query(100, ge=1, le=1000)) -> dict:
    """Items in order, with each one's output, cost and error. Page with `after` = the last `position`."""
    store = _jobs(request)
    if await store.get_run(run_id) is None:
        raise not_found("run", run_id)
    if state is not None and state not in ("pending", "running", "done", "failed"):
        raise bad_request("state must be pending, running, done or failed")
    rows = await store.page_items(run_id, state, after, limit)
    return {"data": [{"type": "job_item", **_plain(r)} for r in rows], "has_more": len(rows) >= limit,
            "last_position": rows[-1]["position"] if rows else after}


async def _manifest_run(request: Request, run_id: str) -> tuple[dict, dict]:
    store = _jobs(request)
    run = await store.get_run(run_id)
    if run is None:
        raise not_found("run", run_id)
    rec = await store.get_recipe(run["recipe_name"], run["recipe_version"])
    spec = (rec or {}).get("spec") or {}
    if spec.get("executor") != "manifest":
        raise bad_request("this run's recipe is not a manifest")
    return run, spec


def _window(spec: dict, step_id: str) -> tuple[float, float]:
    """Seconds before and after a row's time that a step looked at: its own
    frames, or for a step without frames the first model step's."""
    try:
        manifest = load_manifest(spec["manifest"])
    except (ManifestError, KeyError):
        return 8.0, 0.0
    steps = [manifest.step(step_id)] + [st for st in manifest.steps if st.frames is not None]
    frames = next((st.frames for st in steps if st.frames is not None), None)
    return (frames.before, frames.after) if frames else (8.0, 0.0)


def _moment(row: dict, window: tuple[float, float]) -> Optional[str]:
    """A moment id for a row. A row at a point in time gets the window around
    it that the step looked at, at least a second long."""
    start, end = row.get("start_s"), row.get("end_s")
    if start is None:
        return None
    end = start if end is None else end
    if end <= start:
        start, end = max(0.0, start - window[0]), end + window[1]
        end = max(end, start + 1.0)
    return f"{row['video_id']}@{round(start, 2):g}-{round(end, 2):g}"


@router.get("/runs/{run_id}/steps")
async def run_steps(run_id: str, request: Request) -> dict:
    """For a manifest run: each step in order, with its rows on the run's videos
    by state (ok, dropped, failed) and what they cost."""
    run, spec = await _manifest_run(request, run_id)
    steps = spec.get("steps") or []
    counts = await _jobs(request).run_step_counts(run_id, [st["hash"] for st in steps])
    return {"run_id": run_id, "kind": run["kind"], "data": [
        {"type": "job_step", **st, **{k: 0 for k in ("ok", "dropped", "failed")}, "cost_usd": 0.0,
         **counts.get(st["hash"], {})} for st in steps]}


@router.get("/runs/{run_id}/rows")
async def run_rows(run_id: str, request: Request, step: str = Query(...), state: Optional[str] = Query(None),
                   video_id: Optional[str] = Query(None), offset: int = Query(0, ge=0),
                   limit: int = Query(100, ge=1, le=500)) -> dict:
    """For a manifest run: one step's rows on the run's videos, with each row's
    output (or error) and its moment id, `<video_id>@<start>-<end>`."""
    _, spec = await _manifest_run(request, run_id)
    hashes = {st["id"]: st["hash"] for st in spec.get("steps") or []}
    if step not in hashes:
        raise bad_request(f"no step {step!r}; this manifest has: {', '.join(hashes)}")
    if state is not None and state not in ("ok", "dropped", "failed"):
        raise bad_request("state must be ok, dropped or failed")
    rows = await _jobs(request).run_step_rows(run_id, hashes[step], state=state, video_id=video_id,
                                              offset=offset, limit=limit)
    window = _window(spec, step)
    return {"data": [{"type": "job_step_row", "step": step, "row_id": r["row_id"], "video_id": r["video_id"],
                      "start": r["start_s"], "end": r["end_s"], "moment_id": _moment(r, window), "state": r["state"],
                      "output": r["output"], "error_kind": r["error_kind"], "error": r["error"],
                      "attempts": r["attempts"], "cost_usd": r["cost_usd"]} for r in rows],
            "has_more": len(rows) >= limit, "next_offset": offset + len(rows)}


@router.post("/runs/{run_id}/retry", status_code=201)
async def retry_run(run_id: str, request: Request, body: dict[str, Any] = Body(default={})) -> dict:
    """A new run of the same recipe version over this run's failed videos. For a
    manifest only the rows that are missing or failed run again. Takes
    `budget_usd` and `concurrency` (default: this run's)."""
    store = _jobs(request)
    run = await store.get_run(run_id)
    if run is None:
        raise not_found("run", run_id)
    failed = [it["item_id"] for it in await store.list_items(run_id) if it["state"] == "failed"]
    if not failed:
        raise conflict("this run has no failed videos")
    try:
        budget = float(body.get("budget_usd") if body.get("budget_usd") is not None else run["budget_usd"])
        concurrency = int(body.get("concurrency") or run["concurrency"])
    except (TypeError, ValueError):
        raise bad_request("budget_usd and concurrency must be numbers")
    if not 1 <= concurrency <= settings.jobs_max_concurrency:
        raise bad_request(f"concurrency must be between 1 and {settings.jobs_max_concurrency}")
    rec = await store.get_recipe(run["recipe_name"], run["recipe_version"])
    manifest = ((rec or {}).get("spec") or {}).get("executor") == "manifest"
    new_id = await store.create_run(
        run["recipe_name"], run["recipe_version"], failed, concurrency=concurrency, budget_usd=budget,
        kind=run["kind"], source=f"retry:{run_id}", max_attempts=run["max_attempts"], reuse=not manifest)
    return await _run_resource(request, new_id)


async def _set(request: Request, run_id: str, status: str, reason: Optional[str] = None) -> dict:
    store = _jobs(request)
    if await store.get_run(run_id) is None:
        raise not_found("run", run_id)
    if not await store.set_status(run_id, status, reason):
        raise conflict("the run is already finished or cancelled")
    return await _run_resource(request, run_id)


@router.post("/runs/{run_id}/pause")
async def pause_run(run_id: str, request: Request) -> dict:
    """Stop taking new items. Items already in flight finish."""
    return await _set(request, run_id, "paused", "by_hand")


@router.post("/runs/{run_id}/resume")
async def resume_run(run_id: str, request: Request, body: dict[str, Any] = Body(default={})) -> dict:
    """Carry on. Pass `budget_usd` to raise the budget of a run that paused on it."""
    if body.get("budget_usd") is not None:
        try:
            budget = float(body["budget_usd"])
        except (TypeError, ValueError):
            raise bad_request("budget_usd must be a number")
        if await _jobs(request).get_run(run_id) is None:
            raise not_found("run", run_id)
        await _jobs(request).set_budget(run_id, budget)
    return await _set(request, run_id, "running")


@router.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str, request: Request) -> dict:
    return await _set(request, run_id, "cancelled")


@router.get("/runs/{run_id}/compare/{other_id}")
async def compare_runs(run_id: str, other_id: str, request: Request, limit: int = Query(100, ge=1, le=1000)) -> dict:
    """Items both runs finished whose outputs differ (fields starting with `_` are ignored)."""
    store = _jobs(request)
    for rid in (run_id, other_id):
        if await store.get_run(rid) is None:
            raise not_found("run", rid)

    def clean(out: Any) -> Any:
        return {k: v for k, v in out.items() if not k.startswith("_")} if isinstance(out, dict) else out

    a = {i["item_id"]: i for i in await store.list_items(run_id)}
    b = {i["item_id"]: i for i in await store.list_items(other_id)}
    shared = [k for k in a if k in b]
    both = [k for k in shared if a[k]["state"] == "done" and b[k]["state"] == "done"]
    changed = [k for k in both if clean(a[k]["output"]) != clean(b[k]["output"])]
    return {"type": "job_comparison", "shared": len(shared), "finished_in_both": len(both), "changed": len(changed),
            "a": await _run_resource(request, run_id), "b": await _run_resource(request, other_id),
            "data": [{"item_id": k, "a": a[k]["output"], "b": b[k]["output"]} for k in changed[:limit]]}
