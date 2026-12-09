import asyncio

from fastapi import APIRouter, Request, Response

router = APIRouter()


@router.get("/v1/healthz")
async def healthz() -> dict:
    """Liveness: the process is up and serving. Checks nothing else."""
    return {"status": "ok"}


async def _check(name: str, probe) -> tuple[str, str]:
    try:
        await asyncio.wait_for(probe(), timeout=3)
        return name, "ok"
    except Exception as exc:  # noqa: BLE001
        return name, f"failed: {type(exc).__name__}"


@router.get("/v1/readyz")
async def readyz(request: Request, response: Response) -> dict:
    """Readiness: can this worker reach what it needs? Pings Postgres, Redis and
    the index store (when the index is on). 503 if any fails. No key needed and
    no detail beyond the failing part's error type."""
    state = request.app.state
    probes = [("postgres", state.store.ping), ("redis", state.broker.ping)]
    index = getattr(state, "index", None)
    if index is not None:
        probes.append(("index", index.ping))
    checks = dict(await asyncio.gather(*(_check(name, probe) for name, probe in probes)))
    ok = all(v == "ok" for v in checks.values())
    if not ok:
        response.status_code = 503
    return {"status": "ok" if ok else "unavailable", "checks": checks}
