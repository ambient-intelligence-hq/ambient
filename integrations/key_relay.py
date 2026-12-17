"""A minimal key relay: model calls for your Ambient jobs, made on your own key.

The engine sends each model request here instead of calling a provider itself.
This program adds your key, calls your provider and sends the answer back.
Your key goes only to your provider: never to the engine.

This is the development relay. It talks to an engine's /v1/relay routes with
the engine's API key; the relay people install (the local MCP package) talks
to Studio with their own Ambient token instead.

    export RELAY_PROVIDER_API_KEY=sk-or-...        # your provider key
    export AMBIENT_ENGINE_KEY=...                  # the engine's API key
    python integrations/key_relay.py --relay-id me --spend-cap 0.50

Settings (flags, or the environment variable in brackets):
  --engine-url     [AMBIENT_ENGINE_URL]       default http://127.0.0.1:8080
  --relay-id       [RELAY_ID]                 the id runs name as their relay_id
  --provider-url   [RELAY_PROVIDER_BASE_URL]  default https://openrouter.ai/api/v1
  --spend-cap      [RELAY_SPEND_CAP_USD]      refuse calls once this much is spent (0 = none)
  --models         [RELAY_MODELS]             comma-separated; refuse any other model
  --parallel       [RELAY_PARALLEL]           requests handled at once (default 4)
  --log            [RELAY_LOG]                a JSON Lines file of every call (default key_relay.log.jsonl)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import time
from typing import Any, Optional

import httpx

VERSION = "0.1"
HELLO_EVERY = 15          # seconds; the engine counts a relay gone after 40 s of silence
PROVIDER_TIMEOUT = 600


class Relay:
    def __init__(self, args: argparse.Namespace, key: str) -> None:
        self.engine_url = args.engine_url.rstrip("/")
        self.relay_id = args.relay_id
        self.provider = args.provider_url.rstrip("/")
        self.cap = float(args.spend_cap or 0)
        self.models = {m.strip() for m in (args.models or "").split(",") if m.strip()}
        self.parallel = max(1, int(args.parallel))
        self.log_path = args.log
        self.spent = 0.0
        self.calls = 0
        self._key = key          # only ever put in the provider's Authorization header
        self._engine = httpx.AsyncClient(base_url=f"{self.engine_url}/v1/relay/{self.relay_id}",
                                         headers={"x-api-key": args.engine_key}, timeout=60)
        self._provider = httpx.AsyncClient(timeout=PROVIDER_TIMEOUT)
        self._stop = asyncio.Event()

    # --- talking to the engine (no key in any of these) -------------------
    async def hello(self) -> None:
        details: dict[str, Any] = {"provider_base_url": self.provider, "client": "ambient key_relay.py",
                                   "version": VERSION, "spent_usd": round(self.spent, 6)}
        if self.cap:
            details["spend_cap_usd"] = self.cap
        if self.models:
            details["models"] = sorted(self.models)
        r = await self._engine.post("/hello", json=details)
        r.raise_for_status()

    async def heartbeat(self) -> None:
        while not self._stop.is_set():
            try:
                await self.hello()
            except Exception as exc:  # noqa: BLE001 - keep trying; the engine may be restarting
                print(f"[relay] engine unreachable: {exc}", file=sys.stderr)
            try:
                await asyncio.wait_for(self._stop.wait(), HELLO_EVERY)
            except asyncio.TimeoutError:
                pass

    async def answer(self, request_id: str, payload: dict[str, Any]) -> None:
        r = await self._engine.post("/answer", json={"id": request_id, **payload})
        if r.status_code == 404:
            print(f"[relay] {request_id}: the engine stopped waiting for this answer", file=sys.stderr)
            return
        r.raise_for_status()

    # --- one request ------------------------------------------------------
    def refuse_reason(self, req: dict[str, Any]) -> Optional[str]:
        if req.get("path") != "/chat/completions":
            return f"this relay only makes chat completion calls, not {req.get('path')!r}"
        body = req.get("body")
        if not isinstance(body, dict):
            return "the request has no body"
        model = body.get("model")
        if self.models and model not in self.models:
            return f"model {model!r} is not in this relay's allowed models"
        if self.cap and self.spent >= self.cap:
            return f"spend cap reached (${self.spent:.4f} of ${self.cap:.2f})"
        return None

    async def handle(self, req: dict[str, Any]) -> None:
        request_id = req["id"]
        reason = self.refuse_reason(req)
        if reason:
            print(f"[relay] {request_id}: refused: {reason}")
            await self.answer(request_id, {"refused": reason})
            return
        body = req["body"]
        began = time.monotonic()
        try:
            resp = await self._provider.post(
                f"{self.provider}/chat/completions", json=body,
                headers={"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"})
        except httpx.HTTPError as exc:
            await self.answer(request_id, {"error": f"{type(exc).__name__}: {exc}"})
            return
        try:
            out: Any = resp.json()
        except ValueError:
            out = resp.text[:2000]
        usage = out.get("usage") if isinstance(out, dict) else None
        cost = float((usage or {}).get("cost") or 0)
        self.spent += cost
        self.calls += 1
        seconds = round(time.monotonic() - began, 2)
        entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "request": request_id, "model": body.get("model"),
                 "status": resp.status_code, "seconds": seconds, "cost_usd": cost,
                 "tokens_in": (usage or {}).get("prompt_tokens"), "tokens_out": (usage or {}).get("completion_tokens"),
                 "request_bytes": len(json.dumps(body))}
        print(f"[relay] {body.get('model')} {resp.status_code} {seconds}s ${cost:.5f} (total ${self.spent:.4f})")
        if self.log_path:
            with open(self.log_path, "a") as f:
                f.write(json.dumps(entry) + "\n")
        await self.answer(request_id, {"status": resp.status_code, "body": out})

    async def worker(self) -> None:
        while not self._stop.is_set():
            try:
                r = await self._engine.post("/next", json={"wait": 25}, timeout=40)
                if r.status_code == 204:
                    continue
                r.raise_for_status()
                await self.handle(r.json())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                print(f"[relay] {type(exc).__name__}: {exc}", file=sys.stderr)
                await asyncio.sleep(2)

    async def run(self) -> None:
        await self.hello()
        print(f"[relay] connected as {self.relay_id!r} to {self.engine_url}; calling {self.provider}"
              + (f"; cap ${self.cap:.2f}" if self.cap else "") + (f"; models {sorted(self.models)}" if self.models else ""))
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._stop.set)
            except NotImplementedError:
                pass
        tasks = [asyncio.create_task(self.heartbeat())] + [asyncio.create_task(self.worker())
                                                           for _ in range(self.parallel)]
        await self._stop.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._engine.aclose()
        await self._provider.aclose()
        print(f"[relay] stopped after {self.calls} calls, ${self.spent:.4f}")


def main() -> None:
    env = os.environ.get
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--engine-url", default=env("AMBIENT_ENGINE_URL", "http://127.0.0.1:8080"))
    p.add_argument("--engine-key", default=env("AMBIENT_ENGINE_KEY", ""))
    p.add_argument("--relay-id", default=env("RELAY_ID"))
    p.add_argument("--provider-url", default=env("RELAY_PROVIDER_BASE_URL", "https://openrouter.ai/api/v1"))
    p.add_argument("--spend-cap", default=env("RELAY_SPEND_CAP_USD", "0"))
    p.add_argument("--models", default=env("RELAY_MODELS", ""))
    p.add_argument("--parallel", default=env("RELAY_PARALLEL", "4"))
    p.add_argument("--log", default=env("RELAY_LOG", "key_relay.log.jsonl"))
    args = p.parse_args()
    key = env("RELAY_PROVIDER_API_KEY")
    if not key:
        p.error("set RELAY_PROVIDER_API_KEY to your provider key (it is never sent to the engine)")
    if not args.relay_id:
        p.error("--relay-id (or RELAY_ID) is required")
    asyncio.run(Relay(args, key).run())


if __name__ == "__main__":
    main()
