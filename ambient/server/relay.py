"""Model calls through a relay the user runs.

A relay is a small program on the user's machine that holds their model key.
The engine never sees that key: it puts each model request on the relay's
queue, the relay adds the key, calls the provider and posts the answer back.
The relay opens every connection (it asks for work and posts answers), so
nothing on the user's machine accepts connections.

The queue lives in Redis and holds seconds of in-flight work, not job state:

    relay:{relay_id}:pending   list    ids of requests waiting for the relay
    relay:req:{request_id}     string  {"relay_id", "body"} until answered or expired
    relay:ans:{request_id}     list    the answer, pushed once
    relay:{relay_id}:seen      string  when the relay last asked for work (short expiry)
    relay:{relay_id}:info      string  what the relay said about itself (never a key)

`relay_id` is an opaque id the caller (Studio) gives: one per user. The engine
has no notion of users; it only keeps one relay's requests and answers apart
from another's.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Optional
from urllib.parse import urlparse

RELAY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
# A relay that has not asked for work in this long counts as gone.
SEEN_SECONDS = 40
# The longest one wait for work may last (the relay asks again right after).
MAX_WAIT_SECONDS = 25
INFO_SECONDS = 24 * 3600
ANSWER_SECONDS = 120
# What a relay may report about itself, and how long each text may be.
INFO_FIELDS = {"provider_base_url": 300, "client": 100, "version": 40}
MAX_MODELS = 200


class RelayError(Exception):
    pass


class NeedsRelay(RelayError):
    """No relay is connected for this id."""


class RelayTimeout(RelayError):
    """The relay did not answer in time."""


class RelayRefused(RelayError):
    """The relay declined the request (its spend cap, a model it does not allow)."""


class RelayGone(RelayError):
    """The request was answered already, or expired, or belongs to another relay."""


def check_relay_id(relay_id: Any) -> str:
    if not isinstance(relay_id, str) or not RELAY_ID.match(relay_id):
        raise ValueError("relay_id must be 1-128 letters, digits or _.:- and start with a letter or digit")
    return relay_id


def _redis(broker: Any):
    r = getattr(broker, "redis", None)
    if r is None:
        raise RelayError("model calls through a relay need Redis, and this engine has none")
    return r


def _pending(relay_id: str) -> str:
    return f"relay:{relay_id}:pending"


def _seen(relay_id: str) -> str:
    return f"relay:{relay_id}:seen"


def _info(relay_id: str) -> str:
    return f"relay:{relay_id}:info"


def _req(request_id: str) -> str:
    return f"relay:req:{request_id}"


def _ans(request_id: str) -> str:
    return f"relay:ans:{request_id}"


def clean_info(raw: Any) -> dict[str, Any]:
    """What a relay reports about itself, kept to known fields. A key has no
    field here, so one sent by mistake is dropped, not stored."""
    if not isinstance(raw, dict):
        raise ValueError("the relay's details must be an object")
    out: dict[str, Any] = {}
    for name, limit in INFO_FIELDS.items():
        value = raw.get(name)
        if value is None:
            continue
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError(f"{name} must be text of at most {limit} characters")
        out[name] = value
    base = out.get("provider_base_url")
    if base is not None:
        u = urlparse(base)
        if u.scheme not in ("http", "https") or not u.netloc or u.username or u.password or u.query:
            raise ValueError("provider_base_url must be an http(s) address with no credentials or query")
    if raw.get("models") is not None:
        models = raw["models"]
        if not isinstance(models, list) or len(models) > MAX_MODELS \
                or not all(isinstance(m, str) and 0 < len(m) <= 200 for m in models):
            raise ValueError(f"models must be a list of at most {MAX_MODELS} model names")
        out["models"] = models
    if raw.get("spend_cap_usd") is not None:
        try:
            out["spend_cap_usd"] = float(raw["spend_cap_usd"])
        except (TypeError, ValueError):
            raise ValueError("spend_cap_usd must be a number") from None
    if raw.get("spent_usd") is not None:
        try:
            out["spent_usd"] = float(raw["spent_usd"])
        except (TypeError, ValueError):
            raise ValueError("spent_usd must be a number") from None
    return out


async def hello(broker: Any, relay_id: str, info: dict[str, Any]) -> dict[str, Any]:
    r = _redis(broker)
    details = {**clean_info(info), "at": time.time()}
    await r.set(_info(relay_id), json.dumps(details), ex=INFO_SECONDS)
    await r.set(_seen(relay_id), str(time.time()), ex=SEEN_SECONDS)
    return details


async def connected(broker: Any, relay_id: str) -> bool:
    return bool(await _redis(broker).exists(_seen(relay_id)))


async def status(broker: Any, relay_id: str) -> dict[str, Any]:
    r = _redis(broker)
    seen = await r.get(_seen(relay_id))
    raw = await r.get(_info(relay_id))
    return {"relay_id": relay_id, "connected": seen is not None,
            "last_seen": float(seen) if seen else None,
            "waiting": int(await r.llen(_pending(relay_id))),
            "info": json.loads(raw) if raw else None}


async def info(broker: Any, relay_id: str) -> Optional[dict[str, Any]]:
    """What the relay reported, or None when no relay is connected."""
    r = _redis(broker)
    if not await r.exists(_seen(relay_id)):
        return None
    raw = await r.get(_info(relay_id))
    return json.loads(raw) if raw else {}


async def call(broker: Any, relay_id: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
    """One request through a user's relay: `body` is what the provider gets at
    `/chat/completions`. Returns `{"status", "body"}` as the provider answered.
    Raises NeedsRelay, RelayTimeout or RelayRefused."""
    r = _redis(broker)
    if not await r.exists(_seen(relay_id)):
        raise NeedsRelay(f"no relay is connected for {relay_id}")
    request_id = f"rreq_{uuid.uuid4().hex}"
    await r.set(_req(request_id), json.dumps({"relay_id": relay_id, "body": body}), ex=int(timeout) + 60)
    await r.rpush(_pending(relay_id), request_id)
    deadline = time.monotonic() + max(1.0, float(timeout))
    got = None
    try:
        # Wait in short slices, so a relay that goes away is noticed in seconds
        # rather than at the end of the timeout. (A relay says it is there by
        # asking for work or by its hello, at least every SEEN_SECONDS.)
        while got is None:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            got = await r.blpop([_ans(request_id)], timeout=max(1, min(5, int(left))))
            if got is None and not await r.exists(_seen(relay_id)):
                raise NeedsRelay(f"the relay for {relay_id} went away before answering")
    finally:
        # Whether answered or not, the request is done: take it off the queue
        # (if no relay took it) and drop its body.
        await r.lrem(_pending(relay_id), 0, request_id)
        await r.delete(_req(request_id))
    if got is None:
        raise RelayTimeout(f"the relay did not answer within {timeout:g} s")
    answer = json.loads(got[1])
    if answer.get("refused"):
        raise RelayRefused(str(answer["refused"])[:500])
    if answer.get("error"):
        # The relay could not reach the provider.
        raise RelayError(f"the relay could not reach its provider: {str(answer['error'])[:500]}")
    return {"status": int(answer.get("status") or 0), "body": answer.get("body")}


async def next_request(broker: Any, relay_id: str, wait: float = MAX_WAIT_SECONDS) -> Optional[dict[str, Any]]:
    """The next request waiting for this relay, or None after `wait` seconds.
    Asking counts as being connected."""
    r = _redis(broker)
    deadline = time.monotonic() + max(0.0, min(float(wait), MAX_WAIT_SECONDS))
    while True:
        await r.set(_seen(relay_id), str(time.time()), ex=SEEN_SECONDS)
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        got = await r.blpop([_pending(relay_id)], timeout=max(1, int(left)))
        if got is None:
            return None
        request_id = got[1]
        raw = await r.get(_req(request_id))
        if raw is None:      # its caller gave up on it already
            continue
        req = json.loads(raw)
        if req.get("relay_id") != relay_id:
            continue
        return {"id": request_id, "path": "/chat/completions", "body": req["body"]}


async def answer(broker: Any, relay_id: str, request_id: str, payload: dict[str, Any]) -> None:
    """The relay's answer to one of its requests: `{"status", "body"}` as the
    provider sent it, `{"refused": reason}`, or `{"error": text}` when the
    provider could not be reached. Raises RelayGone for a request that is not
    this relay's or is no longer waiting."""
    r = _redis(broker)
    if not isinstance(request_id, str) or not request_id.startswith("rreq_"):
        raise RelayGone("no such request")
    raw = await r.get(_req(request_id))
    if raw is None:
        raise RelayGone("this request was answered already or is no longer waiting")
    if json.loads(raw).get("relay_id") != relay_id:
        raise RelayGone("no such request")
    # Taking the body is what claims the answer: a second answer finds nothing.
    if await r.getdel(_req(request_id)) is None:
        raise RelayGone("this request was answered already or is no longer waiting")
    if payload.get("refused"):
        out: dict[str, Any] = {"refused": str(payload["refused"])[:500]}
    elif payload.get("error"):
        out = {"error": str(payload["error"])[:500]}
    else:
        try:
            status_code = int(payload.get("status"))
        except (TypeError, ValueError):
            raise ValueError("status must be the provider's HTTP status") from None
        out = {"status": status_code, "body": payload.get("body")}
    await r.rpush(_ans(request_id), json.dumps(out))
    await r.expire(_ans(request_id), ANSWER_SECONDS)


