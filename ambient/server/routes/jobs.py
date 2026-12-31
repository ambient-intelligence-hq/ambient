"""Jobs REST API: run one recipe over many videos.

  recipe   a versioned prompt + model settings + output schema
  sample   a named, fixed list of video ids
  run      one recipe version over a list of videos, with a concurrency limit and a budget

Full key only: these routes are not available in the public scope.

A request with X-Ambient-Owner acts for that user (Studio sends it for anyone
who is not an admin). Their recipes, samples, runs, rows and call records are
theirs alone: they see no one else's and no one else sees theirs, except
admins, who send no owner and see every run. A user's job may name public
videos only, runs its model calls on the user's own relay, has no code steps,
and never publishes a layer.
"""
from __future__ import annotations

import random
import re
from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, Query, Request

from ambient.config import settings
from ambient.server import pricing
from ambient.server import relay as relays
from ambient.server.auth import require_api_key
from ambient.jobs.manifest import ManifestError, load_manifest, recipe_spec
from ambient.jobs.manifest.apis import CHAT, api_of
from ambient.jobs.manifest.docs import list_topics, read_topic, topic_for
from ambient.server.errors import APIError, bad_request, conflict, not_found
from ambient.server.scope import is_public, owner_of, public_video_ids, require_scope_allows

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


def _space(request: Request) -> str:
    """Whose recipes and samples a request reads and writes: the owner's, or
    the shared space ('') for an admin."""
    return owner_of(request) or ""


def _check_spec(spec: Any, owner: Optional[str] = None) -> dict:
    if not isinstance(spec, dict):
        raise bad_request("spec must be an object")
    executor = spec.get("executor") or "engine"
    if executor not in _EXECUTORS:
        raise bad_request(f"spec.executor must be one of: {', '.join(_EXECUTORS)}")
    if owner and executor != "manifest":
        # The other executors run on the server's own key.
        raise APIError(403, "forbidden", "only manifests can be saved and run for a user")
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
            out = {**spec, **recipe_spec(files)}
        except ManifestError as exc:
            raise APIError(400, "invalid_manifest", f"the manifest has {len(exc.problems)} problem(s)",
                           {"problems": [{"where": w, "problem": p, "docs": topic_for(w)}
                                         for w, p in exc.problems]})
        if owner:
            code = [st["id"] for st in out.get("steps") or [] if st.get("uses") == "code"]
            if code:
                # Code steps run Python on the server, which suits the operator's own manifests only.
                raise APIError(403, "code_steps_not_allowed",
                               f"code steps ({', '.join(code)}) run Python on the server and are for admins "
                               "only until they run in a sandbox; use model or agent steps, or a filter "
                               "(rows: <step> where ...)", {"steps": code})
        return out
    return {**spec, "executor": executor}


async def _collection_items(request: Request, ref: str) -> list[str]:
    index = getattr(request.app.state, "index", None)
    col = await index.get_collection(ref) if index is not None else None
    if col is None or (owner_of(request) and not is_public(col)):
        raise not_found("collection", str(ref))
    files = await request.app.state.store.find_files(collection_id=col["id"], limit=_MAX_ITEMS)
    return sorted(f["video_id"] for f in files)


async def _items_from(request: Request, body: dict) -> tuple[list[str], Optional[str]]:
    """The item list a sample or run names, and where it came from."""
    given = [k for k in ("items", "collection_id", "sample") if body.get(k)]
    if len(given) != 1:
        raise bad_request("pass exactly one of: items, collection_id, sample")
    if body.get("sample"):
        sample = await _jobs(request).get_sample(str(body["sample"]), _space(request))
        if sample is None:
            raise not_found("sample", str(body["sample"]))
        if owner_of(request):
            await public_video_ids(request, sample["items"])   # still public?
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
        if owner_of(request):
            await public_video_ids(request, items[:_MAX_ITEMS + 1])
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
    spec = _check_spec(body.get("spec"), owner_of(request))
    version = await _jobs(request).save_recipe(name, spec, _space(request))
    return {"type": "job_recipe", "name": name, "version": version, "spec": spec}


