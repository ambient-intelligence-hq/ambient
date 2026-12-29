# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

**Ambient** is a video-understanding / research agent that reasons over long-form
videos and returns structured, citation-backed answers. The Python package is
`ambient/` (the repo directory is `vaan_db`). The server speaks the **Anthropic
Managed Agents protocol**, so the official Anthropic SDK (`client.beta.agents` /
`client.beta.sessions`) drives it directly — see the README for the end-to-end
SDK flow and `notebooks/test_sdk.ipynb` for a runnable version.

## Commands

Dependency + env management is `uv` (Python 3.13). There is **no lint config and
no formal test runner config** — tests are plain `unittest`.

```bash
# Infra (Postgres + Redis) — required by the server
docker compose up -d postgres redis

# Run the server from source against that infra (http://127.0.0.1:8080)
uv run python -m ambient.server

# Full stack (API + Postgres + Redis), 2 workers via SERVER_WORKERS
docker compose up -d --build

# Health check
curl http://127.0.0.1:8080/v1/healthz

# Tests (no pytest config; use unittest). Single test:
uv run python -m unittest tests.test_session_startup
uv run python -m unittest tests.test_session_startup.<TestClass>.<test_method>

# Standalone agent harness (single-file, no server/DB) — edit __main__ to set the
# video_id / question / response schema, then:
uv run python ambient/agent.py

# MCP server exposing analyze_video as a Claude Code tool (stdio)
uv run python integrations/mcp_video_agent.py
```

Configuration is a `.env` in the repo root loaded by pydantic-settings
(`ambient/config.py`). The `docker-compose.yml` `api` service overrides
`DATABASE_URL` / `REDIS_URL` to reach the sibling containers.

## Two agent implementations (do not confuse them)

- **`ambient/agent.py`** is an intentional **standalone single-file harness** for
  quick local experiments — its own LLM loop, its own message normalization, runs
  from `__main__`, writes trajectories to `ambient/trajectories/`. It is *not*
  dead code and is *not* on the server path. Do not "consolidate" it into the
  server.
- **`ambient/server/`** is the production path. `SessionRunner` in
  `ambient/server/runner.py` is the real agent loop, one instance per session.
  The two loops share concepts (Anthropic↔OpenAI message shaping, `_retain_last_n_by_type`
  clip/frame windowing) but are deliberately separate code.

## Server architecture (the big picture)

Request flow: **Anthropic SDK → `routes/managed_agents.py` → `SessionRunner` →
`ToolDispatcher` → tools → LLM gateway**, with events persisted and fanned out
over SSE.

- **`server/app.py`** — FastAPI lifespan wires up `Store`, `Broker`,
  `IngestWorker`, and seeds a default agent/environment. No UI is served here: the
  Studio console (`ambient/studio/console`) is the single UI and deploys separately,
  talking to the `/v1` routes. `app.state.runners` is a *process-local cache only* —
  never the source of truth.