def check_session_model(model: str) -> None:
    """Raises ValueError unless an agent session on `model` can make every model
    call through a relay. With a model that takes images or video the agent
    views clips itself; with any other, its tools would ask the server's vision
    model, on the server's key."""
    from ambient.config import get_model_modalities, model_modalities, settings
    from ambient.tools import calls_models_itself

    mods = get_model_modalities(model)
    if not mods:
        raise ValueError(f"model {model!r} is not one this engine knows (ambient/artifacts/models.json "
                         "or the OpenRouter catalog), so it cannot say which tools it can use")
    if model_modalities.IMAGE not in mods and model_modalities.VIDEO not in mods:
        raise ValueError(f"model {model!r} takes no images or video; a session on a relay needs one that does")
    if calls_models_itself(model):
        raise ValueError("on this engine the agent's tools would call the server's vision model "
                         "(DISABLE_SELF_VIDEO_ANALYSIS_TOOL is set), so sessions cannot run on a relay")
    if settings.inline_clips:
        raise ValueError("this engine sends clips inline (INLINE_CLIPS), which would send megabytes through "
                         "the relay on every turn; sessions on a relay need clips sent as links")


class Channel:
    """A relay to send model calls through: the broker and the relay's id."""

    def __init__(self, broker: Any, relay_id: str) -> None:
        self.broker = broker
        self.relay_id = check_relay_id(relay_id)

    async def info(self) -> Optional[dict[str, Any]]:
        return await info(self.broker, self.relay_id)

    async def call(self, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        return await call(self.broker, self.relay_id, body, timeout)
