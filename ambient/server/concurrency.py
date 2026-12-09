"""How many agent runs may be in flight at once.

Two limits, both held in Redis so they count across workers and replicas:

- ``MAX_CONCURRENT_RUNS`` (0 = no limit): runs on the whole server. Past it a
  new message is refused with ``429 busy``.
- ``MAX_RUNS_PER_USER`` (default 1, 0 = no limit): runs for one user, for
  sessions created with ``metadata.user_id``. Sessions without a user id are
  not counted per user. Past it: ``429 run_in_progress``.

A slot is taken when a message is accepted (routes/managed_agents.send_events),
kept alive while the run goes on and given back when the run ends (runner). Like the run
lease, a slot expires on its own if a worker dies mid-run.

Without Redis, or if Redis can't be reached, runs are let through.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from ambient.config import settings
from ambient.server.errors import APIError

log = logging.getLogger(__name__)

RUNS_KEY = "ambient:runs"            # sorted set: session id -> slot expiry (unix seconds)
_SLOT_SECONDS = 600                   # same lifetime as the run lease (broker.lease_ms)

# Take a slot if one is free. Expired slots are dropped first; a session that
# already holds a slot keeps it.
_ACQUIRE_LUA = """
redis.call('zremrangebyscore', KEYS[1], '-inf', ARGV[1])
if not redis.call('zscore', KEYS[1], ARGV[4]) then
  if tonumber(ARGV[3]) > 0 and redis.call('zcard', KEYS[1]) >= tonumber(ARGV[3]) then
    return 0
  end
end
redis.call('zadd', KEYS[1], ARGV[2], ARGV[4])
return 1
"""

_RELEASE_IF_MINE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""


def _redis(broker: Any):
    return getattr(broker, "redis", None)


def _user_key(user_id: str) -> str:
    return f"ambient:user-run:{user_id}"


def _session_user_key(session_id: str) -> str:
    return f"ambient:run-user:{session_id}"


def user_id_of(record: Optional[dict]) -> Optional[str]:
    """The user a session belongs to: ``metadata.user_id``, when the creator sent one."""
    uid = ((record or {}).get("metadata") or {}).get("user_id")
    return str(uid)[:200] if uid not in (None, "") else None


async def acquire(broker: Any, session_id: str, user_id: Optional[str] = None) -> None:
    """Take this run's slots, or raise 429. Call after the run lease is held."""
    r = _redis(broker)
    if r is None:
        return
    per_user = max(0, int(settings.max_runs_per_user or 0))
    limit = max(0, int(settings.max_concurrent_runs or 0))
    try:
        if user_id and per_user:
            # One key per user holds the session being answered. (per_user > 1 is
            # treated as "no per-user limit": only 0 and 1 are meaningful today.)
            if per_user == 1:
                ok = await r.set(_user_key(user_id), session_id, nx=True, px=_SLOT_SECONDS * 1000)
                if not ok and await r.get(_user_key(user_id)) != session_id:
                    raise APIError(429, "run_in_progress",
                                   "You already have a question being answered. Wait for it to "
                                   "finish, then ask again.")
                await r.set(_session_user_key(session_id), user_id, px=_SLOT_SECONDS * 1000)
        now = time.time()
        got = await r.eval(_ACQUIRE_LUA, 1, RUNS_KEY, now, now + _SLOT_SECONDS, limit, session_id)
        if not got:
            await _release_user(r, session_id)
            raise APIError(429, "busy",
                           "The server is busy answering other questions. Try again in a minute.",
                           {"max_concurrent_runs": limit})
    except APIError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("could not check run limits (session=%s); allowing the run", session_id)


async def renew(broker: Any, session_id: str) -> None:
    """Keep a running session's slots alive (called each turn)."""
    r = _redis(broker)
    if r is None:
        return
    try:
        # XX: only if the slot is still there, so a released run isn't re-added.
        await r.zadd(RUNS_KEY, {session_id: time.time() + _SLOT_SECONDS}, xx=True)
        uid = await r.get(_session_user_key(session_id))
        if uid:
            await r.pexpire(_session_user_key(session_id), _SLOT_SECONDS * 1000)
            if await r.get(_user_key(uid)) == session_id:
                await r.pexpire(_user_key(uid), _SLOT_SECONDS * 1000)
    except Exception:  # noqa: BLE001
        log.exception("could not renew run slots (session=%s)", session_id)


async def keep_alive(broker: Any, session_id: str, every: float = _SLOT_SECONDS / 4) -> None:
    """Renew a running session's slots until cancelled. One turn can outlast a
    slot's lifetime (long tool calls), so the per-turn renewal alone would let
    the limits lapse mid-run."""
    while True:
        await asyncio.sleep(every)
        await renew(broker, session_id)


async def _release_user(r: Any, session_id: str) -> None:
    uid = await r.get(_session_user_key(session_id))
    if uid:
        await r.eval(_RELEASE_IF_MINE_LUA, 1, _user_key(uid), session_id)
        await r.delete(_session_user_key(session_id))


async def release(broker: Any, session_id: str) -> None:
    """Give back a session's slots. Safe to call when it holds none."""
    r = _redis(broker)
    if r is None:
        return
    try:
        await r.zrem(RUNS_KEY, session_id)
        await _release_user(r, session_id)
    except Exception:  # noqa: BLE001
        log.exception("could not release run slots (session=%s)", session_id)


async def running(broker: Any) -> int:
    """Runs in flight on the whole server right now."""
    r = _redis(broker)
    if r is None:
        return 0
    await r.zremrangebyscore(RUNS_KEY, "-inf", time.time())
    return int(await r.zcard(RUNS_KEY))