@router.get("/recipes/{name}")
async def get_recipe(name: str, request: Request, version: Optional[int] = Query(None)) -> dict:
    rec = await _jobs(request).get_recipe(name, version, _space(request))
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
        await _jobs(request).save_sample(name, items, owner=_space(request))
    except ValueError as exc:
        raise conflict(str(exc))
    return {"type": "job_sample", "name": name, "count": len(items), "source": source, "items": items}


@router.get("/samples/{name}")
async def get_sample(name: str, request: Request) -> dict:
    rec = await _jobs(request).get_sample(name, _space(request))
    if rec is None:
        raise not_found("sample", name)
    return {"type": "job_sample", "count": len(rec["items"]), **_plain(rec)}


# --- runs --------------------------------------------------------------------

async def _run_resource(request: Request, run_id: str) -> dict:
    p = await _jobs(request).progress(run_id, owner_of(request))
    if p is None:
        raise not_found("run", run_id)
    return {"type": "job_run", **_plain(p)}


@router.post("/runs", status_code=201)
async def start_run(request: Request, body: dict[str, Any] = Body(...)) -> dict:
    """Start a run. Body: `recipe` (and optional `version`), one of `sample` / `collection_id` / `items`,
    and `kind`, `concurrency`, `budget_usd`, `max_attempts`, `reuse`, `relay_id`.

    `relay_id` sends the run's model calls, agent steps' sessions included,
    through that relay, on its user's key (/v1/relay): manifests only. The run
    pauses (`needs_relay`) while no relay is connected and resumes by itself."""
    store = _jobs(request)
    owner = owner_of(request)
    rec = await store.get_recipe(_name(body.get("recipe"), "recipe"), body.get("version"), _space(request))
    if rec is None:
        raise not_found("recipe", str(body.get("recipe")))
    if owner:
        # Saved before the rules for users changed, or by other means: check again.
        _check_spec(rec["spec"], owner)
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
    relay_id = _relay_for(owner, body.get("relay_id"))
    if relay_id is not None and spec.get("executor") != "manifest":
        raise bad_request("relay_id is for manifest runs only")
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
        if "table" in manifest.source:
            # A query that cannot run fails every video the same way: find out now, on the first.
            from ambient.jobs.executors import ItemError
            from ambient.jobs.manifest_run import MAX_SOURCE_ROWS, table_rows
            from ambient.jobs.manifest_services import table_query
            try:
                table_rows(items[0], await table_query(request.app.state.store, getattr(request.app.state, "index", None),
                                                       items[0], manifest.source["table"]["query"], MAX_SOURCE_ROWS))
            except FileNotFoundError:
                raise not_found("video", items[0])
            except ItemError as exc:
                raise APIError(400, "invalid_table_source", f"{exc} (checked on {items[0]})")
        # An agent step without a model runs on the engine's agent model.
        models = sorted({st.model or settings.agent_model for st in manifest.steps if st.uses != "code"})
        if models and budget <= 0:
            raise bad_request("budget_usd is required for a manifest with model or agent steps; "
                              "the run pauses when it is reached")
        if relay_id:
            for st in manifest.steps:
                if st.uses == "agent":
                    try:
                        relays.check_session_model(st.model or settings.agent_model)
                    except ValueError as exc:
                        raise bad_request(f"step {st.id}: {exc}")
        unpriced = [m for m in models if not pricing.is_priced(m)]
        if unpriced and relay_id:
            # The budget protects the user's money here, not the server's, and
            # providers like OpenRouter report each call's cost with the answer.
            warnings.append(f"no price for {', '.join(unpriced)}: the budget counts the cost the provider "
                            "reports with each answer, and nothing for calls where it reports none")
        elif unpriced:
            raise bad_request(
                f"no price for {', '.join(unpriced)}, so this run's budget could not count their calls. "
                "Prices are the operator's to set: MODEL_PRICES on the server, as JSON "
                '({"<model>": {"input_per_mtok": usd, "output_per_mtok": usd}}).')
    elif budget <= 0:
        warnings.append("no budget_usd: this run has no spend limit")
    # A manifest reuses its finished work row by row (step rows), so reusing a
    # whole video from an earlier run adds nothing, and would stop a full run
    # from publishing a video that a trial run already did.
    reuse = body.get("reuse", True) is not False and spec.get("executor") != "manifest"
    if spec.get("executor") == "manifest":
        try:    # call records past their keep time go when a new run starts
            await store.prune_calls(settings.job_call_retention_days)
            await store.prune_probes(settings.job_call_retention_days)
        except Exception:  # noqa: BLE001 - housekeeping must not stop a run
            pass
    run_id = await store.create_run(
        rec["name"], rec["version"], items, concurrency=concurrency, budget_usd=budget, kind=kind,
        source=source, max_attempts=max_attempts, reuse=reuse, relay_id=relay_id, owner=owner or "")
    if owner and any(st.get("publish") for st in spec.get("steps") or []):
        warnings.append("a user's run publishes no layer: its rows stay with the run")
    if relay_id and not await _relay_connected(request, relay_id):
        warnings.append("no relay is connected for this relay_id: the run waits (paused, needs_relay) "
                        "and starts by itself when one connects")
    return {**await _run_resource(request, run_id), "warnings": warnings}


