"""Small OpenAI-compatible chat helper for index stages that want JSON back.

Unlike ``ambient.llm.llm_call`` it sends the model it is given (segmenter and
captioner models are configured separately from the agent), retries transient
failures, and records usage through the same sink the tools use, so indexing
cost shows up in the accounting.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Optional

import aiohttp

from ambient import Frame
from ambient.config import settings
from ambient.llm import _record_usage, get_provider_params

log = logging.getLogger(__name__)

_RETRY_STATUS = {408, 429, 500, 502, 503, 504, 529}


def endpoint(model: Optional[str], base_url: Optional[str], api_key: Optional[str]) -> tuple[str, str, str]:
    return (model or settings.llm_model, (base_url or settings.llm_base_url or "").rstrip("/"),
            api_key or settings.llm_api_key or "")


def frame_parts(frames: list[Frame], *, label: bool = True) -> list[dict]:
    parts: list[dict] = []
    for f in frames:
        url = f.frame_url
        if not url and f.frame_file_path:
            from ambient.llm import video_to_data_url
            url = video_to_data_url(f.frame_file_path, "image/jpeg")
        if not url:
            continue
        if label:
            parts.append({"type": "text", "text": f"t={f.timestamp:.1f}s"})
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def extract_json(text: str) -> Any:
    """Parse the first JSON object/array in a model reply (tolerates fences and prose)."""
    if not text:
        raise ValueError("empty model reply")
    t = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", t, flags=re.S)
    if fence:
        t = fence.group(1).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    starts = [i for i in (t.find("{"), t.find("[")) if i >= 0]
    if not starts:
        raise ValueError(f"no JSON in reply: {t[:200]!r}")
    i = min(starts)
    closer = "}" if t[i] == "{" else "]"
    j = t.rfind(closer)
    return json.loads(t[i:j + 1])


async def chat(*, system: str, content: list[dict] | str, model: Optional[str] = None,
               base_url: Optional[str] = None, api_key: Optional[str] = None,
               thinking: bool = False, max_tokens: Optional[int] = None,
               timeout: float = 300.0, attempts: int = 4) -> str:
    model, base, key = endpoint(model, base_url, api_key)
    if not base:
        raise RuntimeError("no LLM base URL configured (set LLM_BASE_URL or the stage's *_BASE_URL)")
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": content}],
        "reasoning": {"enabled": bool(thinking)},
        "usage": {"include": True},
        **({"max_tokens": max_tokens} if max_tokens else {}),
        **get_provider_params(model, base),
    }
    delay = 2.0
    for attempt in range(1, attempts + 1):
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
                async with s.post(f"{base}/chat/completions", json=body,
                                  headers={"Authorization": f"Bearer {key}"}) as r:
                    if r.status != 200:
                        text = await r.text()
                        if r.status in _RETRY_STATUS and attempt < attempts:
                            log.warning("index llm %s -> %s; retrying: %s", model, r.status, text[:200])
                            await asyncio.sleep(delay); delay *= 2
                            continue
                        raise RuntimeError(f"LLM call failed ({r.status}): {text[:500]}")
                    data = await r.json()
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, asyncio.TimeoutError) as exc:
            if attempt < attempts:
                log.warning("index llm %s transport error (%s); retrying", model, type(exc).__name__)
                await asyncio.sleep(delay); delay *= 2
                continue
            raise
        _record_usage(model, data.get("usage"))
        msg = ((data.get("choices") or [{}])[0].get("message") or {})
        content_out = msg.get("content")
        if isinstance(content_out, list):
            content_out = "".join(p.get("text", "") for p in content_out if isinstance(p, dict))
        if not (content_out or "").strip() and attempt < attempts:
            # Gateways occasionally return 200 with no content; ask again.
            finish = ((data.get("choices") or [{}])[0].get("finish_reason"))
            log.warning("index llm %s returned an empty reply (finish=%s); retrying", model, finish)
            await asyncio.sleep(delay); delay *= 2
            continue
        return content_out or ""
    raise RuntimeError("unreachable")


async def chat_json(**kw) -> Any:
    """``chat`` + ``extract_json``; one re-ask if the first reply isn't valid JSON."""
    reply = await chat(**kw)
    try:
        return extract_json(reply)
    except (ValueError, json.JSONDecodeError):
        log.warning("index llm reply was not JSON (%r); re-asking once", (reply or "")[:200])
        content = kw.get("content")
        nudge = {"type": "text", "text": "Reply with the JSON only, no prose."}
        kw["content"] = (content + [nudge]) if isinstance(content, list) else f"{content}\n\n{nudge['text']}"
        return extract_json(await chat(**kw))
