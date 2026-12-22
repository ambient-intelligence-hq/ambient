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


def _kind(exc: BaseException) -> str:
    text = str(exc)
    if "HTTP 429" in text or "rate limit" in text.lower():
        return "rate_limit"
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

    return Services(fit=fit, video=video, agent=agent, rows=rows, source=source, frames=frames, model=model,
                    publish=publish, relay=relay_info, stale=stale, meta=meta)