def _relay_for(owner: Optional[str], given: Any) -> Optional[str]:
    """The relay a run or a try goes through. A user's always goes through
    their own (the relay id Studio gives is the user's id): never the
    server's key, and never someone else's relay."""
    relay_id = None
    if given is not None:
        try:
            relay_id = relays.check_relay_id(given)
        except ValueError as exc:
            raise bad_request(str(exc))
    if owner:
        if relay_id is not None and relay_id != owner:
            raise APIError(403, "forbidden", "a user's jobs go through their own relay only")
        return owner
    return relay_id


async def _relay_connected(request: Request, relay_id: str) -> bool:
    broker = getattr(request.app.state, "broker", None)
    if getattr(broker, "redis", None) is None:
        return False
    return await relays.connected(broker, relay_id)


@router.get("/runs")
async def list_runs(request: Request, status: Optional[str] = Query(None), limit: int = Query(50, ge=1, le=200)) -> dict:
    """Runs, newest first: a user's own, or for an admin everyone's (each with its `owner`)."""
    rows = await _jobs(request).list_runs(status, limit, owner_of(request))
    return {"data": [{"type": "job_run", **_plain(r)} for r in rows]}


@router.get("/runs/{run_id}")
async def get_run(run_id: str, request: Request) -> dict:
    """Progress, spend so far, cost and time per item, and failures by kind."""
    return await _run_resource(request, run_id)


@router.get("/runs/{run_id}/recipe")
async def run_recipe(run_id: str, request: Request) -> dict:
    """The recipe version a run used, from its owner's space: what an admin's
    page needs for a member's run, whose recipe `GET /recipes/{name}` (the
    caller's own space) would not find."""
    store = _jobs(request)
    run = await store.get_run(run_id, owner_of(request))
    if run is None:
        raise not_found("run", run_id)
    rec = await store.get_recipe(run["recipe_name"], run["recipe_version"], run.get("owner") or "")
    if rec is None:
        raise not_found("recipe", f"{run['recipe_name']}@{run['recipe_version']}")
    return {"type": "job_recipe", **_plain(rec)}


@router.get("/runs/{run_id}/items")
async def list_items(run_id: str, request: Request, state: Optional[str] = Query(None),
                     after: int = Query(-1), limit: int = Query(100, ge=1, le=1000)) -> dict:
    """Items in order, with each one's output, cost and error. Page with `after` = the last `position`."""
    store = _jobs(request)
    if await store.get_run(run_id, owner_of(request)) is None:
        raise not_found("run", run_id)
    if state is not None and state not in ("pending", "running", "done", "failed"):
        raise bad_request("state must be pending, running, done or failed")
    rows = await store.page_items(run_id, state, after, limit)
    return {"data": [{"type": "job_item", **_plain(r)} for r in rows], "has_more": len(rows) >= limit,
            "last_position": rows[-1]["position"] if rows else after}