- **State is external, not in-process.** Ownership + durable state live in
  Postgres and Redis so any worker/replica can serve any request:
  - **`server/store.py` (Postgres, asyncpg)** — sessions/events/agents/environments/files
    as JSONB. Crucially, `sessions.messages` (the runner's whole conversation) is
    persisted after every turn so any worker can **rehydrate** a session it didn't
    create (`_get_or_rehydrate_runner` in the managed-agents route).
  - **`server/broker.py` (Redis)** — the per-session **run-ownership lease** and
    **SSE pub/sub fan-out** across workers. This is what makes `SERVER_WORKERS > 1`
    work.
- **`SessionRunner`** owns the message list, the `ToolDispatcher`, the run
  `asyncio.Task`, and SSE emission. Key behaviors: session readiness never blocks
  on the ingest pipeline (description resolves on a background task and is injected
  once ready); the first run *does* wait bounded for the description
  (`first_turn_wait_for_description`); youtube sources block tool calls until the
  source MP4 lands on S3 (`_await_source_ready`); token/cost usage is accumulated
  and persisted (survives rehydration).
- **`server/ingest.py` (`IngestWorker`)** — background video-description
  generation. Upload enqueues the `video_id` on a Redis stream; a consumer runs
  `get_video_description` and persists the text: on the host with `inprocess`,
  or in an **ephemeral** E2B sandbox only when `SANDBOX_BACKEND=e2b`. Also
  handles YouTube imports (download/remux/upload). `ensure_description()`
  is the read side used at session readiness. At-least-once delivery via consumer
  group PEL + a leader-locked sweeper for stuck rows.

## Where a video's file lives

`VIDEO_FOLDER/<video_id>.<ext>` is a cache, not the source of truth. The file
record says where the video came from (`r2_key` in object storage, or
`source_uri` / `source_span` for an import from the Hub or a bucket), and
`server/sources.py` `ensure_local()` fetches it again on a host that does not
have it. It is called where work starts (an index job, a session's first run,
Studio's player), so readers below that keep reading the local file. Hub
downloads for one video are moved into `VIDEO_FOLDER` (never linked into the
Hub cache). Every download (import, re-fetch, YouTube) first calls `sources.make_room`,
which evicts the least recently used re-fetchable files until the file fits
with `VIDEO_CACHE_MIN_FREE_GB` (default 2) left free on the volume;
`VIDEO_CACHE_MAX_GB` is an optional extra cap. A Hub import clears that
dataset from the Hub cache when it ends. Uploads with no bucket have no other copy.

## Tools and sandbox backends

- **Tools always run in the server process** (`server/sandbox/dispatcher.py`),
  each offloaded to a worker thread with its own event loop so blocking ffmpeg /
  aiohttp work never stalls the server loop or SSE streams. Concurrent tool calls
  in a turn run in parallel.
- **`ambient/tools/__init__.py` selects the tool set by the agent model's
  modalities** (from `ambient/artifacts/models.json` via
  `get_model_modalities`): `search_clip` + `focus_clip` are always present;
  image-capable models also get `grab_frames`, `draw_bounding_box`, `draw_point`;
  text-only models get `annotate_frames` instead. When adding/renaming a tool,
  update both `TOOL_REGISTRY` (dispatch) and the `*_TOOLS` schema lists here.
- **Only media ops vary by backend** (`settings.sandbox_backend`), selected in
  `tools/video_backend.py`. There is **one host-local backend and one sandbox
  backend** (no separate "inprocess" implementation):
  - `inprocess` (default) → the **range proxy**
    (`tools/rangeproxy_video_tools.py`): ffmpeg on the host, in-process. It reads
    a locally-cached source in `VIDEO_FOLDER` when present, else HTTP range-reads
    the S3/R2 source (fetching only the requested window). Needs `ffmpeg` on PATH;
    works for dev without S3/e2b as long as the file is on disk. Covers the full
    tool surface — clips, frames, annotate, and `get_overview_frames`.
  - `e2b` → media runs in a per-session E2B sandbox
    (`tools/sandbox_video_tools.py`); requires S3/R2 + `E2B_API_KEY`. The runner
    owns the box and publishes it to tools via the `current_media_box` ContextVar
    (`asyncio.to_thread` copies the context into the worker thread). An active
    `current_media_box` always wins. On this backend ingestion also boots an
    ephemeral box per job; with `inprocess` nothing uses E2B. A session's box
    stays up until the reaper finds the session idle for
    `SESSION_IDLE_TTL_SECONDS` (30 min), so many short sessions (job agent
    steps) can reach the account's concurrent-sandbox limit.
  - **LLM calls always stay on the host** — the sandbox only does media work.

## UI and design system

Before any Studio UI work, read `docs/design-system.md`. Use the design tokens
(`bg-panel`, `border-line`, `text-brand-text`, … from `app/globals.css`) and the
shared pieces in `components/ds/`, never hex values or Tailwind palette colours.
Tokens live in `ambient/studio/console/design-tokens/` (W3C format); after
editing them run `pnpm tokens`. Check changes in Storybook (`pnpm storybook`)
in both light and dark.

## E2B sandbox template

The media sandbox image lives in
`ambient/sandboxes/e2b/templates/video-analysis-v1/`. The **dev template
`video-analysis-v1-dev` is the active one** (`E2B_TEMPLATE` in `.env`). Rebuild
after changing `main.py`/`template.py`/`Dockerfile`:

```bash
cd ambient/sandboxes/e2b/templates/video-analysis-v1
python build_dev.py     # or: make e2b-build-dev  (build_prod.py for prod)
```

Requires `E2B_API_KEY` exported (e.g. `export $(grep E2B_API_KEY .env)`).

## LLM gateway

The agent talks to an **OpenAI-compatible chat-completions endpoint**
(`LLM_BASE_URL`/`LLM_API_KEY`, e.g. OpenRouter; model = `AGENT_MODEL`). Both agent
loops convert Anthropic-style `tool_use`/`tool_result` blocks to OpenAI
`tool_calls`/`tool` messages and back, request `reasoning`, and stream. Provider
quirks and per-model quality caps (fps/dimension/size for clip analysis) are in
`ambient/config.py` (`get_provider_quality_settings`, `provider_quality_settings`).
`settings.inline_clips` embeds clips as base64 data URLs so the core agent can run
with no S3 bucket.

## Notes

- `TODO.md` tracks production-readiness gaps (the server is a correct prototype).
  `server/reaper.py` stops idle sessions' sandboxes and evicts cached runners;
  a reaped session boots a fresh sandbox on its next message.
- `docs/` holds design specs (session-startup latency, video-I/O optimizations)
  that explain the description-off-critical-path and tiling/streaming decisions in
  `config.py`.
</content>
</invoke>
