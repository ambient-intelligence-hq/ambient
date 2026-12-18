"""Daily spend counter, daily cap, and the pause switch.

Both live in Redis so every worker sees them:

- ``ambient:spend:<UTC date>`` adds up the cost of model calls made today by
  agent runs (ambient/server/runner.py) and by search reranking.
- ``ambient:paused`` is set by ``POST /v1/admin/pause`` and cleared by ``/resume``.

While paused, new agent runs and imports are refused. At the daily cap
(``DAILY_SPEND_CAP_USD``, 0 = no cap) new agent runs are refused until the next
UTC day. Search keeps working in both cases, without the paid rerank step.
Runs already in flight finish: each is bounded by its own per-run caps.

If Redis can't be read the checks let the request through, and a failed add is
logged and dropped: a counter outage must not take the engine down.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ambient.config import settings
from ambient.server.errors import APIError

log = logging.getLogger(__name__)

PAUSE_KEY = "ambient:paused"
_KEEP_SECONDS = 3 * 24 * 3600


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _spend_key(day: Optional[str] = None) -> str:
    return f"ambient:spend:{day or _today()}"


def _resets_at() -> str:
    now = datetime.now(timezone.utc)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.isoformat().replace("+00:00", "Z")


def _redis(broker: Any):
    return getattr(broker, "redis", None)


async def add(broker: Any, usd: float) -> None:
    """Add model-call cost to today's total."""
    r = _redis(broker)
    if r is None or not usd or usd <= 0:
        return
    try:
        key = _spend_key()
        await r.incrbyfloat(key, float(usd))
        await r.expire(key, _KEEP_SECONDS)
    except Exception:  # noqa: BLE001
        log.exception("could not record $%.4f of spend", usd)


async def today(broker: Any) -> float:
    r = _redis(broker)
    if r is None:
        return 0.0
    return float(await r.get(_spend_key()) or 0)


async def pause(broker: Any, reason: Optional[str] = None) -> None:
    r = _redis(broker)
    if r is None:
        raise APIError(503, "unavailable", "pause needs Redis")
    at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    await r.set(PAUSE_KEY, json.dumps({"reason": (reason or "").strip()[:300] or None, "at": at}))


async def resume(broker: Any) -> None:
    r = _redis(broker)
    if r is not None:
        await r.delete(PAUSE_KEY)


async def status(broker: Any) -> dict:
    """Whether runs and imports are allowed right now, and why not."""
    paused = None
    spent = 0.0
    r = _redis(broker)
    if r is not None:
        try:
            raw = await r.get(PAUSE_KEY)
            paused = json.loads(raw) if raw else None
            spent = float(await r.get(_spend_key()) or 0)
        except Exception:  # noqa: BLE001
            log.exception("could not read spend state; allowing the request")
    cap = max(0.0, float(settings.daily_spend_cap_usd or 0))
    cap_reached = bool(cap) and spent >= cap
    return {
        "type": "engine_status",
        "paused": paused is not None,
        "pause_reason": (paused or {}).get("reason"),
        "paused_at": (paused or {}).get("at"),
        "spend_today_usd": round(spent, 4),
        "daily_spend_cap_usd": cap or None,
        "cap_reached": cap_reached,
        "cap_resets_at": _resets_at() if cap_reached else None,
        "runs_allowed": paused is None and not cap_reached,
        "imports_allowed": paused is None,
    }


def _paused_error(st: dict, what: str) -> APIError:
    reason = f": {st['pause_reason']}" if st.get("pause_reason") else ""
    return APIError(503, "paused", f"{what} are paused on this server{reason}",
                    {"paused_at": st.get("paused_at")})


async def require_runs_allowed(broker: Any) -> None:
    st = await status(broker)
    if st["paused"]:
        raise _paused_error(st, "agent runs")
    if st["cap_reached"]:
        raise APIError(429, "daily_spend_cap_reached",
                       "this server has reached its daily spend cap; agent runs start again "
                       f"at {st['cap_resets_at']}",
                       {"resets_at": st["cap_resets_at"]})


async def require_not_paused(broker: Any) -> None:
    """For work on a user's own key (a relay): only the pause switch applies,
    not the daily cap, which guards the server's account."""
    st = await status(broker)
    if st["paused"]:
        raise _paused_error(st, "runs")


async def require_imports_allowed(broker: Any) -> None:
    st = await status(broker)
    if st["paused"]:
        raise _paused_error(st, "imports")


async def paid_search_allowed(broker: Any) -> bool:
    return (await status(broker))["runs_allowed"]