async def _manifest_run(request: Request, run_id: str) -> tuple[dict, dict]:
    store = _jobs(request)
    run = await store.get_run(run_id, owner_of(request))
    if run is None:
        raise not_found("run", run_id)
    rec = await store.get_recipe(run["recipe_name"], run["recipe_version"], run.get("owner") or "")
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
    by state (ok, dropped, failed), how many this run made and how many it reused
    from earlier runs, and what the new ones cost (reused rows cost nothing now)."""
    run, spec = await _manifest_run(request, run_id)
    steps = spec.get("steps") or []
    counts = await _jobs(request).run_step_counts(run_id, [st["hash"] for st in steps])
    return {"run_id": run_id, "kind": run["kind"], "data": [
        {"type": "job_step", **st, **{k: 0 for k in ("ok", "dropped", "failed", "new", "reused")},
         "cost_usd": 0.0, "reused_cost_usd": 0.0,
         **counts.get(st["hash"], {})} for st in steps]}


@router.get("/runs/{run_id}/rows")
async def run_rows(run_id: str, request: Request, step: str = Query(...), state: Optional[str] = Query(None),
                   video_id: Optional[str] = Query(None), offset: int = Query(0, ge=0),
                   limit: int = Query(100, ge=1, le=500)) -> dict:
    """For a manifest run: one step's rows on the run's videos, with each row's
    output (or error) and its moment id, `<video_id>@<start>-<end>`."""
    run, spec = await _manifest_run(request, run_id)
    hashes = {st["id"]: st["hash"] for st in spec.get("steps") or []}
    if step not in hashes:
        raise bad_request(f"no step {step!r}; this manifest has: {', '.join(hashes)}")
    if state is not None and state not in ("ok", "dropped", "failed"):
        raise bad_request("state must be ok, dropped or failed")
    rows = await _jobs(request).run_step_rows(run_id, hashes[step], state=state, video_id=video_id,
                                              offset=offset, limit=limit)
    window = _window(spec, step)
    calls = await _jobs(request).get_calls(sorted({c for r in rows for c in r.get("call_ids") or []}),
                                           run.get("owner") or "")
    return {"data": [{"type": "job_step_row", "step": step, "row_id": r["row_id"], "video_id": r["video_id"],
                      "start": r["start_s"], "end": r["end_s"], "moment_id": _moment(r, window), "state": r["state"],
                      "output": r["output"], "error_kind": r["error_kind"], "error": r["error"],
                      "attempts": r["attempts"], "cost_usd": r["cost_usd"],
                      # The model calls behind this row, oldest first: the facts in short.
                      # GET /v1/jobs/calls/{call_id} has the whole record. A record past
                      # its keep time is listed by id only.
                      "calls": [_call_brief(c, calls.get(c)) for c in r.get("call_ids") or []]} for r in rows],
            "has_more": len(rows) >= limit, "next_offset": offset + len(rows)}


@router.post("/runs/{run_id}/export")
async def export_run(run_id: str, request: Request, body: dict[str, Any] = Body(default={})) -> dict:
    """For a manifest run: write its rows as one Parquet file and return a link
    that works for an hour, with the file's columns and a dataset card for it.
    Body: `steps` (ids; default every step). Each row carries where its video
    came from (Hub repo, commit, file, seconds). The file replaces the one an
    earlier call for this run made. Push it where you like: the engine sends
    it nowhere."""
    from ambient.server import run_export
    run, spec = await _manifest_run(request, run_id)
    steps = body.get("steps")
    if steps is not None and (not isinstance(steps, list) or not all(isinstance(s, str) and s for s in steps)):
        raise bad_request("steps must be a list of step ids")
    try:
        return await run_export.export(_jobs(request), request.app.state.store,
                                       getattr(request.app.state, "index", None), run, spec, steps)
    except run_export.ExportError as exc:
        raise APIError(exc.status, exc.code, str(exc))


def _call_brief(call_id: str, call: Optional[dict]) -> dict:
    if call is None:
        return {"call_id": call_id, "kept": False}
    req, resp = call.get("request") or {}, call.get("response") or {}
    usage = resp.get("usage") or {}
    return {"call_id": call_id, "kept": True, "model": call.get("model"), "rows_in_call": len(call.get("row_ids") or []),
            "finish_reason": resp.get("finish_reason"),
            "tokens_in": usage.get("prompt_tokens", usage.get("input_tokens")),
            "tokens_out": usage.get("completion_tokens", usage.get("output_tokens")),
            "max_tokens": (req.get("settings") or {}).get("max_tokens"),
            # Agent steps: one session, many model requests.
            **({"kind": "agent", "session_id": resp.get("session_id"), "max_turns": (req.get("settings") or {}).get("max_turns"),
                "model_requests": resp.get("model_requests"), "tool_calls": resp.get("tool_calls")}
               if req.get("kind") == "agent" else {}),
            "answer_chars": (resp.get("answer") or {}).get("chars"),
            "thinking_chars": (resp.get("thinking") or {}).get("chars"),
            "frames_taken": (req.get("frames") or {}).get("taken"), "frames_sent": (req.get("frames") or {}).get("sent"),
            "seconds": resp.get("seconds", (call.get("error") or {}).get("seconds")),
            "error": call.get("error"), "checks": call.get("checks") or [], "cost_usd": call.get("cost_usd")}


@router.get("/calls/{call_id}")
async def get_call(call_id: str, request: Request) -> dict:
    """One model call of a manifest run, as it happened: the system prompt, the
    prompt with its fields filled in, the settings, the frames taken and sent
    (their times), then the provider's finish reason, token usage, the answer
    and the thinking as they came, and the checks the engine ran on the answer.
    Long texts are cut (`cut: true`, with the full length in `chars`)."""
    call = await _jobs(request).get_call(call_id, owner_of(request))
    if call is None:
        raise not_found("call", call_id)
    return {"type": "job_call", **_plain(call)}


@router.post("/manifests/probe")
async def probe_manifest(request: Request, body: dict[str, Any] = Body(...)) -> dict:
    """One step of a manifest on one video, without a run.

    Body: `manifest` (the files, saved or not) or `recipe` (+ `version`);
    `video_id`; `step`; `row_id` (default: the step's first row on the video;
    for a `group: video` step, the rows of the call that row is in); `call`.

    With `call` false (the default) nothing is sent to a model: the answer is
    what the step would send (`request`: prompt, system, settings, frames), or
    for a code step the rows it would be given (`input`). With `call` true the
    call is made (it costs what a call costs) or the code is run, and `rows`
    and `calls` say what came back. Either way nothing is recorded: no step
    rows, no call records.

    A step sees the rows that earlier steps have already recorded for the
    video (`earlier_steps` counts them), so run a trial on the video first.
    """
    svc = getattr(request.app.state, "jobs", None)
    if svc is None:
        raise APIError(503, "unavailable", "jobs are not running on this server")
    owner = owner_of(request)
    if body.get("manifest") is not None:
        spec = _check_spec({"executor": "manifest", "manifest": body["manifest"]}, owner)
    elif body.get("recipe"):
        rec = await svc.store.get_recipe(str(body["recipe"]), body.get("version"), owner or "")
        if rec is None:
            raise not_found("recipe", str(body["recipe"]))
        spec = rec["spec"]
        if spec.get("executor") != "manifest":
            raise bad_request("this recipe is not a manifest")
        if owner:
            _check_spec(spec, owner)
    else:
        raise bad_request("pass manifest (its files) or recipe")
    video_id, step = body.get("video_id"), body.get("step")
    if not isinstance(video_id, str) or not video_id or not isinstance(step, str) or not step:
        raise bad_request("video_id and step are required")
    row_id = body.get("row_id")
    if row_id is not None and not isinstance(row_id, str):
        raise bad_request("row_id must be a string")
    relay_id = _relay_for(owner, body.get("relay_id"))
    if owner:
        await public_video_ids(request, [video_id])
    from ambient.jobs.executors import ItemError
    if body.get("call") and body.get("background"):
        return await _start_probe(request, svc, spec, video_id, step, row_id, relay_id, owner,
                                  wait=body.get("wait"))
    try:
        out = await svc._manifest_executor().probe(spec, video_id, step, row_id=row_id, call=bool(body.get("call")),
                                                   relay_id=relay_id, owner=owner)
    except ItemError as exc:
        if exc.kind == "missing":
            raise not_found("video", video_id)
        raise APIError(400 if exc.kind == "rejected" else 409, exc.kind, str(exc))
    return {"type": "job_probe", "called": bool(body.get("call")), **out}


_PROBE_ID = re.compile(r"^prb_[0-9a-f]{16}$")
_MAX_PROBE_WAIT = 240.0   # under Node's 300 s fetch limit in Studio


def _probes(request: Request):
    """The probes of this worker (ambient/jobs/probes.py), made on first use."""
    probes = getattr(request.app.state, "job_probes", None)
    if probes is None:
        from ambient.jobs.probes import Probes
        from ambient.server.runner import request_session_stop

        broker = getattr(request.app.state, "broker", None)
        sessions = getattr(request.app.state, "store", None)

        async def session_status(session_id: str) -> Optional[str]:
            get = getattr(sessions, "get_session", None)
            rec = await get(session_id) if get is not None else None
            return (rec or {}).get("status")

        probes = Probes(_jobs(request), lambda sid: request_session_stop(broker, sid), session_status)
        request.app.state.job_probes = probes
    return probes


def _provider_host(url: Optional[str]) -> Optional[str]:
    from urllib.parse import urlparse
    return (urlparse(url).netloc or None) if url else None


async def _start_probe(request: Request, svc: Any, spec: dict, video_id: str, step: str,
                       row_id: Optional[str], relay_id: Optional[str], owner: Optional[str],
                       wait: Any) -> dict:
    """try_step in the background: a probe record the caller can follow
    (GET /probes/{id}), stop (POST /probes/{id}/stop) and read the end of."""
    import asyncio

    from ambient.jobs.executors import ItemError

    manifest = load_manifest(spec["manifest"])
    try:
        target = manifest.step(step)
    except KeyError:
        raise bad_request(f"the manifest has no step {step!r}; it has: "
                          + ", ".join(s.id for s in manifest.steps)) from None
    model = None if target.uses == "code" else (target.model or (settings.agent_model if target.uses == "agent"
                                                                  else settings.llm_model))
    provider = _provider_host(settings.llm_base_url)
    broker = getattr(request.app.state, "broker", None)
    if relay_id:
        # The relay's own provider, as it reported it; none while it is offline.
        info = await relays.info(broker, relay_id) if getattr(broker, "redis", None) is not None else None
        provider = _provider_host((info or {}).get("provider_base_url"))
    executor = svc._manifest_executor()

    async def run_probe(on_progress):
        try:
            return await executor.probe(spec, video_id, step, row_id=row_id, call=True, relay_id=relay_id,
                                        owner=owner, on_progress=on_progress)
        except asyncio.TimeoutError:
            raise ItemError("timeout", "the step did not finish within the probe's time limit") from None

    probes = _probes(request)
    probe_id = await probes.start(run_probe, owner=owner or "", manifest=manifest.name, step=target.id,
                                  uses=target.uses, model=model, video_id=video_id, relay_id=relay_id,
                                  provider=provider)
    try:
        seconds = min(max(float(wait or 0), 0.0), _MAX_PROBE_WAIT)
    except (TypeError, ValueError):
        seconds = 0.0
    await probes.wait(probe_id, seconds)
    return _plain(await probes.view(probe_id, owner) or {})


@router.get("/probes/{probe_id}")
async def get_probe(probe_id: str, request: Request) -> dict:
    """A probe: status (running, done, failed, stopped, lost), progress (phase,
    turns, tool calls, spend so far, sessions), and when it ended, its result
    or a failure record (where, kind, message, what to do)."""
    if not _PROBE_ID.match(probe_id):
        raise not_found("probe", probe_id)
    view = await _probes(request).view(probe_id, owner_of(request))
    if view is None:
        raise not_found("probe", probe_id)
    return _plain(view)


@router.post("/probes/{probe_id}/stop")
async def stop_probe(probe_id: str, request: Request) -> dict:
    """Stop a probe and its sessions, from any worker. Answers once they have
    ended (or after a short wait, with sessions_running naming any that have not)."""
    if not _PROBE_ID.match(probe_id):
        raise not_found("probe", probe_id)
    view = await _probes(request).stop(probe_id, owner_of(request))
    if view is None:
        raise not_found("probe", probe_id)
    return _plain(view)


@router.get("/docs")
async def job_docs() -> dict:
    """The topics of the manifest reference."""
    return {"data": list_topics(), "has_more": False}


@router.get("/docs/{topic}")
async def job_doc(topic: str) -> dict:
    """One topic of the manifest reference, as text. Defaults and examples
    come from the code that checks and runs manifests."""
    try:
        return {"type": "job_doc", **read_topic(topic)}
    except KeyError:
        raise APIError(404, "not_found", f"no topic {topic!r}; topics: {', '.join(t['topic'] for t in list_topics())}")


@router.get("/models")
async def job_models(request: Request, model: list[str] = Query(default=[])) -> dict:
    """What this engine knows about models for manifest steps: the price it
    counts calls at (none means calls are costed at $0), how many images and
    inline bytes one request is planned to carry (measured, or a default), the
    request it takes (`api`: chat unless it is known to take another), and
    what was measured about the deployment. Without `model`, the models the
    LLM endpoint itself lists."""
    import dataclasses

    import httpx

    from ambient import media_budget as mb
    from ambient.capabilities import resolve

    listed: Optional[str] = None
    ids = [m for m in model if m]
    if not ids:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(f"{(settings.llm_base_url or '').rstrip('/')}/models",
                                        headers={"Authorization": f"Bearer {settings.llm_api_key}"})
                resp.raise_for_status()
                ids = sorted({m["id"] for m in resp.json().get("data") or [] if isinstance(m, dict) and m.get("id")})
        except Exception as exc:  # noqa: BLE001 - reported as it is
            listed = f"the endpoint did not list its models: {type(exc).__name__}: {str(exc)[:200]}"
    data = []
    for mid in ids[:500]:
        budget = mb.budget_for(settings.llm_base_url, mid)
        caps = resolve(settings.llm_base_url, mid)
        measured = None
        if caps is not None:
            measured = {k: (sorted(v) if isinstance(v, (set, frozenset)) else list(v) if isinstance(v, tuple) else v)
                        for k, v in dataclasses.asdict(caps).items()}
        data.append({"type": "job_model", "model": mid, "api": api_of(mid) or CHAT,
                     "price": pricing._find_pricing(mid),
                     "request": {"images": budget.images, "inline_bytes": budget.inline_bytes,
                                 "source": budget.source},
                     "measured": measured})
    return {"data": data, **({"note": listed} if listed else {})}


@router.post("/runs/{run_id}/retry", status_code=201)
async def retry_run(run_id: str, request: Request, body: dict[str, Any] = Body(default={})) -> dict:
    """A new run of the same recipe version over this run's failed videos. For a
    manifest only the rows that are missing or failed run again. Takes
    `budget_usd` and `concurrency` (default: this run's)."""
    store = _jobs(request)
    run = await store.get_run(run_id, owner_of(request))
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
    rec = await store.get_recipe(run["recipe_name"], run["recipe_version"], run.get("owner") or "")
    manifest = ((rec or {}).get("spec") or {}).get("executor") == "manifest"
    new_id = await store.create_run(
        run["recipe_name"], run["recipe_version"], failed, concurrency=concurrency, budget_usd=budget,
        kind=run["kind"], source=f"retry:{run_id}", max_attempts=run["max_attempts"], reuse=not manifest,
        relay_id=run.get("relay_id"), owner=run.get("owner") or "")
    return await _run_resource(request, new_id)


async def _set(request: Request, run_id: str, status: str, reason: Optional[str] = None) -> dict:
    store = _jobs(request)
    if await store.get_run(run_id, owner_of(request)) is None:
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
        if await _jobs(request).get_run(run_id, owner_of(request)) is None:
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
        if await store.get_run(rid, owner_of(request)) is None:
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
