"""Claude API (Messages) backend for Ambient's two LLM clients.

Ambient builds every LLM request in OpenAI chat-completions shape and reads the
reply as OpenAI chunks (`llm_client.stream_chat_completion`, `llm.llm_call`). When
the endpoint is the Claude API (`classify_service(...) == "anthropic"`) those
callers delegate here: the request is translated to a Messages API request sent
with the official `anthropic` SDK, and the reply is translated back, so the runner,
the tools and the usage accounting are unchanged.

What the translation adds for Claude:
  * prompt caching: breakpoints after the system prompt and after the opening
    video context (the large, stable prefix of every agent turn), plus top-level
    automatic caching for the rest of the conversation;
  * adaptive thinking with a summarized display, so reasoning still reaches the
    runner's `agent.reasoning` events; effort from `settings.anthropic_effort`;
  * structured outputs: a json_schema `response_format` becomes
    `output_config.format`;
  * USD cost computed from the token counts (the Claude API reports no cost).

Thinking is carried across turns. Each reply's content blocks (signed thinking,
text, tool calls) come back to the runner as `anthropic_content` and are stored on
the assistant message, so the next request replays them exactly. A thinking
block's signature covers the conversation before it, and Ambient sometimes edits
that (the media budget thins out old frames), so requests set
`prefix_mismatch_behavior: "drop_block"`: the API keeps every block whose history
is intact and drops the first stale one and all after it, instead of failing. The
tool set is part of that signed history (and a conversation with tool calls must
send tool definitions), so a call that must not use tools (the forced final
answer) passes the session's tools with `tool_choice="none"` rather than no tools.

Errors: the SDK retries 408/409/429/5xx (529 overloaded included) before a
response starts. An error that arrives mid-stream (an `overloaded_error` event, a
dropped connection) is re-raised as `StreamDropped`, which the runner treats like
any dropped provider stream and re-requests the turn.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, AsyncIterator, Optional

import aiohttp

from ambient.config import settings

log = logging.getLogger(__name__)

# USD per million tokens: (input, output, cache read). Cache writes (5-minute
# TTL) bill at 1.25x input. Source: the Claude API price list, 2026-11.
_PRICES: dict[str, tuple[float, float, float]] = {
    "claude-fable-5-2": (8.0, 40.0, 0.20),
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}
_CACHE_WRITE_MULT = 1.25
# Everything this process has spent on the Claude API, including calls whose usage
# isn't attributed to a session (the background video description).
SPENT_USD = 0.0
_FINISH = {"tool_use": "tool_calls", "end_turn": "stop", "stop_sequence": "stop",
           "max_tokens": "length", "refusal": "content_filter", "pause_turn": "stop"}
# Thinking needs room on top of the answer; Ambient's callers ask for 16k.
_MIN_MAX_TOKENS = 32000
_DATA_URL = re.compile(r"^data:([^;,]+);base64,(.*)$", re.S)
# On a safety refusal the API re-runs the request on a fallback model it picks by
# refusal category; the served model is reported in the usage chunk's `model`.
_FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Lets requests set thinking.block_binding.prefix_mismatch_behavior and reports
# each dropped block in the response's input_transformations.
_THINKING_BETA = "thinking-binding-controls-2026-08-01"
# Thinking blocks the API dropped from replayed history, this process (a stale
# block after a media-budget edit, or a block from a fallback model).
THINKING_DROPPED = 0
_REPLAY_TYPES = {"thinking", "redacted_thinking", "text", "tool_use"}
# Mid-stream error types worth re-requesting the turn for.
_RETRY_ERROR_TYPES = {"overloaded_error", "api_error", "rate_limit_error", "timeout_error"}


class StreamDropped(aiohttp.ClientPayloadError):
    """The Claude API stream failed after it started (overloaded mid-response, a
    dropped connection). Subclasses aiohttp's payload error so the runner's
    dropped-stream retry (`SessionRunner._stream_turn`) re-requests the turn."""


def _price(model: str) -> Optional[tuple[float, float, float]]:
    for key, p in _PRICES.items():
        if model.startswith(key):
            return p
    return None


def cost_usd(model: str, usage: dict) -> Optional[float]:
    p = _price(model)
    if p is None:
        return None
    inp, out, read = p
    return round((usage.get("input_tokens", 0) * inp
                  + usage.get("cache_creation_input_tokens", 0) * inp * _CACHE_WRITE_MULT
                  + usage.get("cache_read_input_tokens", 0) * read
                  + usage.get("output_tokens", 0) * out) / 1e6, 6)


def openai_usage(model: str, usage: dict) -> dict:
    """Claude usage -> the OpenAI-style block `llm.normalize_usage` reads."""
    uncached = int(usage.get("input_tokens") or 0)
    write = int(usage.get("cache_creation_input_tokens") or 0)
    read = int(usage.get("cache_read_input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    block = {
        "prompt_tokens": uncached + write + read,
        "completion_tokens": out,
        "total_tokens": uncached + write + read + out,
        "prompt_tokens_details": {"cached_tokens": read, "cache_write_tokens": write},
    }
    cost = cost_usd(model, {"input_tokens": uncached, "cache_creation_input_tokens": write,
                            "cache_read_input_tokens": read, "output_tokens": out})
    if cost is not None:
        block["cost"] = cost
    return block


# --- request translation ------------------------------------------------------

def _part_to_block(part: Any) -> Optional[dict]:
    if isinstance(part, str):
        return {"type": "text", "text": part} if part.strip() else None
    if not isinstance(part, dict):
        return None
    t = part.get("type")
    if t == "text":
        text = part.get("text") or ""
        return {"type": "text", "text": text} if text.strip() else None
    if t == "image_url":
        url = (part.get("image_url") or {}).get("url") or ""
        m = _DATA_URL.match(url)
        if m:
            return {"type": "image", "source": {"type": "base64", "media_type": m.group(1),
                                                "data": m.group(2)}}
        if url.startswith(("http://", "https://")):
            return {"type": "image", "source": {"type": "url", "url": url}}
        return None
    if t == "video_url":
        # media_plan sends frames to this endpoint; a clip that still gets here
        # can't be read by the model, so say so instead of dropping it silently.
        return {"type": "text", "text": "[a video clip was attached here but this model cannot read video]"}
    if t in ("tool_use", "tool_result", "image"):
        return dict(part)
    return None


def _content_blocks(content: Any) -> list[dict]:
    if isinstance(content, list):
        return [b for b in (_part_to_block(p) for p in content) if b]
    b = _part_to_block(content if isinstance(content, str) else str(content or ""))
    return [b] if b else []


def to_messages(messages: list[dict]) -> tuple[list[dict], list[dict]]:
    """OpenAI chat messages -> (system blocks, Messages API messages)."""
    system: list[dict] = []
    out: list[dict] = []

    def push(role: str, blocks: list[dict]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            prev = out[-1]["content"]
            if role == "user" and any(b["type"] == "tool_result" for b in blocks):
                # tool_result blocks must lead the user turn that follows tool_use.
                results = [b for b in blocks if b["type"] == "tool_result"]
                rest = [b for b in blocks if b["type"] != "tool_result"]
                lead = [b for b in prev if b["type"] == "tool_result"]
                tail = [b for b in prev if b["type"] != "tool_result"]
                out[-1]["content"] = lead + results + tail + rest
            else:
                prev.extend(blocks)
        else:
            out.append({"role": role, "content": list(blocks)})

    for m in messages:
        role = m.get("role")
        if role == "system":
            blocks = _content_blocks(m.get("content"))
            if out:   # a later operator note: keep it, as user text
                push("user", [{"type": "text", "text": "[system] " + b.get("text", "")}
                              for b in blocks if b["type"] == "text"])
            else:
                system.extend(b for b in blocks if b["type"] == "text")
        elif role == "assistant" and m.get("_anthropic_content"):
            # The reply exactly as the API produced it, signed thinking included.
            push("assistant", json.loads(json.dumps(m["_anthropic_content"])))
        elif role == "assistant":
            blocks = []
            text = m.get("content")
            if isinstance(text, list):
                text = "\n".join(p.get("text", "") for p in text if isinstance(p, dict))
            text = (text or "").strip()
            if text:
                blocks.append({"type": "text", "text": text})
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {"_raw_arguments": fn.get("arguments")}
                blocks.append({"type": "tool_use", "id": tc.get("id"), "name": fn.get("name"),
                               "input": args if isinstance(args, dict) else {"value": args}})
            push("assistant", blocks or [{"type": "text", "text": "(no output)"}])
        elif role == "tool":
            c = m.get("content")
            c = c if isinstance(c, str) else json.dumps(c)
            push("user", [{"type": "tool_result", "tool_use_id": m.get("tool_call_id"),
                           "content": c or "(empty)"}])
        else:
            push("user", _content_blocks(m.get("content")))

    if out and out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [{"type": "text", "text": "(start)"}]})
    return system, out


def _mark_cache(messages: list[dict], system: list[dict]) -> None:
    """Explicit breakpoints on the two stable prefixes; the top-level automatic
    breakpoint (set on the request) covers the growing tail. Max 4 in total."""
    if system:
        system[-1]["cache_control"] = {"type": "ephemeral"}
    for m in messages:   # the opening video context: the first user turn with images
        if m["role"] == "user" and any(b["type"] == "image" for b in m["content"]):
            m["content"][-1]["cache_control"] = {"type": "ephemeral"}
            break


def to_tools(tools: Optional[list[dict]]) -> list[dict]:
    out = []
    for t in tools or []:
        fn = t.get("function") or t
        out.append({"name": fn["name"], "description": fn.get("description", ""),
                    "input_schema": fn.get("parameters") or {"type": "object", "properties": {}}})
    return out


def build_request(*, model: str, messages: list[dict], tools: Optional[list[dict]],
                  max_tokens: Optional[int], response_format: Optional[dict],
                  reasoning_enabled: bool = True, tool_choice: Optional[str] = None) -> dict:
    system, msgs = to_messages(messages)
    _mark_cache(msgs, system)
    output_config: dict[str, Any] = {"effort": settings.anthropic_effort}
    if response_format and response_format.get("type") == "json_schema":
        schema = (response_format.get("json_schema") or {}).get("schema")
        if schema:
            output_config["format"] = {"type": "json_schema", "schema": schema}
    thinking = {"type": "adaptive", "display": "summarized",
                "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    req: dict[str, Any] = {
        "model": model,
        "max_tokens": max(int(max_tokens or 0), _MIN_MAX_TOKENS),
        "messages": msgs,
        "extra_headers": {"anthropic-beta": f"{_FALLBACK_BETA},{_THINKING_BETA}"},
        "extra_body": {
            "fallbacks": "default",
            "cache_control": {"type": "ephemeral"},
            "output_config": output_config,
            # Opus 5.5 always thinks; reasoning_enabled=False can't turn it off.
            "thinking": thinking,
        },
    }
    if system:
        req["system"] = system
    if tools:
        req["tools"] = to_tools(tools)
        if tool_choice == "none":
            req["extra_body"]["tool_choice"] = {"type": "none"}
    else:
        used = sorted({b["name"] for m in msgs if m["role"] == "assistant"
                       for b in m["content"] if b["type"] == "tool_use" and b.get("name")})
        if used:
            # A caller passed no tools in a conversation that has tool calls. The API
            # needs a definition for each; send minimal ones, unusable. The signed
            # thinking won't match them (drop_block handles that), so callers should
            # pass the real tools with tool_choice="none" instead.
            log.warning("[anthropic] no tools passed in a tool conversation; stubbing %s", used)
            req["tools"] = [{"name": n, "description": "", "input_schema": {"type": "object"}}
                            for n in used]
            req["extra_body"]["tool_choice"] = {"type": "none"}
    return req


def _client(base_url: Optional[str], api_key: Optional[str]):
    from anthropic import AsyncAnthropic
    base = (base_url or "").rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return AsyncAnthropic(api_key=api_key or None, base_url=base or None, max_retries=3)


def _count_dropped(transformations: Optional[list]) -> None:
    global THINKING_DROPPED
    for t in transformations or []:
        if isinstance(t, dict) and t.get("type") == "thinking_dropped":
            THINKING_DROPPED += 1
            log.info("[anthropic] thinking block dropped (%s) at %s", t.get("reason"), t.get("path"))


def _merge_usage(acc: dict, new: Optional[dict]) -> None:
    for k, v in (new or {}).items():
        if isinstance(v, int) and v:
            acc[k] = v


# --- calls ----------------------------------------------------------------------

def _retryable(exc: Exception) -> bool:
    import anthropic

    if isinstance(exc, (anthropic.APIConnectionError, anthropic.APITimeoutError)):
        return True
    if isinstance(exc, anthropic.APIStatusError):
        body = exc.body if isinstance(exc.body, dict) else {}
        etype = (body.get("error") or {}).get("type") if isinstance(body.get("error"), dict) else None
        return etype in _RETRY_ERROR_TYPES or exc.status_code in (408, 429) or exc.status_code >= 500
    return False


async def stream_message(*, model: str, messages: list[dict], tools: list[dict], max_tokens: int,
                      base_url: Optional[str], api_key: Optional[str], timeout: int,
                      response_format: Optional[dict] = None,
                      reasoning_enabled: bool = True,
                      tool_choice: Optional[str] = None) -> AsyncIterator[dict]:
    """Stream one Messages API reply, translated to OpenAI chat-completion chunks
    (what `llm_client.stream_chat_completion` yields for every provider)."""
    req = build_request(model=model, messages=messages, tools=tools, max_tokens=max_tokens,
                        response_format=response_format, reasoning_enabled=reasoning_enabled,
                        tool_choice=tool_choice)
    client = _client(base_url, api_key)
    try:
        async for c in _stream(client, req, model, timeout):
            yield c
    finally:
        close = getattr(client, "close", None)
        if close is not None:
            try:
                await close()
            except Exception:  # noqa: BLE001
                pass


async def _stream(client, req: dict, model: str, timeout: int) -> AsyncIterator[dict]:
    usage: dict = {}
    served_model = model
    tool_index: dict[int, int] = {}   # content block index -> OpenAI tool_calls index
    blocks: dict[int, dict] = {}      # content block index -> block as the API built it
    tool_json: dict[int, list[str]] = {}
    finish = None

    def chunk(delta: dict, finish_reason: Optional[str] = None) -> dict:
        return {"object": "chat.completion.chunk", "model": served_model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}

    stream = await client.with_options(timeout=float(timeout)).messages.create(stream=True, **req)
    started = False
    events = stream.__aiter__()
    while True:
        try:
            event = await events.__anext__()
        except StopAsyncIteration:
            break
        except Exception as exc:  # noqa: BLE001
            if started and _retryable(exc):
                raise StreamDropped(f"Claude API stream failed mid-response: {exc}") from exc
            raise
        started = True
        ev = event.to_dict() if hasattr(event, "to_dict") else dict(event)
        et = ev.get("type")
        if et == "message_start":
            msg = ev.get("message") or {}
            served_model = msg.get("model") or served_model
            _merge_usage(usage, msg.get("usage"))
            _count_dropped(msg.get("input_transformations"))
        elif et == "content_block_start":
            block = ev.get("content_block") or {}
            idx = ev.get("index", 0)
            bt = block.get("type")
            if bt == "thinking":
                blocks[idx] = {"type": "thinking", "thinking": block.get("thinking") or "",
                               "signature": block.get("signature") or ""}
            elif bt == "redacted_thinking":
                blocks[idx] = {"type": "redacted_thinking", "data": block.get("data")}
            elif bt == "text":
                blocks[idx] = {"type": "text", "text": block.get("text") or ""}
            elif bt == "tool_use":
                blocks[idx] = {"type": "tool_use", "id": block.get("id"), "name": block.get("name"), "input": {}}
                tool_json[idx] = []
            if bt == "tool_use":
                i = tool_index.setdefault(ev.get("index", 0), len(tool_index))
                yield chunk({"tool_calls": [{"index": i, "id": block.get("id"), "type": "function",
                                             "function": {"name": block.get("name"), "arguments": ""}}]})
        elif et == "content_block_delta":
            d = ev.get("delta") or {}
            dt = d.get("type")
            idx = ev.get("index", 0)
            b = blocks.get(idx)
            if dt == "text_delta" and d.get("text"):
                if b is not None:
                    b["text"] += d["text"]
                yield chunk({"content": d["text"]})
            elif dt == "thinking_delta" and d.get("thinking"):
                if b is not None:
                    b["thinking"] += d["thinking"]
                yield chunk({"reasoning": d["thinking"]})
            elif dt == "signature_delta" and b is not None:
                b["signature"] = (b.get("signature") or "") + (d.get("signature") or "")
            elif dt == "input_json_delta":
                if d.get("partial_json"):
                    tool_json.setdefault(idx, []).append(d["partial_json"])
                i = tool_index.get(idx)
                if i is not None and d.get("partial_json"):
                    yield chunk({"tool_calls": [{"index": i, "function": {"arguments": d["partial_json"]}}]})
        elif et == "message_delta":
            _merge_usage(usage, ev.get("usage"))
            _count_dropped(ev.get("input_transformations"))
            sr = (ev.get("delta") or {}).get("stop_reason")
            if sr:
                finish = _FINISH.get(sr, "stop")
                if sr == "refusal":
                    log.warning("[anthropic] %s refused: %s", served_model,
                                (ev.get("delta") or {}).get("stop_details"))
    for idx, parts in tool_json.items():
        try:
            blocks[idx]["input"] = json.loads("".join(parts) or "{}")
        except (json.JSONDecodeError, KeyError):
            pass
    content = [blocks[i] for i in sorted(blocks) if blocks[i]["type"] in _REPLAY_TYPES
               and not (blocks[i]["type"] == "text" and not blocks[i]["text"])]
    # The reply exactly as produced, for the runner to store and replay next turn.
    yield {"object": "chat.completion.chunk", "model": served_model, "choices": [],
           "anthropic_content": content}
    yield chunk({}, finish or "stop")
    block = openai_usage(served_model, usage)
    global SPENT_USD
    SPENT_USD += float(block.get("cost") or 0.0)
    yield {"object": "chat.completion.chunk", "model": served_model, "choices": [],
           "usage": block}


async def create_message(*, model: str, messages: list[dict], max_tokens: Optional[int],
                          base_url: Optional[str], api_key: Optional[str], timeout: int,
                          response_format: Optional[dict] = None,
                          reasoning_enabled: bool = True) -> dict:
    """One Messages API reply, returned as an OpenAI chat-completions response dict
    (the shape `llm.llm_call` returns for every provider)."""
    text: list[str] = []
    reasoning: list[str] = []
    usage = None
    served = model
    async for c in stream_message(model=model, messages=messages, tools=[], max_tokens=max_tokens or 0,
                               base_url=base_url, api_key=api_key, timeout=timeout,
                               response_format=response_format, reasoning_enabled=reasoning_enabled):
        served = c.get("model") or served
        if c.get("usage"):
            usage = c["usage"]
        for ch in c.get("choices") or []:
            d = ch.get("delta") or {}
            if d.get("content"):
                text.append(d["content"])
            if d.get("reasoning"):
                reasoning.append(d["reasoning"])
    return {"object": "chat.completion", "model": served, "usage": usage,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "".join(text),
                                     "reasoning": "".join(reasoning) or None}}]}
