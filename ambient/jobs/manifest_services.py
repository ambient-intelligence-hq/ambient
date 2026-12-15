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
from typing import Any, Optional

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


def build_services(store: Any, index: Any, broker: Any, rows: Any) -> Services:
    """`store` is the engine's Store (file records), `index` the video index
    (annotations), `broker` the Redis broker (spend cap), `rows` the JobStore."""
    from ambient.index.store.base import clean_annotations, clean_source
    from ambient.server import spend

    async def source(video_id: str, layer: str) -> list[dict[str, Any]]:
        if index is None:
            raise RuntimeError("the video index is not available in this engine")
        if store is not None and await store.get_file(video_id) is None:
            raise FileNotFoundError(video_id)
        return await index.list_annotations(video_id, layer=layer, limit=100000)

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

    def fit(model_id: str, frame_list: list[Any]) -> list[Any]:
        # Stay inside what this model takes in one request (measured per provider).
        from ambient import media_budget as mb
        budget = mb.budget_for(settings.llm_base_url, model_id)
        return fit_frames(frame_list, budget.images, int(budget.inline_bytes * 0.9) if budget.inline_bytes else None)

    async def model(model_id: str, text: str, frame_list: list[Any], schema: dict[str, Any],
                    options: dict[str, Any]) -> ModelAnswer:
        from ambient.fast_mode import build_response_format
        from ambient.llm import construct_payload, normalize_usage
        from ambient.server.errors import APIError
        from ambient.server.llm_client import assemble_assistant_message, stream_chat_completion
        from ambient.server.pricing import estimate_cost

        if broker is not None:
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
                    base_url=settings.llm_base_url, api_key=settings.llm_api_key, timeout=180):
                chunks.append(chunk)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - classified for the job
            raise ModelCallError(_kind(exc), f"{type(exc).__name__}: {str(exc)[:400]}") from None
        message, finish, _tools, reasoning, usage = assemble_assistant_message(chunks)
        norm = normalize_usage(usage) if usage else {}
        cost = norm.pop("cost", None)
        if cost is None and norm:
            cost = estimate_cost(model_id, norm)
        cost = float(cost or 0.0)
        if broker is not None and cost:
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

    async def publish(video_id: str, layer: str, rows_: list[dict[str, Any]], src: dict[str, Any]) -> None:
        if index is None:
            raise RuntimeError("the video index is not available in this engine")
        rec = await store.get_file(video_id) if store is not None else None
        await index.replace_annotations(video_id, (rec or {}).get("collection_id"), layer,
                                        clean_annotations(rows_), clean_source(src))

    return Services(fit=fit, video=video, rows=rows, source=source, frames=frames, model=model, publish=publish)
