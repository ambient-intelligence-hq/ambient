# Self-hosting Ambient

This guide covers running Ambient on your own infrastructure: what the pieces
are, three ways to deploy them, how to use external Postgres, Redis and S3, and
why we recommend the **e2b sandbox** for any shared or long-lived install.

For a quick local try-out, see [Install](../README.md#install)
in the main README.

- [Architecture: the layers](#architecture-the-layers)
- [Choose a deployment](#choose-a-deployment)
- [Recommended: run media in an e2b sandbox](#recommended-run-media-in-an-e2b-sandbox)
- [Option A — the install script](#option-a--the-install-script)
- [Option B — Docker Compose](#option-b--docker-compose)
- [Option C — external Postgres, Redis and S3](#option-c--external-postgres-redis-and-s3)
- [Reverse proxy and access control](#reverse-proxy-and-access-control)
- [Operations](#operations)
- [Configuration reference](#configuration-reference)

---

## Architecture: the layers

```
 Browser ──► Studio (Next.js, :3000) ──► Engine (FastAPI, :8080) ──► LLM endpoint
                  │                          │  │  │                 (OpenAI-compatible)
                  ▼                          │  │  └──► Media backend
             Postgres (studio db)            │  │        inprocess: ffmpeg in the engine
                                             │  │        e2b:       per-session sandbox ──► S3
                                             │  └──► Redis   (leases, SSE fan-out, ingest queue)
                                             └─────► Postgres (engine db) + video storage
 Anthropic SDK ────────────────────────────► Engine (Managed Agents API)
```

| Layer | What it does | Needs |
|---|---|---|
| **Studio** | Web UI: chats, video library, streaming answers. Talks only to the engine; the engine API key never reaches the browser. | Its own Postgres database, `AUTH_SECRET`, `ENGINE_URL`, `ENGINE_API_KEY` |
| **Engine** | The agent: sessions, tool loop, video ingest (descriptions, YouTube imports). Serves the [Managed Agents API](../README.md#usage-with-the-anthropic-sdk). | Postgres, Redis, an LLM endpoint + key |
| **Postgres** | Engine: sessions, event logs, agents, files. Studio: users, chats, messages. | Postgres 14+ (16 is what we ship) |
| **Redis** | Per-session run lease and SSE fan-out across workers, plus the ingest job stream. | Redis 6.2+ with Streams and Pub/Sub; persistence (AOF) recommended |
| **Media backend** | Cuts clips, samples frames, runs the agent's shell tool. `inprocess` = ffmpeg inside the engine container. `e2b` = an isolated cloud sandbox per session. | `inprocess`: nothing extra. `e2b`: an e2b account + S3 |
| **Object storage** | Durable copy of each video, pre-cut clip tiles, and files the agent exports (`upload_artifact`). | S3-compatible bucket. Optional for `inprocess`, **required** for `e2b` |
| **LLM endpoint** | The agent model (plans, answers) and the video model (watches clips). | Any OpenAI-compatible chat-completions endpoint: OpenRouter, a self-hosted vLLM, … |

Every piece of state lives in Postgres, Redis and storage, never in the engine
process — so engine workers and replicas are interchangeable.

---

## Choose a deployment

| | A. Install script | B. Docker Compose | C. External services |
|---|---|---|---|
| Best for | One VM, fastest setup | Your own compose file / CI-managed stack | Production, multiple replicas |
| Postgres + Redis | Bundled containers | Bundled or yours | Managed (RDS, Cloud SQL, Upstash, …) |
| Media backend | `inprocess` (add e2b with an override) | Your choice | `e2b` recommended |
| Updates | `ambientctl update` | `docker compose pull && up -d` | Your deploy pipeline |

All three run the same published images:
`ghcr.io/ambient-intelligence-hq/ambient-engine` and
`ghcr.io/ambient-intelligence-hq/ambient-studio` (linux/amd64 + arm64, tagged
`latest`, `main`, `sha-<commit>` and release versions).

---

## Recommended: run media in an e2b sandbox

For anything beyond a personal install, set `SANDBOX_BACKEND=e2b`.

- **Isolation.** The agent has an optional shell tool (`ENABLE_BASH_TOOL`, off by
  default) and runs ffmpeg on untrusted video files. With `inprocess`, both run **inside
  the engine container**, with the engine's privileges and access to its
  environment: your LLM key, database URL and S3 credentials. With `e2b`, they
  run in a separate, disposable microVM per session, which only receives S3
  credentials and never an LLM key.
- **Capacity.** Clip cutting, tiling and YouTube downloads move off your server.
  The engine stays a light API process, so a small VM serves many sessions.
- **Speed on long videos.** Ingest pre-cuts each video into clip tiles in S3,
  and the sandbox streams sources with range reads instead of downloading them.
- **Horizontal scale.** Videos live in S3 rather than on one host's disk, so any
  engine replica can serve any session.

What it takes:

1. **An e2b account** and API key: [e2b.dev](https://e2b.dev).
2. **An S3-compatible bucket** the sandbox can reach (see
   [Object storage](#object-storage-s3)).
3. **The media sandbox template, built in your e2b team** (one-off, and again
   after upgrading Ambient if the template changed):
   ```bash
   git clone https://github.com/ambient-intelligence-hq/ambient && cd ambient
   uv sync --extra e2b
   export E2B_API_KEY=e2b_...
   cd ambient/sandboxes/e2b/templates/video-analysis-v1
   uv run python build_prod.py        # builds "video-analysis-v1" (8 vCPU, 8 GB)
   ```
4. **An engine image with the e2b SDK.** It's included from the images built
   after this guide was added. Older images fail on `SANDBOX_BACKEND=e2b`: pull
   a newer tag, or build from source.
5. **Engine settings:**
   ```dotenv
   SANDBOX_BACKEND=e2b
   E2B_API_KEY=e2b_...
   E2B_TEMPLATE=video-analysis-v1
   # plus the S3_* / AWS_* settings below
   ```

Each Agent-mode session gets one sandbox, booted when the session starts
(Fast mode doesn't need one). A sandbox shuts
itself down after `SANDBOX_WALL_SECONDS` (default 1800) without activity, so
idle sessions stop costing money. Ingest (descriptions, YouTube imports) uses
short-lived sandboxes of its own. Set a spend limit in the e2b dashboard.

> **Caution:** if you keep `inprocess` on a shared install, leave the shell tool
> off (`ENABLE_BASH_TOOL=false`, the default).

---

## Option A — the install script

One VM, everything in Docker, managed with `ambientctl`.

### 1. Prepare the server

- Linux (Ubuntu 22.04+ / Debian 12+). With `inprocess`, start at 2 vCPU / 4 GB
  RAM and scale CPU with usage (ffmpeg). With `e2b`, 1 vCPU / 2 GB is plenty.
  Leave disk space for videos unless they go to S3.
- Docker Engine with the compose plugin:
  ```bash
  curl -fsSL https://get.docker.com | sh
  sudo usermod -aG docker $USER    # then log out and back in
  sudo systemctl enable docker     # start on boot
  ```
- A DNS name (e.g. `ambient.example.com`) pointing at the server, ports 80/443
  open.

### 2. Install

Non-interactive, ports bound to localhost so only the reverse proxy can reach
them:

```bash
curl -fsSL https://raw.githubusercontent.com/ambient-intelligence-hq/ambient/main/install/install.sh \
  | AMBIENT_LLM_KEY=sk-or-... \
    AMBIENT_MODEL=google/gemini-3.1-pro-preview \
    AMBIENT_VIDEO_MODEL=google/gemini-3.8-flash \
    bash -s -- --yes --no-open --version <tag>
```

`--version` pins the image tag, so `ambientctl update` only picks up fixes for
that tag. Use `AMBIENT_LLM_BASE_URL` for a non-OpenRouter endpoint. Everything
lands in `~/.ambient/` (`docker-compose.yml`, `.env`, `bin/ambientctl`).

`--yes` skips the browser sign-in and the sample clips. Search embeddings use
the same endpoint and key as the LLM with `google/gemini-embedding-2`; with
another endpoint, set `EMBEDDING_BASE_URL`, `EMBEDDING_API_KEY` and
`EMBEDDING_MODEL` in `~/.ambient/.env`. An install made before the installer
set these keeps its own embedding settings on a re-run (its videos are embedded
with that model); `AMBIENT_EMBEDDINGS=llm` switches it, after which earlier
videos need indexing again. Videos, dataset downloads and built tables all live
on the `videos` volume (`/data`), so updates keep them.

With `AMBIENT_BIND=0.0.0.0` an agent's token sees public collections only. Set
`MCP_ADMIN_SEES_PRIVATE=1` in `.env` to let admins' tokens see private ones too
(the default where only this machine reaches the install).

### 3. Add e2b + S3 (recommended)

The installer's `docker-compose.yml` is regenerated on every re-run, so put your
changes in `~/.ambient/docker-compose.override.yml`. Docker Compose (and
`ambientctl`) merges it automatically:

```yaml
# ~/.ambient/docker-compose.override.yml
services:
  engine:
    environment:
      SANDBOX_BACKEND: e2b
      E2B_API_KEY: ${E2B_API_KEY}
      E2B_TEMPLATE: video-analysis-v1
      S3_ENDPOINT: ${S3_ENDPOINT}
      S3_BUCKET: ${S3_BUCKET}
      AWS_ACCESS_KEY_ID: ${AWS_ACCESS_KEY_ID}
      AWS_SECRET_ACCESS_KEY: ${AWS_SECRET_ACCESS_KEY}
```

Put the values in `~/.ambient/.env`; `ambientctl config set` keeps the file
private and applies the change:

```bash
ambientctl config set E2B_API_KEY e2b_...
ambientctl config set S3_ENDPOINT https://<account>.r2.cloudflarestorage.com
ambientctl config set S3_BUCKET ambient-videos
ambientctl config set AWS_ACCESS_KEY_ID ...
ambientctl config set AWS_SECRET_ACCESS_KEY ...
```

Check the engine picked it up: `ambientctl logs engine` should show sessions
booting e2b sandboxes when you start a chat.

### 4. Reverse proxy

See [Reverse proxy and access control](#reverse-proxy-and-access-control).

---

## Option B — Docker Compose

Use this when you manage the stack yourself (your own compose file, GitOps, a
PaaS that takes compose). A production-shaped starting point, with e2b + S3 and
the bundled Postgres/Redis:

```yaml
# docker-compose.yml
services:
  postgres:
    image: postgres:16-alpine
    restart: unless-stopped
    command:
      - postgres
      - -c
      - max_wal_size=256MB
      - -c
      - min_wal_size=64MB
      - -c
      - wal_compression=on
    environment:
      POSTGRES_USER: ambient
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
      POSTGRES_DB: ambient
    volumes: [postgres:/var/lib/postgresql/data]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ambient -d ambient"]
      interval: 5s
      retries: 30

  redis:
    image: redis:7-alpine
    restart: unless-stopped
    command: ["redis-server", "--appendonly", "yes"]
    volumes: [redis:/data]
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 5s
      retries: 30

  engine:
    image: ghcr.io/ambient-intelligence-hq/ambient-engine:${AMBIENT_VERSION:-latest}
    restart: unless-stopped
    depends_on:
      postgres: { condition: service_healthy }
      redis: { condition: service_healthy }
    env_file: .env          # LLM_*, AGENT_MODEL, LLM_MODEL, E2B_*, S3_*, AWS_*
    environment:
      DATABASE_URL: postgresql://ambient:${POSTGRES_PASSWORD}@postgres:5432/ambient
      REDIS_URL: redis://redis:6379/0
      API_KEY: ${ENGINE_API_KEY}
      SANDBOX_BACKEND: e2b
      SERVER_WORKERS: "2"
    volumes: [videos:/data]
    ports: ["127.0.0.1:8080:8080"]
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/v1/healthz', timeout=3)"]
      interval: 10s
      start_period: 60s
      retries: 12

  studio:
    image: ghcr.io/ambient-intelligence-hq/ambient-studio:${AMBIENT_VERSION:-latest}
    restart: unless-stopped
    depends_on:
      engine: { condition: service_healthy }
    environment:
      POSTGRES_URL: postgresql://ambient:${POSTGRES_PASSWORD}@postgres:5432/ambient_studio
      AUTH_SECRET: ${AUTH_SECRET}
      ENGINE_URL: http://engine:8080
      ENGINE_API_KEY: ${ENGINE_API_KEY}
    ports: ["127.0.0.1:3000:3000"]

volumes:
  postgres:
  redis:
  videos:
```

```dotenv
# .env  (chmod 600)
AMBIENT_VERSION=<tag>
POSTGRES_PASSWORD=<openssl rand -hex 32>
ENGINE_API_KEY=<openssl rand -hex 32>
AUTH_SECRET=<openssl rand -hex 32>

LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_API_KEY=sk-or-...
AGENT_MODEL=google/gemini-3.1-pro-preview   # plans + answers
LLM_MODEL=google/gemini-3.8-flash           # watches clips (must accept video)

E2B_API_KEY=e2b_...
E2B_TEMPLATE=video-analysis-v1
S3_ENDPOINT=https://<account>.r2.cloudflarestorage.com
S3_BUCKET=ambient-videos
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...
```

```bash
docker compose up -d --wait
```

The Studio creates its database (`ambient_studio`) and runs its migrations on
every start; the engine creates its tables on start.

**Building from source** instead of pulling images: replace `image:` with
`build: .` for the engine and `build: ambient/studio/console` for the Studio.

---

## Option C — external Postgres, Redis and S3

Point the engine and Studio at managed services and drop the bundled
containers. The engine and Studio are then stateless; run as many replicas as
you need behind a load balancer.

### Postgres

```dotenv
# engine
DATABASE_URL=postgresql://ambient:<password>@db.example.com:5432/ambient?sslmode=require
# studio
POSTGRES_URL=postgresql://ambient:<password>@db.example.com:5432/ambient_studio?sslmode=require
```

- Use two databases, `ambient` (engine) and `ambient_studio` (Studio), on one
  server or two.
- The engine creates its tables and indexes on startup (`CREATE … IF NOT
  EXISTS`); give its user DDL rights on its database.
- The Studio creates its database if it's missing, then migrates. If your user
  can't `CREATE DATABASE`, create `ambient_studio` yourself first.
- Size connections for `replicas × SERVER_WORKERS × 10` on the engine side (each
  worker holds a pool of up to 10).

### Redis

```dotenv
REDIS_URL=rediss://default:<password>@redis.example.com:6379/0   # rediss:// = TLS
```

- Needs **Streams** (`XADD`, `XREADGROUP`) and **Pub/Sub**. Most managed Redis
  offerings qualify; cluster mode isn't required. Use a single primary endpoint.
- Turn on persistence (AOF) so queued video-ingest jobs survive a restart.
  Leases and pub/sub are transient.
- All engine replicas must share the same Redis — it's what lets any replica
  stream any session.

### Object storage (S3)

```dotenv
S3_ENDPOINT=https://<account>.r2.cloudflarestorage.com   # R2, MinIO, or AWS
S3_BUCKET=ambient-videos
S3_VIDEO_BASE_KEY=videos
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...
```

- Any S3-compatible store with SigV4. Cloudflare R2 is the tested path (no
  egress fees, which matters for video). For AWS S3, use the regional endpoint
  (`https://s3.<region>.amazonaws.com`) and set `AWS_DEFAULT_REGION`.
- Layout: `videos/<video_id>.mp4` (sources), `thumbs/<video_id>/…` (posters
  and thumbnails), `<video_id>/tiles/…` (pre-cut
  clips), `artifacts/<video_id>/…` (files the agent exports, shared as presigned
  links valid for `ARTIFACT_URL_TTL_SECONDS`, default 7 days),
  `session-media/<session_id>/…` (clips and frames kept for resuming sessions).
- The key needs `s3:GetObject`, `s3:PutObject` and `s3:ListBucket` on the
  bucket. Keep the bucket private — everything is served through the engine or
  presigned URLs.
- **Playback.** When a video's source is in the bucket, browsers fetch it from
  the bucket, not through the Studio or engine: `GET /v1/files/{id}/url`
  returns a signed URL good for `MEDIA_URL_TTL_SECONDS`, and the Studio sends
  the player there. Uploads and imports are both copied to the bucket
  (`IMPORT_STORE_SOURCES=false` leaves imports on the engine's disk). A video
  that is only on the engine's disk still plays, streamed through the Studio.
- **Public collections without signing.** Set `MEDIA_PUBLIC_BASE` to the base
  URL of a public bucket or CDN over the same keys
  (`<base>/videos/<video_id>.mp4`). Videos in public collections are then
  served from it with plain, cacheable URLs; private collections keep signed
  URLs. Anything reachable under that base can be fetched by whoever knows its
  key, so point it only at storage you are willing to expose that way.
- **Posters and thumbnails.** Indexing writes one poster per video and one
  thumbnail per segment (`thumbs/<video_id>/…` in the bucket, or
  `VIDEO_FOLDER/.thumbs/` without one). `GET /v1/files/{id}/thumbnail?t=`
  serves them, and search results say which one belongs to each moment
  (`thumbnail_url`), so a results page loads small images and no video. A
  video indexed before this gets its images the first time they are asked for.
- The engine no longer reads its key from the URL (`?api_key=`): send
  `x-api-key` or `Authorization: Bearer`.
- With `inprocess`, S3 is optional: videos are always kept in the engine's
  `/data` volume and copied to S3 when it's configured. Without S3, keep a
  single engine host so every worker sees the same volume.

### Engine replicas

- `SERVER_WORKERS` runs several processes in one container; replicas run
  several containers. Both coordinate through Postgres + Redis.
- With `inprocess`, replicas need S3 (or a shared `/data` volume) so each can
  read every video and every session's saved media. With `e2b` they're fully
  interchangeable.
- The load balancer needs no sticky sessions, but must allow long-lived
  streaming responses (see the nginx settings below).

---

## Reverse proxy and access control

> **Control access to the Studio.** By default, sign-in is off: every visitor
> gets a guest session, and every question spends your LLM credits. Don't expose
> it to the internet without closed mode (below), proxy auth, SSO, a VPN or a
> private network such as Tailscale.

**Closed mode** requires sign-in and turns off guests and public sign-ups:

```dotenv
STUDIO_ACCESS=closed
STUDIO_ADMIN_EMAIL=admin@example.com
STUDIO_ADMIN_PASSWORD=<at least 12 characters, e.g. openssl rand -hex 24>
```

The Studio creates or updates this account on every start, so changing the
password and restarting rotates it. With the install script, add these to the
`studio` service in `~/.ambient/docker-compose.override.yml`. Everyone signed in
shares the same engine and video library, and login attempts aren't rate limited,
so use a long random password.

**GitHub mode** signs people in with GitHub only (no guests, no passwords) and
gives them one of two roles:

```dotenv
STUDIO_ACCESS=github
AUTH_GITHUB_ID=<OAuth app client ID>
AUTH_GITHUB_SECRET=<OAuth app client secret>
STUDIO_ADMIN_GITHUB_LOGINS=alice,bob
# Optional: only these logins (and the admins) may sign in.
STUDIO_GITHUB_ALLOWLIST=carol,dave
```

Create the OAuth app under GitHub → Settings → Developer settings → OAuth Apps,
with the callback URL `https://<your studio>/api/auth/callback/github`.

| Role | Who | Can |
|---|---|---|
| Member | Anyone who signs in (or only the allow-list, when set) | Browse collections and videos, search, ask the agent |
| Admin | Logins in `STUDIO_ADMIN_GITHUB_LOGINS` | Everything a member can, plus upload and import videos, create, index and delete collections, pick the agent, change settings |

A member sees public collections only. An admin makes a collection public on
its About tab; until then a member's library is empty.

Set `STUDIO_PUBLIC_BROWSE=1` to also let **visitors**, people who are not
signed in, open the library, public collections and search, and play their
videos. No account is created for them. Asking the agent sends them to sign in
and brings them back to the page they asked from. Their searches are limited per
address (see Quotas below).

**Quotas.** On a GitHub install, members and visitors are limited by default;
admins never are. Each limit is an environment variable, and `0` turns it off:

| Variable | Default | Counts |
|---|---|---|
| `QUOTA_FAST_PER_DAY` | 10 | Questions about one video in Fast mode, per account per UTC day |
| `QUOTA_DEEP_PER_WEEK` | 2 | Questions about one video in Agent mode, per account per week (from Monday, UTC) |
| `QUOTA_COLLECTION_PER_DAY` | 2 | Questions about a collection or several videos, per account per UTC day |
| `QUOTA_SEARCH_PER_MINUTE` | 30 | Searches, per account, or per client address for visitors |

A question counts against one of the first three only. Past a limit the Studio
answers `429` with a `Retry-After` header and says which limit ran out and when
it resets; the chat shows members what they have left. Visitors are counted by
address, read from the header named in `QUOTA_IP_HEADER` (default
`x-forwarded-for`; behind Cloudflare set `cf-connecting-ip`). In a list of
addresses the last one is used, since that is the one your proxy added and the
rest are the caller's own claim; with more than one proxy in front, set
`QUOTA_TRUSTED_PROXIES` to how many. If the header is missing, all visitors
share one count. Counts live in the Studio's database.

Roles are read from the environment on every request, so changing the admin
list takes effect on restart, with no new sign-in. In open and closed mode every
signed-in user is an admin, as before.

[Caddy](https://caddyserver.com/docs/install) handles TLS automatically.
`/etc/caddy/Caddyfile`:

```caddyfile
ambient.example.com {
    # Generate the hash with: caddy hash-password
    basic_auth {
        admin $2a$14$REPLACE_WITH_HASH
    }
    reverse_proxy 127.0.0.1:3000
}

# Optional: the API for the Anthropic SDK (protected by ENGINE_API_KEY).
api.ambient.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

Then `sudo systemctl reload caddy`.

With **nginx**, answers stream over long-lived connections (agent runs can take
many minutes) and uploads are large:

```nginx
proxy_buffering off;
proxy_read_timeout 3600s;
client_max_body_size 4g;
```

For SSO, put an identity-aware proxy in front instead of basic auth
(oauth2-proxy, Cloudflare Access, Tailscale Serve, …).

To serve the Studio under a sub-path (e.g. `/studio`), build it with
`NEXT_PUBLIC_BASE_PATH=/studio`.

---

## Operations

- **Health:** `GET /v1/healthz` on the engine says the process is up (use it
  for restarts). `GET /v1/readyz` also checks Postgres, Redis and the search
  index, and answers `503` naming the part that failed (use it to decide
  whether to send traffic). `GET /ping` on the Studio.
- **Idle chats:** a chat with no activity for `SESSION_IDLE_TTL_SECONDS` has
  its sandbox stopped and leaves the engine's memory. The chat itself is kept:
  the next message starts a fresh sandbox and carries on. Stuck description
  and indexing jobs are picked up again by a background sweep.
- **Logs:** `ambientctl logs engine` (Option A) or `docker compose logs -f engine`.
- **Changing models or keys:** update the settings and restart the engine. On
  start, the engine re-syncs its built-in agents from `AGENT_MODEL` / `LLM_MODEL`,
  so new chats use the new models. Existing chats keep the model they started
  with.
- **Who asked what:** every search and every question leaves one row in the
  `usage_events` table of the engine's database: time, user, source (`studio`,
  `mcp` or `api`), collection, mode, the query, how many results, how long it
  took, tokens, cost and how it ended. Three views summarise it:

  ```sql
  SELECT * FROM usage_top_collections LIMIT 20;
  SELECT * FROM usage_top_queries LIMIT 50;
  SELECT * FROM usage_zero_result_searches LIMIT 50;
  ```

  The Studio sends the signed-in user's id; signed-out visitors are logged
  without one. Your own API clients can send `X-Ambient-User` and
  `X-Ambient-Source`. Set `USAGE_LOG_QUERIES=false` to keep the rows without
  the query text, or `USAGE_LOG=false` to keep nothing. Rows are never deleted
  by the engine; prune them yourself if you need a retention period.
  Tool calls agents make through the Studio's MCP endpoint are rows in the same
  table (`mode = 'tool'`), and `usage_mcp_sessions` lists one row per agent
  session; see [mcp.md](mcp.md).
- **Spend:** set `DAILY_SPEND_CAP_USD` to cap what questions may cost in a day.
  The engine adds up the cost of the model calls made by questions and by
  search reranking since midnight UTC. At the cap it refuses new questions
  (`429 daily_spend_cap_reached`) until the next UTC day; browsing and search
  keep working, without the rerank step. Import costs are not counted.
- **Pause:** to stop new questions and imports at once, for everyone:
  ```bash
  curl -X POST $ENGINE/v1/admin/pause -H "x-api-key: $API_KEY" \
    -H 'content-type: application/json' -d '{"reason": "maintenance"}'
  curl -X POST $ENGINE/v1/admin/resume -H "x-api-key: $API_KEY"
  curl $ENGINE/v1/admin/status -H "x-api-key: $API_KEY"   # paused? spent today?
  ```
  Answers already in progress finish. Studio admins have the same switch and
  today's spend under Settings, Spend; everyone else sees a note above the
  chat box while questions are refused. These routes need the full key.
- **Upgrades:** pull the new tag and restart (`ambientctl update`, or re-run
  the installer with a new `--version`). The Studio migrates its database and
  the engine creates any new tables on start. If you use e2b, rebuild the
  template when `ambient/sandboxes/e2b/templates/` changed in the release.
- **Backups:** Postgres holds everything except videos and session media:
  ```bash
  docker compose exec -T postgres pg_dumpall -U ambient > ambient-$(date +%F).sql
  ```
  Videos and session media live in the `videos` volume (`/data`) and, when
  configured, in S3. A session restored without its media loads with notes where
  the media was. With the installer, back up `~/.ambient/.env` too: the restored
  database needs its `POSTGRES_PASSWORD`.
- **Disk use:** with `inprocess`, the agent's clips and frames are kept as files so
  a resumed session has the same media: under `SESSION_MEDIA_FOLDER`, or in S3 when
  it's configured. Nothing removes them automatically, so watch free space on that
  volume. Keep Postgres on at least a few GB too. The bundled Postgres sets
  `max_wal_size=256MB`, `min_wal_size=64MB` and `wal_compression=on` so write-ahead
  logs don't fill a small disk. For an external Postgres on a small disk, set the
  same values.
- **Costs:** LLM usage dominates. Every session reports token usage and cost
  (the Studio's "Usage & cost" line). With e2b, sandboxes stop after
  `SANDBOX_WALL_SECONDS` idle.

---

## Configuration reference

Engine settings are read from the environment (or a `.env` file), case-insensitive.

| Setting | Default | Purpose |
|---|---|---|
| `LLM_BASE_URL`, `LLM_API_KEY` | — | OpenAI-compatible endpoint + key |
| `AGENT_MODEL` | `google/gemini-3.1-pro-preview` | Model that plans and answers (Agent mode) |
| `LLM_MODEL` | `qwen/qwen3.5-27b` | Video model: watches clips; Fast mode; descriptions |
| `AGENT_BASE_URL`, `AGENT_API_KEY` | = `LLM_*` | Separate endpoint for the agent model |
| `API_KEY` | `dev-token` | Engine API key (the installer calls it `ENGINE_API_KEY`). **Change it**: the server refuses to start on a public address with the default. |
| `API_KEY_READ` | — | Optional second key limited to public collections: read, search and run sessions over them, no changes. Must differ from `API_KEY` |
| `MEMBER_KEY_SECRET` | — | Secret shared with Studio for members' keys: a request for a user carries their id and `HMAC-SHA256(secret, id)` as its key, and is held to that user's jobs and sessions and to public data. At least 32 characters, different from the other keys. Unset: no member requests. See `docs/jobs.md` |
| `MEMBER_SESSIONS_NEED_RELAY` | `false` | Whether a member's own sessions (questions about a video, chat) must run on their relay, on their key. Off: they run on the server's key under the daily cap, still kept apart per member. Turn on once members can run a relay. Members' jobs always use their relay |
| `ALLOW_DEFAULT_API_KEY` | off | `1` lets the engine (and a production Studio) start with the default key. Private development stacks only; the bundled `docker-compose.yml` sets it |
| `MAX_TURNS_PER_RUN`, `MAX_TOOL_CALLS_PER_RUN`, `MAX_INPUT_TOKENS_PER_RUN`, `MAX_SECONDS_PER_RUN` | `120`, `60`, `0`, `0` | Caps for one question; `0` is no cap. At a cap the agent stops using tools and answers from what it has. A session can set its own in `metadata` |
| `PUBLIC_MAX_TURNS_PER_RUN`, `PUBLIC_MAX_TOOL_CALLS_PER_RUN`, `PUBLIC_MAX_INPUT_TOKENS_PER_RUN`, `PUBLIC_MAX_SECONDS_PER_RUN` | `30`, `25`, `1500000`, `300` | Ceiling on those caps for questions asked in the public scope (members and the read key). `metadata` can lower them, not raise them |
| `MAX_UPLOAD_MB` | `4096` | Largest upload accepted (`413` past it). `0` is no cap. Keep your reverse proxy's body limit at or above it |
| `IMPORT_ALLOWED_SCHEMES` | `file,s3,r2,gs,hf,lerobot` | Where imports may read from. Drop `file` on a shared server so imports can't read the server's disk (a bare path and `lerobot://` are local, so they need `file`) |
| `IMPORT_LOCAL_ROOTS` | — | Folders local imports are confined to, comma-separated. Unset: any path the engine can read |
| `CORS_ALLOWED_ORIGINS` | — | Browser origins allowed to call the engine cross-origin, comma-separated. Unset: none. Not needed for the Studio, which calls the engine from its server |
| `AGENT_BASE_URL_ALLOWLIST` | — | Hosts an agent definition's own endpoint (`base_url`) may point at, comma-separated: `api.openai.com, llm.internal:8000, *.modal.run`. Unset allows only the hosts of `LLM_BASE_URL` and `AGENT_BASE_URL`; `*` allows any |
| `MAX_CONCURRENT_RUNS` | `0` (no limit) | Questions being answered at once on the whole server, across workers and replicas. Past it a new question gets `429 busy` |
| `MAX_RUNS_PER_USER` | `1` | Questions being answered at once for one user. Applies to sessions created with `metadata.user_id`, which the Studio sends for everyone but admins. `0` turns it off |
| `MAX_CONCURRENT_MEDIA_JOBS` | `16` | ffmpeg jobs one worker process runs at once; the rest wait. `0` is no limit |
| `FFMPEG_THREADS` | `2` | Threads each ffmpeg job may use for decoding, filtering and encoding. `0` leaves ffmpeg's default of one per CPU the host shows, which in a container can be far more than the container may start |
| `DAILY_SPEND_CAP_USD` | `0` (no cap) | Daily budget for model calls made by questions and search reranking. At the cap new questions are refused until the next UTC day |
| `DATABASE_URL` | local Postgres | Engine database |
| `REDIS_URL` | local Redis | Leases, streaming fan-out, ingest queue |
| `SERVER_WORKERS` | `1` | Worker processes per container |
| `SANDBOX_BACKEND` | `inprocess` | `inprocess` (ffmpeg in the engine) or `e2b` |
| `E2B_API_KEY`, `E2B_TEMPLATE` | —, `video-analysis-v1` | e2b backend |
| `SANDBOX_WALL_SECONDS` | `1800` | Idle timeout for a session's e2b sandbox |
| `MEDIA_PUBLIC_BASE` | unset | Base URL of a public bucket or CDN; videos in public collections are served from it |
| `MEDIA_URL_TTL_SECONDS` | `3600` | How long a signed video URL stays valid |
| `IMPORT_STORE_SOURCES` | `true` | Copy imported videos to the bucket when one is configured |
| `TABLES_FOLDER` | `~/.local/share/ambient/tables` | Where each collection's tables file (DuckDB) is kept. With a bucket configured it is also stored there under `tables/`, and fetched by any worker that lacks it |
| `TABLES_MAX_FRAMES_MB` | `512` | A dataset's per-frame files larger than this are left out of the tables |
| `TABLES_MAX_ROWS` | `500` | Rows one tables query may return |
| `TABLES_QUERY_TIMEOUT_S` | `5` | A tables query running longer is stopped |
| `TABLES_QUERY_MEMORY_MB` | `256` | Memory one tables query may use |
| `INDEX_THUMBNAILS` | `true` | Write a poster and per-segment thumbnails when indexing |
| `THUMBNAIL_MAX_DIM` | `480` | Longest side of those images, in pixels |
| `THUMBNAIL_MAX_PER_VIDEO` | `400` | Most thumbnails written per video at index time (the rest are made when asked for) |
| `USAGE_LOG` | `true` | Keep one row per search and question in `usage_events` |
| `USAGE_LOG_QUERIES` | `true` | Store the query text in those rows |
| `SESSION_IDLE_TTL_SECONDS` | `1800` | Stop a chat's sandbox and drop it from memory after this long without activity. `0` turns it off |
| `SESSION_HARD_TTL_SECONDS` | `86400` | Stop a chat's sandbox this long after the chat was created, even if active (never mid-answer). `0` turns it off |
| `SESSION_REAP_SECONDS` | `60` | How often the engine looks for idle chats |
| `ENABLE_BASH_TOOL` | `false` | Agent shell tool. Leave off on shared `inprocess` installs |
| `S3_ENDPOINT`, `S3_BUCKET`, `S3_VIDEO_BASE_KEY` | —, —, `videos` | Object storage |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | — | Object storage credentials |
| `VIDEO_FOLDER` | `/data/videos` (image) | Local video storage |
| `SESSION_MEDIA_FOLDER` | `/data/session-media` (image) | Clips and frames kept for resuming sessions, when S3 isn't configured |
| `YOUTUBE_IMPORT_ENABLED` | `true` | YouTube URL imports |
| `YOUTUBE_MAX_DURATION_SECONDS` | `10800` | Longest YouTube video accepted (3 h) |

Studio settings:

| Setting | Purpose |
|---|---|
| `POSTGRES_URL` | Studio database (created on first start) |
| `AUTH_SECRET` | Session encryption (`openssl rand -base64 32`) |
| `ENGINE_URL`, `ENGINE_API_KEY` | How the Studio reaches the engine (server-side only) |
| `ENGINE_API_KEY_READ` | The engine's `API_KEY_READ`. When set, calls made for signed-out visitors use it instead of `ENGINE_API_KEY` (and for members while `MEMBER_KEY_SECRET` is unset) |
| `MEMBER_KEY_SECRET` | The engine's `MEMBER_KEY_SECRET`, the same value. When set, every call made for a signed-in member (the website, chat and the MCP) carries that member's own key, so their sessions and jobs are theirs and only public data is reachable; the full key is used for admins only. Set it on the engine first: an engine without it refuses member keys |
| `STUDIO_ACCESS` | `closed` requires sign-in, with no guests or public sign-ups. `github` signs in with GitHub only, with member and admin roles. Unset = guest sessions |
| `AUTH_GITHUB_ID`, `AUTH_GITHUB_SECRET` | GitHub OAuth app (GitHub mode) |
| `STUDIO_ADMIN_GITHUB_LOGINS` | Comma-separated GitHub logins that are admins (GitHub mode) |
| `STUDIO_PUBLIC_BROWSE` | `1` lets signed-out visitors browse and search public collections (GitHub mode) |
| `STUDIO_PUBLIC_URL` | The Studio's public address, e.g. `https://studio.example.com`. With `STUDIO_PUBLIC_BROWSE=1` it turns on `/sitemap.xml` and lets search engines index the library, search and public collection pages. Unset (falls back to `AUTH_URL`): `robots.txt` keeps crawlers out |
| `STUDIO_OPERATOR_NAME` | Who runs this Studio, as `/terms` and `/privacy` name them. Unset: "the operator of this site" |
| `STUDIO_CONTACT_EMAIL` | The address `/terms`, `/privacy` and `/attributions` give for takedown requests, abuse reports and privacy requests. Unset: the pages say no address has been set |
| `STUDIO_LEGAL_PAGES` | `1` shows the Terms · Privacy · Attributions links in the sidebar and on the sign-in page, `0` hides them. Unset: shown when `STUDIO_ACCESS=github`. The three pages themselves are always readable without signing in. Their wording is a starting draft: have it reviewed before relying on it |
| `MCP_CALLS_PER_MINUTE`, `MCP_CALLS_PER_DAY`, `MCP_FRAMES_PER_CALL`, `MCP_FRAMES_PER_DAY` | Per-token limits on the MCP endpoint (`/api/mcp`): 60, 2000, 8 and 400 by default, 0 for none. `MCP_ADMIN_SEES_PRIVATE=1` lets an admin's token see private collections. `MCP_RESULT_PAGES_PER_USER` (100) is how many results pages one person's agents may keep. See [mcp.md](mcp.md) |
| `STUDIO_GITHUB_ALLOWLIST` | Optional comma-separated logins allowed to sign in. Unset = any GitHub account |
| `STUDIO_ADMIN_EMAIL`, `STUDIO_ADMIN_PASSWORD` | Account created or updated on every start (password: 12+ characters) |
| `STUDIO_MAX_MESSAGES_PER_HOUR` | Optional per-user message quota |
| `NEXT_PUBLIC_BASE_PATH` | Serve under a sub-path (build-time) |
