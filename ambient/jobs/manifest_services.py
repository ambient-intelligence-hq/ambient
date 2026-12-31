"""The real services a manifest run uses inside the engine: source annotations
from the video index, frames from the range proxy, model calls through the LLM
gateway (counted against the daily spend cap), and publishing to an annotation
layer. `ambient/server/jobs.py` builds them; tests use fakes instead.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from typing import Any, Callable, Optional

from ambient.config import settings
from ambient.jobs.manifest_run import ModelAnswer, ModelCallError, Services

log = logging.getLogger(__name__)

_THINK = re.compile(r"<think>.*?(</think>|$)", re.S)


def _parse_json(text: str) -> Any:
    """The first JSON object in an answer. Some models wrap it in a code fence or
    put a <think> block before or after it; both are ignored."""
    t = _THINK.sub("", text or "").strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t[4:] if t.lower().startswith("json") else t
    decoder = json.JSONDecoder()
    start = t.find("{")
    for _ in range(20):
        if start < 0:
            break
        try:
            value, _end = decoder.raw_decode(t, start)
            if isinstance(value, dict):
                return value
        except ValueError:
            pass
        start = t.find("{", start + 1)
    raise ModelCallError("bad_answer", f"no JSON object in the answer: {t[:200] or '(the answer is empty)'}")


def fit_frames(frames: list[Any], max_images: int, max_inline_bytes: Optional[int]) -> list[Any]:
    """Thin frames evenly (keeping the first and last) to what the model takes in
    one request: at most `max_images`, and data URLs within `max_inline_bytes`."""
    keep = list(frames)
    if max_images and len(keep) > max_images:
        n = max(1, max_images)
        if n == 1:
            keep = [keep[len(keep) // 2]]
        else:
            step = (len(keep) - 1) / (n - 1)
            keep = [keep[round(i * step)] for i in range(n)]
    if max_inline_bytes:
        size = lambda fs: sum(len(str(getattr(f, "frame_url", "") or "")) for f in fs)
        while len(keep) > 1 and size(keep) > max_inline_bytes:
            keep = keep[::2] if len(keep) > 2 else keep[:1]
    return keep


# The provider refused the request itself (its shape, its size, what is in it):
# the same request would be refused again, so the row fails and is not retried.
_REJECTED_STATUS = (400, 404, 413, 422)
# Worth sending again after a pause (as ambient/server/llm_client.py does).
_AGAIN_STATUS = (408, 429, 500, 502, 503, 504, 529)
_AGAIN_DELAYS = (2.0, 8.0)


# A 403 that is about what was sent (OpenRouter answers a flagged input this
# way), not about the key or the account.
_CONTENT_REFUSAL = re.compile(r"flagged|moderat|blocked|violat|safety|content polic", re.I)


def _status_kind(status: int, text: str = "") -> str:
    if status == 429:
        return "rate_limit"
    if status in _REJECTED_STATUS or status == 403 and _CONTENT_REFUSAL.search(text):
        return "rejected"
    return "timeout" if status == 408 else "server"


def _kind(exc: BaseException) -> str:
    text = str(exc)
    if "HTTP 429" in text or "rate limit" in text.lower():
        return "rate_limit"
    if any(text.startswith(f"HTTP {status} ") for status in _REJECTED_STATUS):
        return "rejected"
    if text.startswith("HTTP 403 ") and _CONTENT_REFUSAL.search(text):
        return "rejected"
    if isinstance(exc, asyncio.TimeoutError) or "timeout" in text.lower():
        return "timeout"
    return "server"


from ambient.jobs.manifest.docs import MAX_TRACE_LEN as MAX_TRACE_ENTRIES   # what an agent session did, kept in its record
from ambient.jobs.manifest.docs import MAX_TRACE_TEXT as MAX_TRACE_CHARS    # of one entry's text


def _cut(text: str, limit: int = MAX_TRACE_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + f"… ({len(text)} chars)"


# An agent step follows its session by asking for new events: every POLL_SECONDS[0]
# right after one, backing off to POLL_SECONDS[1] while none come.
POLL_SECONDS = (0.5, 5.0)


_VIDEO_ID = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")


async def table_query(store: Any, index: Any, video_id: str, query: str, max_rows: int) -> dict[str, Any]:
    """A table source's query, for one video: run in the tables worker (its own
    process, read-only, no files and no network) over the collection's own
    tables, with the video as a filter outside the query. Raises ItemError
    saying what to fix."""
    from ambient.index import tables
    from ambient.jobs.executors import ItemError
    from ambient.server import tables as server_tables
    rec = await store.get_file(video_id) if store is not None else None
    if rec is None:
        raise FileNotFoundError(video_id)
    if not _VIDEO_ID.match(video_id):
        raise ItemError("rejected", "this video's id cannot be used in a table query")
    collection = await index.get_collection(rec["collection_id"]) if index is not None and rec.get("collection_id") else None
    if collection is None:
        raise ItemError("rejected", "a table source needs a video that is in a collection")
    sql = f"SELECT * FROM (\n{query}\n) AS source_rows WHERE video_id = '{video_id}'"
    try:
        path = await server_tables._path(collection)
        return await asyncio.to_thread(tables.run, path, "query", sql, max_rows=max_rows,
                                       timeout_s=settings.tables_query_timeout_s,
                                       memory_mb=settings.tables_query_memory_mb)
    except tables.TablesError as exc:
        if exc.code == "no_tables":
            raise ItemError("rejected", "this video's collection has no tables to query: " + str(exc)) from None
        if exc.code == "timeout":
            raise ItemError("rejected", f"the table source's query took more than "
                            f"{settings.tables_query_timeout_s:g}s for one video") from None
        hint = " (the query must return a video_id column)" if "video_id" in str(exc) else ""
        raise ItemError("rejected", f"the table source's query failed{hint}: {exc}") from None


def build_services(store: Any, index: Any, broker: Any, rows: Any,
                   engine: Optional[Callable[[], Any]] = None) -> Services:
    """`store` is the engine's Store (file records), `index` the video index
    (annotations), `broker` the Redis broker (spend cap), `rows` the JobStore,
    `engine` returns an HTTP client on this engine's own /v1 routes (agent
    steps open sessions through it, like any caller)."""
    from ambient.index.store.base import clean_annotations, clean_source
    from ambient.server import spend

    async def source(video_id: str, layer: str) -> list[dict[str, Any]]:
        # Stored layers and the index's own (index/segments, ...) read the same way.
        from ambient.index import layers
        if index is None:
            raise RuntimeError("the video index is not available in this engine")
        if store is not None and await store.get_file(video_id) is None:
            raise FileNotFoundError(video_id)
        return await layers.read_layer(index, video_id, layer)

    async def video(video_id: str) -> dict[str, Any]:
        rec = await store.get_file(video_id) if store is not None else None
        if rec is None:
            raise FileNotFoundError(video_id)
        duration = float(rec.get("duration") or (rec.get("youtube") or {}).get("duration") or 0) or None
        if duration is None:
            from ambient.tools.rangeproxy_video_tools import RangeProxyVideoFrameTools

            def probe() -> Optional[float]:
                tools = RangeProxyVideoFrameTools(video_id, None)
                found = getattr(tools, "_duration_sec", None)
                if not found and hasattr(tools, "probe_duration"):
                    found = tools.probe_duration()
                return float(found) if found else None
            try:
                duration = await asyncio.to_thread(probe)
            except Exception:               # the length stays unknown; the run reports that
                duration = None
        return {"duration": duration, "filename": rec.get("filename") or ""}

    async def frames(video_id: str, start: Optional[float], end: Optional[float], fps: float,
                     max_side: Optional[int], max_frames: int) -> list[Any]:
        # Always the range proxy on this host, whatever SANDBOX_BACKEND says: a job
        # has no per-session media sandbox, and the proxy reads only the window asked.
        from ambient.tools.rangeproxy_video_tools import RangeProxyVideoFrameTools

        rec = await store.get_file(video_id) if store is not None else None
        duration = float((rec or {}).get("duration") or ((rec or {}).get("youtube") or {}).get("duration") or 0) or None

        def work() -> list[Any]:
            tools = RangeProxyVideoFrameTools(video_id, max_side, duration=duration)
            lo, hi = start, end
            if lo is None:
                dur = getattr(tools, "_duration_sec", None) or duration
                if not dur and hasattr(tools, "probe_duration"):
                    dur = tools.probe_duration()
                lo, hi = 0.0, dur
            elif duration:
                hi = min(hi, duration)
            # The extractor takes a whole number of frames a second and thins to max_frames.
            step_fps = max(1, math.ceil(fps))
            return tools.fetch_frames(fps=step_fps, start_time_sec=lo, end_time_sec=hi, max_frames=max_frames)

        return await asyncio.to_thread(work)

    def fit(model_id: str, frame_list: list[Any], base_url: Optional[str] = None) -> list[Any]:
        # Stay inside what this model takes in one request (measured per provider).
        # `base_url`: the provider a relay calls, when the run goes through one.
        from ambient import media_budget as mb
        budget = mb.budget_for(base_url or settings.llm_base_url, model_id)
        return fit_frames(frame_list, budget.images, int(budget.inline_bytes * 0.9) if budget.inline_bytes else None)

    def frame_url(frame: Any) -> str:
        if getattr(frame, "frame_url", None):
            return frame.frame_url
        from ambient.llm import video_to_data_url
        return video_to_data_url(frame.frame_file_path, "image/jpeg")

    async def api_call(model_id: str, text: str, frame_list: list[Any], options: dict[str, Any],
                       channel: Any) -> ModelAnswer:
        """One call of a model that takes another request than a chat completion
        (ambient/jobs/manifest/apis.py): one POST, one whole answer."""
        import aiohttp
        from urllib.parse import urlparse
        from ambient.jobs.manifest.apis import APIS, ApiAnswerError
        from ambient.llm import normalize_usage
        from ambient.server import relay as relays
        from ambient.server.pricing import estimate_cost

        api, files = APIS[options["api"]], options.get("api_files") or {}
        body = api.body(model_id, text, [(getattr(f, "timestamp", None), frame_url(f)) for f in frame_list],
                        files, dict(options.get("params") or {}))
        began = time.monotonic()
        status, answer = 0, None
        for attempt in range(len(_AGAIN_DELAYS) + 1):
            try:
                if channel is not None:
                    got = await channel.call(body, timeout=relays.ANSWER_WAIT_SECONDS, path=api.path)
                    status, answer = got["status"], got["body"]
                    where = "the relay's provider"
                else:
                    endpoint = (settings.llm_base_url or "").rstrip("/") + api.path
                    where = urlparse(endpoint).netloc or endpoint
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=180)) as http:
                        async with http.post(endpoint, json=body, headers={
                                "Authorization": f"Bearer {settings.llm_api_key}"}) as resp:
                            status = resp.status
                            raw = await resp.text()
                    try:
                        answer = json.loads(raw)
                    except ValueError:
                        answer = raw
            except asyncio.CancelledError:
                raise
            except relays.NeedsRelay as exc:
                raise ModelCallError("needs_relay", str(exc)) from None
            except relays.RelayRefused as exc:
                hint = (" This relay is an older one that only makes chat calls: update ambient-mcp."
                        if "only makes chat completion calls" in str(exc) else "")
                raise ModelCallError("relay_refused", f"the relay refused the call: {exc}{hint}") from None
            except relays.RelayTimeout as exc:
                raise ModelCallError("timeout", str(exc)) from None
            except Exception as exc:  # noqa: BLE001 - classified for the job
                raise ModelCallError(_kind(exc), f"{type(exc).__name__}: {str(exc)[:400]}") from None
            if status in _AGAIN_STATUS and attempt < len(_AGAIN_DELAYS):
                await asyncio.sleep(_AGAIN_DELAYS[attempt])
                continue
            break
        usage = answer.get("usage") if isinstance(answer, dict) and isinstance(answer.get("usage"), dict) else None
        norm = normalize_usage(usage) if usage else {}
        cost = norm.pop("cost", None)
        if cost is None and norm:
            cost = estimate_cost(model_id, norm)
        cost = float(cost or 0.0)
        if broker is not None and cost and channel is None:
            try:
                await spend.add(broker, cost)
            except Exception:  # noqa: BLE001 - the cap is best-effort, the answer is not
                log.exception("could not add %.4f to today's spend", cost)
        shown = answer if isinstance(answer, str) else json.dumps(
            {k: v for k, v in answer.items() if k != "usage"} if isinstance(answer, dict) else answer,
            ensure_ascii=False)
        call = {"finish_reason": None, "status": status, "usage": usage, "answer": shown, "thinking": "",
                "seconds": round(time.monotonic() - began, 2), "checks": []}
        failed = status != 200 or not isinstance(answer, dict) or (answer.get("error") and "answers" not in answer)
        if failed:
            kind = _status_kind(status, str(shown)) if status != 200 else "server"
            raise ModelCallError(kind, f"HTTP {status} from {where}: {str(shown)[:500]}", cost, call)
        try:
            output = api.output(files, answer)
        except ApiAnswerError as exc:
            call["checks"].append({"check": api.name, "ok": False, "message": str(exc)})
            raise ModelCallError("bad_answer", f"not an answer of api {api.name}: {exc}", cost, call) from None
        call["checks"].append({"check": api.name, "ok": True})
        return ModelAnswer(output=output, cost_usd=cost, call=call)

    async def model(model_id: str, text: str, frame_list: list[Any], schema: dict[str, Any],
                    options: dict[str, Any]) -> ModelAnswer:
        from ambient.fast_mode import build_response_format
        from ambient.llm import construct_payload, normalize_usage
        from ambient.server.errors import APIError
        from ambient.server.llm_client import assemble_assistant_message, stream_chat_completion
        from ambient.server import relay as relays
        from ambient.server.pricing import estimate_cost

        # A run on a user's relay calls their provider with their key: the daily
        # cap (which guards the server's account) does not apply to it, and its
        # cost is not added to today's spend. The pause switch still applies.
        channel = (relays.Channel(broker, options["relay_id"], charge=options.get("charge"))
                   if options.get("relay_id") else None)
        if channel is not None:
            if (await spend.status(broker))["paused"]:
                raise ModelCallError("engine_paused", "the engine is paused")
        elif broker is not None:
            try:
                await spend.require_runs_allowed(broker)
            except APIError as exc:
                err = (exc.detail or {}).get("error") or {} if isinstance(exc.detail, dict) else {}
                kind = "spend_cap" if "spend" in (err.get("code") or "") else "engine_paused"
                raise ModelCallError(kind, err.get("message") or str(exc)) from None
        if options.get("api"):
            return await api_call(model_id, text, frame_list, options, channel)
        content: list[dict[str, Any]] = [{"type": "text", "text": text}]
        if frame_list:
            content += construct_payload(frames=frame_list)
        messages = [{"role": "system", "content": options.get("system") or ""},
                    {"role": "user", "content": content}]
        thinking = bool(options.get("thinking", True))
        # The step's own parameters go to the provider as they are, on top of these.
        extra: dict[str, Any] = {} if thinking else {"chat_template_kwargs": {"enable_thinking": False}}
        if options.get("temperature") is not None:
            extra["temperature"] = options["temperature"]
        extra.update(options.get("params") or {})
        chunks: list[dict] = []
        began = time.monotonic()
        try:
            async for chunk in stream_chat_completion(
                    model=model_id, messages=messages, tools=[],
                    response_format=build_response_format("answer", schema),
                    reasoning_enabled=thinking,
                    max_tokens=int(options.get("max_tokens") or 4000), extra_body=extra or None,
                    base_url=settings.llm_base_url, api_key=settings.llm_api_key, timeout=180,
                    relay=channel):
                chunks.append(chunk)
        except asyncio.CancelledError:
            raise
        except relays.NeedsRelay as exc:
            raise ModelCallError("needs_relay", str(exc)) from None
        except relays.RelayRefused as exc:
            raise ModelCallError("relay_refused", f"the relay refused the call: {exc}") from None
        except relays.RelayTimeout as exc:
            raise ModelCallError("timeout", str(exc)) from None
        except Exception as exc:  # noqa: BLE001 - classified for the job
            raise ModelCallError(_kind(exc), f"{type(exc).__name__}: {str(exc)[:400]}") from None
        message, finish, _tools, reasoning, usage = assemble_assistant_message(chunks)
        norm = normalize_usage(usage) if usage else {}
        cost = norm.pop("cost", None)
        if cost is None and norm:
            cost = estimate_cost(model_id, norm)
        cost = float(cost or 0.0)
        if broker is not None and cost and channel is None:
            try:
                await spend.add(broker, cost)
            except Exception:  # noqa: BLE001 - the cap is best-effort, the answer is not
                log.exception("could not add %.4f to today's spend", cost)
        # The answer as the model wrote it. Thinking that came on its own channel
        # is kept apart from it (assemble_assistant_message appends it as a block).
        blocks = [b.get("text", "") for b in message.get("content") or []
                  if isinstance(b, dict) and b.get("type") == "text"]
        if reasoning and blocks and blocks[-1].startswith("<think>"):
            blocks = blocks[:-1]
        text_out = "".join(blocks)
        call = {"finish_reason": finish, "usage": usage, "answer": text_out, "thinking": reasoning or "",
                "seconds": round(time.monotonic() - began, 2), "checks": []}
        try:
            output = _parse_json(text_out)
        except ModelCallError as exc:
            call["checks"].append({"check": "json", "ok": False, "message": str(exc)})
            exc.cost_usd, exc.call = cost, call
            raise
        call["checks"].append({"check": "json", "ok": True})
        return ModelAnswer(output=output, cost_usd=cost, call=call)

    agent_ids: dict[tuple, str] = {}
    agent_lock = asyncio.Lock()

    async def agent(video_id: str, text: str, schema: dict[str, Any], options: dict[str, Any]) -> ModelAnswer:
        """One session of the engine's agent (the tool loop) on a video. It goes
        through the session routes, so run slots, the per-run caps, the daily
        spend cap and the pause switch apply as for any caller."""
        import httpx

        from ambient.jobs.engine import _cost, _raise_for
        from ambient.jobs.executors import ItemError

        if engine is None:
            raise ModelCallError("unavailable", "this engine cannot run agent steps")
        client = engine()
        began = time.monotonic()
        limit = float(options.get("timeout") or 600)
        call: dict[str, Any] = {"session_id": None, "finish_reason": None, "usage": {}, "answer": "",
                                "thinking": None, "model": None, "model_requests": 0, "tool_calls": 0,
                                "trace": [], "trace_cut": False, "checks": []}

        codes: set[str] = set()      # error codes the session reported
        # What a caller following the step (a probe) is told as it goes.
        on_progress = options.get("on_progress")
        live: dict[str, Any] = {"pending_tools": 0, "cost": 0.0, "turn_seconds": [], "since": time.time()}
        scoped_headers: dict[str, Any] = {}     # "h": the headers the session was made with

        def report(update: dict[str, Any]) -> None:
            if "phase_since" in update and update.get("phase") == "model":
                live["since"] = update["phase_since"]
            if on_progress is not None:
                try:
                    on_progress(update)
                except Exception:  # noqa: BLE001 - progress must never break the step
                    pass

        def note(entry: dict[str, Any]) -> None:
            if len(call["trace"]) < MAX_TRACE_ENTRIES:
                call["trace"].append(entry)
            else:
                call["trace_cut"] = True

        async def go() -> ModelAnswer:
            key = (options.get("system"), options.get("model"))
            async with agent_lock:
                if key not in agent_ids:
                    body: dict[str, Any] = {"name": "job:agent-step", "system": options.get("system"),
                                            "tools": [{"type": "video_agent_20260825"}]}
                    if options.get("model"):
                        body["model"] = options["model"]
                    resp = await client.post("/agents", json=body)
                    _raise_for(resp, "creating the agent")
                    agent_ids[key] = resp.json()["id"]
            meta = {"video_id": video_id, "mode": "agent", "max_turns_per_run": int(options.get("max_turns") or 40),
                    "max_seconds_per_run": int(limit), "job_step": True}
            if options.get("relay_id"):
                # The session's model calls go through the run's relay, on its user's key.
                meta["relay_id"] = options["relay_id"]
                if options.get("charge"):
                    # An answer that comes after the session gave up is still the run's cost.
                    meta["job_charge"] = {k: options["charge"][k] for k in ("run_id", "item_id")}
            # A user's session is in the public scope: public videos only, and the
            # per-run ceilings members have. The agent definition is made without it.
            scoped = {"x-ambient-scope": "public"} if options.get("public") else {}
            if options.get("owner"):
                # Made with that user's member key, like any request for them.
                from ambient.server.auth import member_key
                try:
                    scoped = {"x-api-key": member_key(options["owner"]), "x-ambient-owner": options["owner"]}
                except RuntimeError as exc:
                    raise ModelCallError("unavailable", str(exc)) from None
            scoped_headers["h"] = scoped
            resp = await client.post("/sessions", json={"agent": agent_ids[key], "metadata": meta}, headers=scoped)
            _raise_for(resp, "opening the session")
            session_id = call["session_id"] = resp.json()["id"]
            report({"session_id": session_id, "phase": "model", "phase_since": time.time()})
            send = {"events": [{"type": "user.message", "content": [{"type": "text", "text": text}]}],
                    "output_structure": schema}
            for _ in range(120):
                resp = await client.post(f"/sessions/{session_id}/events", json=send, headers=scoped)
                if resp.status_code != 409:     # 409: the session is still starting
                    break
                await asyncio.sleep(0.5)
            _raise_for(resp, "sending the prompt")
            after = 0
            # Look again soon after something happened; while the session is quiet
            # (a model call can take minutes) look less and less often.
            wait = POLL_SECONDS[0]
            while True:
                resp = await client.get(f"/sessions/{session_id}/events", params={"after_seq": after},
                                        headers=scoped)
                _raise_for(resp, "reading the session")
                page = resp.json()
                after = page.get("last_seq", after)
                events = page.get("data") or []
                wait = POLL_SECONDS[0] if events else min(wait * 1.5, POLL_SECONDS[1])
                for ev in events:
                    kind = ev.get("type") or ""
                    words = "".join(b.get("text", "") for b in ev.get("content") or [] if isinstance(b, dict))
                    if kind == "agent.thinking":
                        note({"type": "thinking", "text": _cut(words)})
                    elif kind == "agent.tool_use":
                        call["tool_calls"] += 1
                        note({"type": "tool_use", "name": ev.get("name"),
                              "input": _cut(json.dumps(ev.get("input") or {}, ensure_ascii=False))})
                        live["pending_tools"] += 1
                        report({"phase": "tools", "phase_since": time.time(), "tool_calls": call["tool_calls"],
                                "last_tool": ev.get("name")})
                    elif kind == "agent.tool_result":
                        note({"type": "tool_result", "is_error": bool(ev.get("is_error")), "text": _cut(words)})
                        live["pending_tools"] = max(0, live["pending_tools"] - 1)
                        if not live["pending_tools"]:
                            report({"phase": "model", "phase_since": time.time()})
                    elif kind == "session.error":
                        err = ev.get("error") or {}
                        if err.get("code"):
                            codes.add(err["code"])
                        note({"type": "error", "text": _cut(str(err.get("message") or ""))})
                    elif kind == "span.model_request_end":
                        call["model_requests"] += 1
                        call["model"] = ev.get("model") or call["model"]
                        live["cost"] += float(ev.get("cost") or 0)
                        now = time.time()
                        live["turn_seconds"] = (live["turn_seconds"] + [round(now - live["since"], 1)])[-8:]
                        live["since"] = now
                        report({"turns": call["model_requests"], "cost_usd": live["cost"],
                                "model": call["model"], "turn_seconds": live["turn_seconds"]})
                    elif kind == "agent.message":
                        call["answer"] = words
                    elif kind == "session.status_idle":
                        call["usage"] = ev.get("usage") or {}
                        call["finish_reason"] = ev.get("stop_reason")
                        return ModelAnswer(output=None, cost_usd=_cost(call["usage"], None), call=call)
                await asyncio.sleep(wait)

        def fail(kind: str, message: str, cost: float = 0.0) -> ModelCallError:
            call["seconds"] = round(time.monotonic() - began, 2)
            return ModelCallError(kind, message, cost_usd=cost, call=call if call["session_id"] else None)

        async def spent() -> float:
            """What a session that did not finish cost so far: its saved usage (the
            engine saves it after every model request), or the requests seen here."""
            seen = live["cost"]
            if not call["session_id"]:
                return seen
            try:
                resp = await asyncio.wait_for(
                    client.get(f"/sessions/{call['session_id']}", headers=scoped_headers.get("h") or {}), 10)
                if resp.status_code == 200:
                    usage = resp.json().get("usage") or {}
                    call["usage"] = usage or call["usage"]
                    return max(seen, _cost(usage, None))
            except Exception:  # noqa: BLE001 - what was seen is the floor
                pass
            return seen

        try:
            # The session stops itself at `limit`; the extra time is for it to say so.
            done = await asyncio.wait_for(go(), limit + 60)
        except asyncio.TimeoutError:
            raise fail("timeout", f"the session did not end within {limit:g} s", await spent()) from None
        except ItemError as exc:
            raise fail(exc.kind, str(exc), await spent()) from None
        except httpx.TimeoutException as exc:
            raise fail("timeout", f"the engine did not answer: {exc}", await spent()) from None
        except httpx.HTTPError as exc:
            raise fail("server", f"could not reach the engine: {exc}", await spent()) from None
        cost = done.cost_usd
        call["seconds"] = round(time.monotonic() - began, 2)
        errors = "; ".join(e["text"] for e in call["trace"] if e["type"] == "error")
        if call["finish_reason"] == "error":
            # The relay went away, or declined a call: kinds the run reacts to.
            if "needs_relay" in codes:
                raise fail("needs_relay", f"the relay went away during the session: {errors}", cost)
            if "relay_refused" in codes:
                raise fail("relay_refused", f"the relay refused a call: {errors}", cost)
            raise fail("server", f"the session ended with an error: {errors or 'no message'}", cost)
        if not call["answer"]:
            raise fail("no_answer", f"the session ended ({call['finish_reason']}) without an answer", cost)
        try:
            output = _parse_json(call["answer"])
        except ModelCallError as exc:
            call["checks"].append({"check": "json", "ok": False, "message": str(exc)})
            exc.cost_usd, exc.call = cost, call
            raise
        call["checks"].append({"check": "json", "ok": True})
        return ModelAnswer(output=output, cost_usd=cost, call=call)

    async def publish(video_id: str, layer: str, rows_: list[dict[str, Any]], src: dict[str, Any]) -> None:
        if index is None:
            raise RuntimeError("the video index is not available in this engine")
        from ambient.index import layers
        layers.check_writable(layer)
        rec = await store.get_file(video_id) if store is not None else None
        await index.replace_annotations(video_id, (rec or {}).get("collection_id"), layer,
                                        clean_annotations(rows_), clean_source(src))
        # The collection's files (Parquet, for readers outside) are now behind this layer.
        from ambient.server import tables
        await tables.mark_changed(broker, (rec or {}).get("collection_id"))

    async def stale(video_id: str, layer: str, note: dict[str, Any]) -> None:
        if index is not None:
            await index.mark_stale(video_id, layer, note)

    async def meta(video_id: str) -> dict[str, Any]:
        """The video's metadata: its file record's (a dataset's fields, an import
        mapping's, or a sheet uploaded with it), else what the index keeps."""
        rec = await store.get_file(video_id) if store is not None else None
        if rec and rec.get("metadata"):
            return dict(rec["metadata"])
        if index is not None:
            segs = await index.list_segments(video_id, level=2) or await index.list_segments(video_id)
            if segs:
                return dict(segs[0].meta or {})
        return {}

    async def relay_info(relay_id: str) -> Optional[dict[str, Any]]:
        from ambient.server import relay as relays
        if getattr(broker, "redis", None) is None:
            return None
        return await relays.info(broker, relay_id)

    async def table(video_id: str, query: str) -> dict[str, Any]:
        from ambient.jobs.manifest_run import MAX_SOURCE_ROWS
        return await table_query(store, index, video_id, query, MAX_SOURCE_ROWS)

    return Services(fit=fit, video=video, agent=agent, rows=rows, source=source, frames=frames, model=model,
                    publish=publish, relay=relay_info, stale=stale, meta=meta, table=table)
