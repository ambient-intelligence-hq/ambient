"""The relay channel: how a relay on the user's machine takes model requests
and returns answers (ambient/server/relay.py).

A relay does not call these directly. Studio does, for the user its own token
belongs to, with that user's member key: a member reaches only the relay whose
id is their own, so one user's relay can never take or answer another's
requests. The full key reaches any relay; the read key none.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, Request, Response

from ambient.server import relay
from ambient.server.auth import require_api_key
from ambient.server.errors import APIError, bad_request, not_found
from ambient.server.scope import owner_of, public_only

logger = logging.getLogger(__name__)


async def _own_relay_only(request: Request) -> None:
    owner = owner_of(request)
    if owner:
        if request.path_params.get("relay_id") != owner:
            raise not_found("relay", str(request.path_params.get("relay_id")))
        return
    if public_only(request):
        raise APIError(403, "forbidden", "this route is not available in the public scope")


router = APIRouter(prefix="/v1/relay", dependencies=[Depends(require_api_key), Depends(_own_relay_only)])


def _broker(request: Request) -> Any:
    broker = getattr(request.app.state, "broker", None)
    if getattr(broker, "redis", None) is None:
        raise APIError(503, "unavailable", "the relay channel needs Redis, and this engine has none")
    return broker


def _id(relay_id: str) -> str:
    try:
        return relay.check_relay_id(relay_id)
    except ValueError as exc:
        raise bad_request(str(exc))


@router.post("/{relay_id}/hello")
async def relay_hello(relay_id: str, request: Request, body: dict[str, Any] = Body(default={})) -> dict:
    """What the relay says about itself: `provider_base_url` (where it sends
    requests, so the engine shapes them for that provider), `models`,
    `spend_cap_usd`, `spent_usd`, `client`, `version`. Never a key: unknown
    fields are dropped."""
    try:
        details = await relay.hello(_broker(request), _id(relay_id), body, instance=body.get("instance"))
    except ValueError as exc:
        raise bad_request(str(exc))
    return {"type": "relay", "relay_id": relay_id, "connected": True, "info": details}


@router.post("/{relay_id}/next")
async def relay_next(relay_id: str, request: Request, body: dict[str, Any] = Body(default={})):
    """Wait up to `wait` seconds (at most 25) for a request. Returns
    `{id, path, body}`, or 204 when none came. Asking keeps the relay counted
    as connected; ask again right after an answer or a 204."""
    try:
        wait = float(body.get("wait", relay.MAX_WAIT_SECONDS))
    except (TypeError, ValueError):
        raise bad_request("wait must be a number of seconds")
    got = await relay.next_request(_broker(request), _id(relay_id), wait, instance=body.get("instance"))
    if got is None:
        return Response(status_code=204)
    return {"type": "relay_request", **got}


async def _charge_late(request: Request, charge: dict[str, Any], cost: float) -> None:
    """A call its caller gave up on was still billed: add it to the job item it
    was made for, so the run's spend (and its budget) count it."""
    svc = getattr(request.app.state, "jobs", None)
    if svc is None or not charge.get("run_id") or not charge.get("item_id"):
        return
    try:
        await svc.store.add_cost(charge["run_id"], charge["item_id"], cost, owner=charge.get("owner") or "")
    except Exception:  # noqa: BLE001 - the answer is refused either way
        logger.exception("could not charge a late relay answer to %s", charge)


@router.post("/{relay_id}/answer")
async def relay_answer(relay_id: str, request: Request, body: dict[str, Any] = Body(...)) -> dict:
    """The answer to a request: `{id, status, body}` as the provider returned
    it, `{id, refused}` when the relay declines it (its spend cap, a model it
    does not allow), or `{id, error}` when the provider could not be reached."""
    try:
        await relay.answer(_broker(request), _id(relay_id), body.get("id"), body, instance=body.get("instance"))
    except relay.RelayGone as exc:
        if exc.charge and exc.cost_usd > 0:
            await _charge_late(request, exc.charge, exc.cost_usd)
        raise not_found("relay request", str(body.get("id")) if body.get("id") else "") from exc
    except ValueError as exc:
        raise bad_request(str(exc))
    return {"type": "relay_answer", "id": body.get("id"), "accepted": True}


@router.get("/{relay_id}")
async def relay_status(relay_id: str, request: Request) -> dict:
    """Whether a relay is connected, when it last asked for work, how many
    requests wait for it, and what it reported about itself (never a key)."""
    return {"type": "relay", **await relay.status(_broker(request), _id(relay_id))}
