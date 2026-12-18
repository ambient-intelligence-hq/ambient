"""Run a job item on a real video by calling an Ambient engine over HTTP.

For each item (a video id) this opens a session on the engine, sends the
recipe's prompt once, waits for the run to end and returns the answer with the
cost the engine recorded for it. It uses the same routes as any other client.

Recipe spec:
  executor         "engine"
  mode             "fast" (one vision call, the default) or "agent" (the tool loop)
  system           optional system prompt for the task
  prompt           the message sent for every video
  model            optional; the engine's default for the mode otherwise
  output_schema    optional JSON schema; the answer must then be JSON matching it
  timeout_seconds  how long one item may take (default 300)
  price            optional {"input_per_mtok": usd, "output_per_mtok": usd}, used to
                   cost an item from its tokens when the engine has no price for the
                   model and reports 0. Without it such a run has no working budget.

The engine's address is AMBIENT_ENGINE_URL (default http://127.0.0.1:8080) and
its key is the usual API_KEY setting.
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Optional

import httpx

from ambient.config import settings
from ambient.jobs.executors import ItemError, ItemResult, check_output

_MODE_TOOL = {"fast": "video_fast_20260825", "agent": "video_agent_20260825"}


def engine_url() -> str:
    return (os.environ.get("AMBIENT_ENGINE_URL") or "http://127.0.0.1:8080").rstrip("/")


def engine_client(timeout: float = 30.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=engine_url() + "/v1", timeout=timeout,
                             headers={"x-api-key": settings.api_key})


def _raise_for(resp: httpx.Response, what: str) -> None:
    if resp.status_code < 400:
        return
    text = resp.text[:300]
    code = ""
    try:
        body = resp.json()
        err = (body.get("detail") or body).get("error") or {}
        code, text = err.get("code") or "", err.get("message") or text
    except (ValueError, AttributeError):
        pass
    if code == "daily_spend_cap_reached":
        raise ItemError("spend_cap", text)
    if code == "paused":
        raise ItemError("engine_paused", text)
    if code == "needs_relay":
        raise ItemError("needs_relay", text)
    if resp.status_code == 429:
        raise ItemError("rate_limit", f"{what}: {text}")
    if resp.status_code == 404:
        raise ItemError("missing", f"{what}: {text}")
    if resp.status_code >= 500:
        raise ItemError("server", f"{what}: {resp.status_code} {text}")
    raise ItemError("rejected", f"{what}: {resp.status_code} {text}")


def _cost(usage: dict, price: Optional[dict]) -> float:
    cost = float(usage.get("cost") or 0.0)
    if cost or not price:
        return cost
    return (int(usage.get("input_tokens") or 0) * float(price.get("input_per_mtok") or 0)
            + int(usage.get("output_tokens") or 0) * float(price.get("output_per_mtok") or 0)) / 1e6


def _parse_answer(answer: str, schema: Optional[dict]) -> Any:
    if not schema:
        return {"answer": answer}
    text = answer.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[4:] if text.startswith("json") else text
    try:
        output = json.loads(text)
    except ValueError:
        raise ItemError("schema", f"the answer is not JSON: {answer[:200]}")
    check_output(output, schema)
    return output


class EngineExecutor:
    def __init__(self, client: Optional[httpx.AsyncClient] = None) -> None:
        """`client` reaches the engine's /v1 routes; by default over HTTP at AMBIENT_ENGINE_URL."""
        self._client = client
        self._agent_id: Optional[str] = None
        self._lock = asyncio.Lock()

    async def _agent(self, spec: dict[str, Any]) -> str:
        """One agent definition on the engine per worker process, made on first use."""
        async with self._lock:
            if self._client is None:
                self._client = engine_client()
            if self._agent_id is None:
                mode = spec.get("mode") or "fast"
                if mode not in _MODE_TOOL:
                    raise ItemError("rejected", f"unknown mode {mode!r}")
                body = {"name": f"job:{spec.get('name') or 'recipe'}", "system": spec.get("system"),
                        "tools": [{"type": _MODE_TOOL[mode]}]}
                if spec.get("model"):
                    body["model"] = spec["model"]
                resp = await self._client.post("/agents", json=body)
                _raise_for(resp, "creating the agent")
                self._agent_id = resp.json()["id"]
            return self._agent_id

    async def run(self, spec: dict[str, Any], item_id: str, attempt: int) -> ItemResult:
        try:
            return await asyncio.wait_for(self._run(spec, item_id), float(spec.get("timeout_seconds") or 300))
        except asyncio.TimeoutError:
            raise ItemError("timeout", "the item took too long")
        except httpx.TimeoutException as exc:
            raise ItemError("timeout", f"the engine did not answer: {exc}")
        except httpx.HTTPError as exc:
            raise ItemError("server", f"could not reach the engine: {exc}")

    async def _run(self, spec: dict[str, Any], item_id: str) -> ItemResult:
        agent_id = await self._agent(spec)
        c = self._client
        resp = await c.post("/sessions", json={"agent": agent_id, "metadata": {"video_id": item_id}})
        _raise_for(resp, "opening the session")
        session_id = resp.json()["id"]

        body: dict[str, Any] = {"events": [{"type": "user.message",
                                           "content": [{"type": "text", "text": spec["prompt"]}]}]}
        if spec.get("output_schema"):
            body["output_structure"] = spec["output_schema"]
        for _ in range(60):
            resp = await c.post(f"/sessions/{session_id}/events", json=body)
            if resp.status_code != 409:  # 409: the session is still starting
                break
            await asyncio.sleep(0.5)
        _raise_for(resp, "sending the prompt")

        answer, errors, after = "", [], 0
        while True:
            resp = await c.get(f"/sessions/{session_id}/events", params={"after_seq": after})
            _raise_for(resp, "reading the result")
            page = resp.json()
            after = page.get("last_seq", after)
            for ev in page.get("data") or []:
                kind = ev.get("type") or ""
                if kind == "agent.message":
                    answer = "".join(b.get("text", "") for b in ev.get("content") or [] if isinstance(b, dict))
                elif "error" in kind:
                    errors.append(json.dumps(ev.get("error") or ev)[:300])
                elif kind == "session.status_idle":
                    usage = ev.get("usage") or {}
                    cost = _cost(usage, spec.get("price"))
                    stop = ev.get("stop_reason")
                    if stop == "error" or not answer:
                        why = "; ".join(errors)
                        if "FileNotFoundError" in why or "not found" in why.lower():
                            raise ItemError("missing", f"the video could not be read: {why}", cost_usd=cost)
                        raise ItemError("server", f"the run ended with {stop}: {'; '.join(errors) or 'no answer'}",
                                        cost_usd=cost)
                    try:
                        output = _parse_answer(answer, spec.get("output_schema"))
                    except ItemError as exc:
                        exc.cost_usd = cost
                        raise
                    if isinstance(output, dict):
                        output = {**output, "_session": session_id, "_stop": stop,
                                  "_tokens": [int(usage.get("input_tokens") or 0),
                                              int(usage.get("output_tokens") or 0)]}
                    return ItemResult(output=output, cost_usd=cost)
            await asyncio.sleep(0.5)


async def collection_video_ids(collection: str) -> list[str]:
    """Video ids of a collection on the engine, by collection id or name, in a stable order."""
    async with engine_client() as c:
        resp = await c.get("/collections")
        resp.raise_for_status()
        match = [x for x in resp.json().get("data") or [] if collection in (x.get("id"), x.get("name"))]
        if not match:
            raise KeyError(f"no collection {collection!r} on {engine_url()}")
        resp = await c.get(f"/collections/{match[0]['id']}/videos", params={"limit": 100000})
        resp.raise_for_status()
        return sorted(v["video_id"] for v in resp.json().get("data") or [])
