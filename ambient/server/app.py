from contextlib import asynccontextmanager

from fastapi import FastAPI

from ambient.config import settings
from ambient.server.broker import Broker
from ambient.server.ingest import IngestWorker
from ambient.server.routes import admin, health, index as index_routes, jobs as jobs_routes, managed_agents
from ambient.server.routes import relay as relay_routes
from ambient.server.routes.managed_agents import seed_defaults
from ambient.server.store import Store
import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
log = logging.getLogger(__name__)

@asynccontextmanager
async def _lifespan(app: FastAPI):
    # Shared, durable state: Postgres (sessions/events/metadata) + Redis (run
    # ownership lease + SSE fan-out). Agents/environments/files now live in the
    # store, not in-memory, so any worker / replica can serve any request.
    store = Store()
    await store.connect()
    await seed_defaults(store)
    broker = Broker()
    await broker.connect()
    # The video index (segments + vectors): Postgres with pgvector, else SQLite.
    index = search = None
    if settings.index_enabled:
        from ambient.index.registry import build_index, ensure_default_collection
        from ambient.index.search import SearchService
        index = await build_index()
        await ensure_default_collection(index)
        search = SearchService(index)
        from ambient.index.runtime import set_runtime
        set_runtime(index, search)
    # Background ingestion (Redis stream consumer): descriptions + index jobs.
    ingest = IngestWorker(store=store, index=index)
    await ingest.start()
    from ambient.server.indexing import ImportRunner
    app.state.index = index
    app.state.search = search
    app.state.imports = ImportRunner(store, index, ingest) if index is not None else None
    if app.state.imports is not None:
        # Carries on imports that a restart interrupted.
        app.state.imports.start_resumer()
    app.state.store = store
    app.state.broker = broker
    app.state.ingest = ingest
    # Process-local cache of live SessionRunner objects. NOT the source of truth:
    # ownership is the Redis lease, state is Postgres. A runner missing here is
    # rehydrated on demand.
    app.state.runners = {}  # session_id -> SessionRunner
    # Stops idle sessions' sandboxes and drops idle runners from this cache.
    from ambient.server.reaper import SessionReaper
    reaper = SessionReaper(store=store, broker=broker, runners=app.state.runners)
    await reaper.start()
    # Jobs: one recipe run over many videos (routes under /v1/jobs).
    from ambient.server.jobs import JobService
    app.state.jobs = JobService(app, broker)
    await app.state.jobs.start()
    try:
        yield
    finally:
        await app.state.jobs.stop()
        await reaper.stop()
        if app.state.imports is not None:
            await app.state.imports.stop()
        for runner in list(app.state.runners.values()):
            await runner.terminate()
        await ingest.stop()
        if index is not None:
            await index.close()
        await broker.close()
        await store.close()


app = FastAPI(title="Ambient Agent API", version="0.1.0", lifespan=_lifespan)
# Cross-origin browser access is off unless origins are listed. Keys travel in
# headers, never cookies, so credentials are not allowed.
_cors_origins = [o.strip() for o in (settings.cors_allowed_origins or "").split(",") if o.strip()]
if _cors_origins:
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["authorization", "x-api-key", "x-ambient-scope", "content-type", "range",
                       "anthropic-version", "anthropic-beta", "last-event-id"],
        expose_headers=["content-range", "accept-ranges", "content-length", "retry-after"],
        max_age=600,
    )
app.include_router(health.router)
# Anthropic Managed Agents protocol (the Anthropic SDK talks to these routes).
app.include_router(managed_agents.router)
# Video index: collections, imports, search, moments.
app.include_router(index_routes.router)
# Operator controls: pause/resume and today's spend.
app.include_router(admin.router)
# Jobs: recipes, samples and runs over many videos.
app.include_router(jobs_routes.router)
# Relay channel: model calls on a user's own key, through a relay they run.
app.include_router(relay_routes.router)
# No same-origin UI is served here: the Studio console (ambient/studio/console) is
# the single UI and deploys separately, talking to these /v1 routes over the API.