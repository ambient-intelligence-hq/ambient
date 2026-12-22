#!/usr/bin/env bash
#
# Ambient installer — a video-understanding agent (engine + Studio) on Docker.
#
#   curl -fsSL https://goambient.ai/install.sh | bash
#
# Needs only Docker (Docker Desktop on macOS/Windows, Docker Engine + the compose
# plugin on Linux). It asks nothing: it writes ~/.ambient/{docker-compose.yml,
# .env,bin/ambientctl}, pulls the images, opens OpenRouter in your browser to
# connect a key (one key runs the agent, captions and search), starts the stack,
# indexes a three-clip sample (first install only), and opens the Studio. It
# ends with the one command that connects Claude Code.
#
# Re-running it is safe: it keeps your generated secrets and settings, refreshes
# docker-compose.yml + ambientctl, pulls newer images, and restarts.
#
# Non-interactive:
#   curl -fsSL https://goambient.ai/install.sh | AMBIENT_LLM_KEY=sk-or-... bash -s -- --yes
#
# Options:
#   -y, --yes          accept defaults; don't prompt or open anything (key from
#                      AMBIENT_LLM_KEY; no sample unless asked)
#   --dir DIR          install directory (default: ~/.ambient)
#   --version TAG      image tag (default: latest)
#   --no-start         write the config only; don't pull or start anything
#   --no-open          don't open the browser at the end
#   --no-sample        don't index the sample clips
#   -h, --help         show this help
#
# Environment (all optional):
#   AMBIENT_LLM_KEY        LLM API key; without one (OpenRouter only) the browser
#                          sign-in makes one, else you are asked to paste one
#   AMBIENT_KEY_LIMIT_USD  spending limit suggested for that new key (default 5)
#   AMBIENT_LLM_BASE_URL   OpenAI-compatible base URL (default: OpenRouter)
#   AMBIENT_MODEL          model for planning, answering and watching clips
#                          (must accept video; default below)
#   AMBIENT_VIDEO_MODEL    separate model for watching clips (default: AMBIENT_MODEL)
#   AMBIENT_SAMPLE=0       same as --no-sample; AMBIENT_SAMPLE=1 indexes it even with
#                          --yes, or when re-running on an existing install
#   AMBIENT_EMBEDDINGS=llm on an install from before the installer set up search
#                          embeddings: switch them to the LLM endpoint and key
#                          (videos indexed before need indexing again)
#   AMBIENT_BIND           address the ports bind to (default: 127.0.0.1 — this
#                          machine only; use 0.0.0.0 on a server behind a proxy)
#   AMBIENT_STUDIO_PORT    Studio port (default: 3000)
#   AMBIENT_ENGINE_PORT    engine/API port (default: 8080)
#   AMBIENT_PROJECT        docker compose project name (default: ambient)
#   AMBIENT_ENGINE_IMAGE / AMBIENT_STUDIO_IMAGE   image repos (without tag)
#   AMBIENT_SKIP_PULL=1    use images already present locally

set -euo pipefail

# Everything runs inside main(), called on the last line — so a download that is
# cut off halfway through `curl | bash` never executes a partial script.

DEFAULT_BASE_URL="https://openrouter.ai/api/v1"
DEFAULT_MODEL="qwen/qwen3.8-27b"
DEFAULT_ENGINE_IMAGE="ghcr.io/ambient-intelligence-hq/ambient-engine"
DEFAULT_STUDIO_IMAGE="ghcr.io/ambient-intelligence-hq/ambient-studio"

# ---------------------------------------------------------------- output ----
if [ -t 1 ]; then
  BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; GREEN=$'\033[32m'; YELLOW=$'\033[33m'; RESET=$'\033[0m'
else
  BOLD=""; DIM=""; RED=""; GREEN=""; YELLOW=""; RESET=""
fi
say()  { printf '%s\n' "$*"; }
step() { printf '\n%s==>%s %s%s%s\n' "$GREEN" "$RESET" "$BOLD" "$*" "$RESET"; }
ok()   { printf '  %s✓%s %s\n' "$GREEN" "$RESET" "$*"; }
warn() { printf '  %s!%s %s\n' "$YELLOW" "$RESET" "$*" >&2; }
die()  { printf '\n%serror:%s %s\n' "$RED" "$RESET" "$*" >&2; exit 1; }

usage() {
  if [ -f "$0" ]; then
    sed -n '2,/^set -euo/p' "$0" | sed -e '/^set -euo/d' -e 's/^# \{0,1\}//'
  else  # piped (`curl | bash -s -- --help`): no file to read the header from
    say "usage: install.sh [--yes] [--dir DIR] [--version TAG] [--no-start] [--no-open]"
    say "                  [--no-sample]"
    say "env:   AMBIENT_LLM_KEY AMBIENT_KEY_LIMIT_USD AMBIENT_LLM_BASE_URL AMBIENT_MODEL"
    say "       AMBIENT_VIDEO_MODEL AMBIENT_SAMPLE AMBIENT_EMBEDDINGS"
    say "       AMBIENT_BIND AMBIENT_STUDIO_PORT AMBIENT_ENGINE_PORT AMBIENT_PROJECT"
  fi
}

# ----------------------------------------------------------------- input ----
HAVE_TTY=0
if (exec </dev/tty) 2>/dev/null; then HAVE_TTY=1; fi

# ask VAR "Question" "default"  — reads from the terminal (stdin is the script)
ask() {
  local __var="$1" __prompt="$2" __default="${3:-}" __reply=""
  if [ "$HAVE_TTY" = 1 ]; then
    if [ -n "$__default" ]; then
      printf '  %s %s[%s]%s: ' "$__prompt" "$DIM" "$__default" "$RESET" >/dev/tty
    else
      printf '  %s: ' "$__prompt" >/dev/tty
    fi
    IFS= read -r __reply </dev/tty || true
  fi
  printf -v "$__var" '%s' "${__reply:-$__default}"
}

# ask_secret VAR "Question"  — hidden input; empty = skip
ask_secret() {
  local __var="$1" __prompt="$2" __reply=""
  if [ "$HAVE_TTY" = 1 ]; then
    printf '  %s: ' "$__prompt" >/dev/tty
    IFS= read -rs __reply </dev/tty || true
    printf '\n' >/dev/tty
  fi
  printf -v "$__var" '%s' "$__reply"
}

# ---------------------------------------------------------------- helpers ---
gen_secret() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  else
    head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'
  fi
}

# Value of KEY in an env file ("" if absent). Handles KEY=value and KEY='value'.
env_get() {
  local file="$1" key="$2" line
  [ -f "$file" ] || return 0
  line="$(grep -E "^${key}=" "$file" | tail -1 || true)"
  line="${line#*=}"
  line="${line#\'}"; line="${line%\'}"
  line="${line#\"}"; line="${line%\"}"
  printf '%s' "$line"
}

port_busy() { (: </dev/tcp/127.0.0.1/"$1") >/dev/null 2>&1; }

# resolve_port LABEL PORT EXPLICIT [TAKEN] — echoes a usable port. An explicitly
# requested port that's busy is an error; otherwise scan upward for a free one
# (skipping TAKEN, the port already picked for the other service).
resolve_port() {
  local label="$1" port="$2" explicit="$3" taken="${4:-}" p
  if ! port_busy "$port" && [ "$port" != "$taken" ]; then
    printf '%s' "$port"; return 0
  fi
  if [ -n "$explicit" ]; then
    printf '\n%serror:%s %s port %s is already in use. Free it, or pick another (or unset it to auto-pick).\n' \
      "$RED" "$RESET" "$label" "$port" >&2
    return 1
  fi
  for p in $(seq $((port + 1)) $((port + 100))); do
    if [ "$p" != "$taken" ] && ! port_busy "$p"; then
      warn "$label port $port is in use — using $p instead"
      printf '%s' "$p"; return 0
    fi
  done
  printf '\n%serror:%s no free %s port in %s-%s. Set AMBIENT_%s_PORT.\n' \
    "$RED" "$RESET" "$label" "$port" $((port + 100)) \
    "$([ "$label" = Studio ] && echo STUDIO || echo ENGINE)" >&2
  return 1
}

open_url() {
  if command -v open >/dev/null 2>&1; then open "$1" >/dev/null 2>&1 || true
  elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$1" >/dev/null 2>&1 || true
  fi
}

# ------------------------------------------------------------- templates ----
# write_compose FILE EMBEDDINGS — EMBEDDINGS=0 leaves the engine's embedding
# settings out (an install from before the installer set them: see main).
write_compose() {
  local target="$1" embeddings="${2:-1}" tmp
  tmp="$(mktemp "$(dirname "$1")/.compose.XXXXXX")"
  cat >"$tmp" <<'COMPOSE'
# Ambient — written by install.sh. Settings live in .env (see `ambientctl config`);
# re-running the installer regenerates this file, so don't edit it by hand.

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
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:?run the installer to generate .env}
      POSTGRES_DB: ambient
    volumes:
      - postgres:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ambient -d ambient"]
      interval: 5s
      timeout: 5s
      retries: 30

  redis:
    image: redis:7-alpine
    restart: unless-stopped
    # Append-only so queued video-description jobs survive a restart.
    command: ["redis-server", "--appendonly", "yes"]
    volumes:
      - redis:/data
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 5s
      timeout: 3s
      retries: 30

  engine:
    image: ${AMBIENT_ENGINE_IMAGE}:${AMBIENT_VERSION}
    restart: unless-stopped
    depends_on:
      postgres: { condition: service_healthy }
      redis: { condition: service_healthy }
    environment:
      DATABASE_URL: postgresql://ambient:${POSTGRES_PASSWORD}@postgres:5432/ambient
      REDIS_URL: redis://redis:6379/0
      API_KEY: ${ENGINE_API_KEY}
      LLM_BASE_URL: ${LLM_BASE_URL}
      LLM_API_KEY: ${LLM_API_KEY}
      AGENT_MODEL: ${AGENT_MODEL}
      LLM_MODEL: ${LLM_MODEL}
      # embeddings>
      # Search embeddings: the same endpoint and key as the LLM unless set apart
      # (EMBEDDING_BASE_URL / EMBEDDING_API_KEY / EMBEDDING_MODEL in .env). The
      # default model is served by OpenRouter.
      EMBEDDING_PROVIDER: openai
      EMBEDDING_BASE_URL: ${EMBEDDING_BASE_URL:-${LLM_BASE_URL}}
      EMBEDDING_API_KEY: ${EMBEDDING_API_KEY:-${LLM_API_KEY}}
      EMBEDDING_MODEL: ${EMBEDDING_MODEL:-google/gemini-embedding-2}
      # <embeddings
      # Lets each Studio user run model calls on their own key (the MCP relay).
      MEMBER_KEY_SECRET: ${MEMBER_KEY_SECRET}
      # Media runs on this machine with ffmpeg (no cloud sandbox, no S3).
      SANDBOX_BACKEND: inprocess
      # Everything the engine keeps lives on the volume, so an update or a
      # restart loses nothing: videos, dataset downloads, built tables.
      VIDEO_FOLDER: /data/videos
      HF_HOME: /data/hf
      TABLES_FOLDER: /data/tables
      YOUTUBE_IMPORT_ENABLED: "true"
      ENABLE_BASH_TOOL: ${ENABLE_BASH_TOOL}
    volumes:
      - videos:/data
    ports:
      - "${AMBIENT_BIND}:${AMBIENT_ENGINE_PORT}:8080"
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/v1/healthz', timeout=3)"]
      interval: 10s
      timeout: 5s
      start_period: 60s
      retries: 12

  studio:
    image: ${AMBIENT_STUDIO_IMAGE}:${AMBIENT_VERSION}
    restart: unless-stopped
    depends_on:
      postgres: { condition: service_healthy }
      engine: { condition: service_healthy }
    environment:
      # Its own database on the same server; created on first start.
      POSTGRES_URL: postgresql://ambient:${POSTGRES_PASSWORD}@postgres:5432/ambient_studio
      AUTH_SECRET: ${AUTH_SECRET}
      ENGINE_URL: http://engine:8080
      ENGINE_API_KEY: ${ENGINE_API_KEY}
      MEMBER_KEY_SECRET: ${MEMBER_KEY_SECRET}
      # 1 = an agent connected with a token (MCP) sees private collections too.
      # Set on an install only this machine can reach, where every token is yours.
      MCP_ADMIN_SEES_PRIVATE: ${MCP_ADMIN_SEES_PRIVATE:-}
    ports:
      - "${AMBIENT_BIND}:${AMBIENT_STUDIO_PORT}:3000"
    healthcheck:
      test: ["CMD", "node", "-e", "fetch('http://127.0.0.1:3000/ping').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"]
      interval: 10s
      timeout: 5s
      start_period: 60s
      retries: 12

volumes:
  postgres:
  redis:
  videos:
COMPOSE
  if [ "$embeddings" = 1 ]; then
    grep -vE '^ *# (embeddings>|<embeddings)$' "$tmp" >"$target"
  else
    sed '/# embeddings>$/,/# <embeddings$/d' "$tmp" >"$target"
  fi
  rm -f "$tmp"
}

write_ambientctl() {
  local target="$1" dir="$2"
  {
    printf '#!/usr/bin/env bash\n'
    printf '# ambientctl — manage the Ambient install in %s (written by install.sh).\n' "$dir"
    printf 'AMBIENT_DIR="${AMBIENT_DIR:-%s}"\n' "$dir"
    cat <<'CTL'
set -euo pipefail

cd "$AMBIENT_DIR" 2>/dev/null || { echo "ambientctl: no install at $AMBIENT_DIR" >&2; exit 1; }
ENV_FILE="$AMBIENT_DIR/.env"
dc() { docker compose "$@"; }

env_get() {
  local line
  line="$(grep -E "^$1=" "$ENV_FILE" | tail -1 || true)"
  line="${line#*=}"; line="${line#\'}"; line="${line%\'}"
  printf '%s' "$line"
}

env_set() {  # env_set KEY VALUE — replace or append, keeping the file private
  local key="$1" value="$2" tmp
  tmp="$(mktemp "$AMBIENT_DIR/.env.XXXXXX")"
  if grep -qE "^${key}=" "$ENV_FILE"; then
    awk -v k="$key" -v v="$value" 'BEGIN{FS=OFS="="} $1==k {print k"="v; next} {print}' "$ENV_FILE" >"$tmp"
  else
    cat "$ENV_FILE" >"$tmp"; printf '%s=%s\n' "$key" "$value" >>"$tmp"
  fi
  chmod 600 "$tmp"; mv "$tmp" "$ENV_FILE"
}

urls() {
  local bind port_s port_e host
  bind="$(env_get AMBIENT_BIND)"; port_s="$(env_get AMBIENT_STUDIO_PORT)"; port_e="$(env_get AMBIENT_ENGINE_PORT)"
  host="localhost"; [ "$bind" = "0.0.0.0" ] && host="<this-host>"
  echo "Studio:  http://$host:$port_s"
  echo "API:     http://$host:$port_e   (Anthropic SDK base_url; key: ambientctl config get ENGINE_API_KEY)"
}

redact() { case "$1" in *KEY*|*SECRET*|*PASSWORD*) local v="$2"; [ -n "$v" ] && echo "${v:0:6}…" || echo "(not set)";; *) echo "$2";; esac; }

open_url() {
  if command -v open >/dev/null 2>&1; then open "$1" >/dev/null 2>&1 || true
  elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$1" >/dev/null 2>&1 || true
  fi
}

port_busy() { (: </dev/tcp/127.0.0.1/"$1") >/dev/null 2>&1; }

b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }

# OpenRouter sign-in (their OAuth PKCE flow): your browser approves a new key
# on your OpenRouter account and sends a one-time code to a page on this
# machine, which trades it for the key. That page runs in the Studio image (it
# has Node), so nothing needs installing. Prints the key on stdout.
openrouter_key() {
  local limit="$1" wait_s="${2:-300}" port verifier challenge state link image
  command -v openssl >/dev/null 2>&1 || { echo "ambientctl: openssl is needed for the sign-in" >&2; return 1; }
  port=53682
  while port_busy "$port"; do port=$((port + 1)); done
  verifier="$(openssl rand 32 | b64url)"
  challenge="$(printf '%s' "$verifier" | openssl dgst -sha256 -binary | b64url)"
  state="$(openssl rand 12 | b64url)"
  link="https://openrouter.ai/auth?callback_url=http%3A%2F%2Flocalhost%3A${port}%2Fcallback%2F${state}"
  link="${link}&code_challenge=${challenge}&code_challenge_method=S256&key_label=Ambient&expiration=30-days"
  [ "$limit" != "0" ] && link="${link}&limit=${limit}"
  image="$(env_get AMBIENT_STUDIO_IMAGE):$(env_get AMBIENT_VERSION)"
  read -r -d '' js <<'JS' || true
const http = require("node:http");
const { PORT, STATE, VERIFIER, WAIT_S } = process.env;
const page = (title, text) =>
  "<!doctype html><title>Ambient</title><body style='font:16px system-ui;margin:4rem;max-width:36rem'>" +
  `<h1>${title}</h1><p>${text}</p></body>`;
setTimeout(() => { console.error("no approval came back in time"); process.exit(2); }, Number(WAIT_S) * 1000);
http.createServer(async (req, res) => {
  const u = new URL(req.url || "/", "http://localhost");
  if (u.pathname !== `/callback/${STATE}`) { res.writeHead(404).end(); return; }
  const code = u.searchParams.get("code");
  if (!code) { res.writeHead(400, { "content-type": "text/html" }).end(page("Not connected", "No code came back from OpenRouter.")); return; }
  try {
    const r = await fetch("https://openrouter.ai/api/v1/auth/keys", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ code, code_verifier: VERIFIER, code_challenge_method: "S256" }),
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok || typeof body.key !== "string") throw new Error(`OpenRouter did not give a key (HTTP ${r.status})`);
    res.writeHead(200, { "content-type": "text/html; charset=utf-8" })
      .end(page("Ambient is connected", "Your OpenRouter key is saved in your Ambient install. You can close this tab."));
    process.stdout.write(body.key + "\n");
    setTimeout(() => process.exit(0), 300);
  } catch (e) {
    res.writeHead(502, { "content-type": "text/html" }).end(page("Not connected", String(e.message)));
    console.error(e.message);
    setTimeout(() => process.exit(1), 300);
  }
}).listen(Number(PORT), "0.0.0.0");
JS
  echo "Opening OpenRouter to connect a key (limit \$${limit}, you can change it there)." >&2
  echo "If no browser opens, go to:" >&2
  echo "  $link" >&2
  # Its output goes nowhere: this runs inside $(...), which would otherwise wait
  # for it, and on some desktops opening a browser does not return until the
  # browser is closed.
  ( sleep 2; open_url "$link" ) >/dev/null 2>&1 &
  docker run --rm -p "127.0.0.1:${port}:${port}" -e PORT="$port" -e STATE="$state" -e VERIFIER="$verifier" \
    -e WAIT_S="$wait_s" --entrypoint node "$image" -e "$js"
}

# Run Python in the engine container (it has the API key and reaches the API on
# localhost), so the host needs neither jq nor Python.
engine_py() { dc exec -T engine python -c "$1"; }

SAMPLE_NAME="Sample: robot pick and place"
SAMPLE_URI="hf://datasets/lerobot/svla_so101_pickplace"

cmd="${1:-help}"; shift || true
case "$cmd" in
  status)
    dc ps
    echo; urls ;;
  logs)
    dc logs -f --tail=200 "$@" ;;
  start)
    dc up -d --wait
    urls ;;
  stop)
    dc stop ;;
  restart)
    dc restart "$@" ;;
  update)
    # Newer images for the current tag, then recreate what changed. The Studio
    # migrates its database on start. (To pick up a newer stack definition,
    # re-run the install command — it keeps your settings.)
    dc pull
    dc up -d --wait
    urls ;;
  config)
    sub="${1:-show}"; shift || true
    case "$sub" in
      show)
        while IFS= read -r line; do
          case "$line" in ''|\#*) continue;; esac
          k="${line%%=*}"; v="${line#*=}"; v="${v#\'}"; v="${v%\'}"
          printf '%-22s %s\n' "$k" "$(redact "$k" "$v")"
        done <"$ENV_FILE" ;;
      get)
        [ $# -eq 1 ] || { echo "usage: ambientctl config get KEY" >&2; exit 2; }
        env_get "$1"; echo ;;
      set)
        [ $# -eq 2 ] || { echo "usage: ambientctl config set KEY VALUE" >&2; exit 2; }
        env_set "$1" "$2"
        echo "Updated $1. Applying…"
        dc up -d --wait ;;
      put)  # set without restarting anything (the installer uses it before the first start)
        [ $# -eq 2 ] || { echo "usage: ambientctl config put KEY VALUE" >&2; exit 2; }
        env_set "$1" "$2" ;;
      *) echo "usage: ambientctl config [show | get KEY | set KEY VALUE | put KEY VALUE]" >&2; exit 2 ;;
    esac ;;
  login)
    # A new OpenRouter key from your browser, saved as LLM_API_KEY (which also
    # runs search embeddings unless EMBEDDING_API_KEY is set apart).
    apply=1; limit="${AMBIENT_KEY_LIMIT_USD:-5}"
    while [ $# -gt 0 ]; do
      case "$1" in
        --limit) shift; limit="${1:?--limit needs dollars (0 = none)}" ;;
        --no-restart) apply=0 ;;
        *) echo "usage: ambientctl login [--limit USD] [--no-restart]" >&2; exit 2 ;;
      esac
      shift
    done
    case "$(env_get LLM_BASE_URL)" in
      https://openrouter.ai/*) ;;
      *) echo "Sign-in works with OpenRouter only. For $(env_get LLM_BASE_URL), run: ambientctl config set LLM_API_KEY <key>" >&2; exit 1 ;;
    esac
    key="$(openrouter_key "$limit")" || { echo "Not connected. Try again, or paste a key: ambientctl config set LLM_API_KEY <key>" >&2; exit 1; }
    key="$(printf '%s' "$key" | tr -d '\r\n')"
    [ -n "$key" ] || { echo "Not connected: OpenRouter sent no key." >&2; exit 1; }
    env_set LLM_API_KEY "$key"
    echo "Connected: an OpenRouter key (…${key: -4}) is saved in $ENV_FILE."
    if [ "$apply" = 1 ] && [ -n "$(dc ps -q 2>/dev/null)" ]; then dc up -d --wait >/dev/null; echo "Applied."; fi ;;
  sample)
    # Three short clips from a public robot dataset (Apache-2.0), indexed into
    # their own collection: proof that indexing, captions and search work.
    [ -n "$(env_get LLM_API_KEY)" ] || { echo "No LLM key yet: run 'ambientctl login' first." >&2; exit 1; }
    out="$(engine_py "
import json, os, urllib.request, urllib.error
base, key = 'http://127.0.0.1:8080/v1', os.environ['API_KEY']
def call(method, path, body=None):
    req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={'x-api-key': key, 'content-type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise SystemExit(f'error: {method} {path}: HTTP {e.code}: {e.read().decode()[:300]}')
name = '''$SAMPLE_NAME'''
found = [c for c in call('GET', '/collections')['data'] if c.get('name') == name]
if found and found[0]['counts']['files']:
    print('exists', found[0]['id']); raise SystemExit
col = found[0] if found else call('POST', '/collections', {'name': name, 'visibility': 'public',
      'description': 'Three short clips of a robot arm picking and placing objects (lerobot/svla_so101_pickplace, Apache-2.0), added by the installer to show indexing and search working.',
      'licence': 'Apache-2.0', 'source_url': 'https://huggingface.co/datasets/lerobot/svla_so101_pickplace'})
call('POST', '/imports', {'uri': '''$SAMPLE_URI''', 'collection_id': col['id'], 'limit': 3})
print('started', col['id'])
")" || { echo "$out" >&2; exit 1; }
    set -- $out
    url="http://localhost:$(env_get AMBIENT_STUDIO_PORT)/library/$2"
    if [ "$1" = exists ]; then echo "The sample is already there: $url"
    else echo "Indexing three sample clips (about a minute, a cent or two on your key): $url"; fi ;;
  connect-claude)
    # Adds this install's MCP endpoint to Claude Code (user scope, so it works
    # in every folder), with a token made for it. Studio must be open access.
    # The installer never runs this: it prints the command for you to run.
    command -v claude >/dev/null 2>&1 || { echo "Claude Code (the 'claude' command) is not installed." >&2; exit 1; }
    if claude mcp get ambient >/dev/null 2>&1; then
      echo "Claude Code already has an MCP server named 'ambient'; left as it is (claude mcp remove ambient, then run this again, to replace it)."
      exit 0
    fi
    base="http://localhost:$(env_get AMBIENT_STUDIO_PORT)"
    jar="$(mktemp)"; trap 'rm -f "$jar"' EXIT
    # Visiting the Studio signs you in as its (only) user on an open install.
    curl -fsSL --max-redirs 10 -c "$jar" -b "$jar" -o /dev/null "$base/" \
      || { echo "Could not reach the Studio at $base." >&2; exit 1; }
    resp="$(curl -sS -b "$jar" -X POST -H 'content-type: application/json' -d '{"name":"Claude Code"}' "$base/api/tokens")"
    token="$(printf '%s' "$resp" | sed -n 's/.*"token":"\([^"]*\)".*/\1/p')"
    [ -n "$token" ] || { echo "The Studio did not make a token: $(printf '%s' "$resp" | head -c 300)" >&2; exit 1; }
    claude mcp add --scope user --transport http ambient "$base/api/mcp" --header "Authorization: Bearer $token" >/dev/null
    echo "Claude Code is connected: its 'ambient' tools reach $base (remove with: claude mcp remove ambient)." ;;
  open)
    url="http://localhost:$(env_get AMBIENT_STUDIO_PORT)"
    if command -v open >/dev/null 2>&1; then open "$url"; elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$url"; else echo "$url"; fi ;;
  uninstall)
    if [ "${1:-}" = "--purge" ]; then
      printf 'This deletes all Ambient data (videos, chats, database) in Docker volumes and %s. Type "delete" to confirm: ' "$AMBIENT_DIR"
      read -r answer
      [ "$answer" = "delete" ] || { echo "Aborted."; exit 1; }
      dc down -v --remove-orphans
      cd /; rm -rf "$AMBIENT_DIR"
      rm -f "$HOME/.local/bin/ambientctl"
      echo "Ambient removed, including its data."
    else
      dc down --remove-orphans
      echo "Stopped and removed the containers. Your data is kept in Docker volumes;"
      echo "'ambientctl start' brings everything back, 'ambientctl uninstall --purge' deletes it."
    fi ;;
  version)
    echo "tag: $(env_get AMBIENT_VERSION)"
    dc images ;;
  help|-h|--help)
    cat <<USAGE
ambientctl — manage your Ambient install ($AMBIENT_DIR)

  status                 containers + URLs
  logs [service]         follow logs (engine, studio, postgres, redis)
  start | stop           start (waits until healthy) / stop everything
  restart [service]      restart one or all services
  update                 pull newer images for this tag and restart
  config show            current settings (secrets redacted)
  config get KEY         print one setting (e.g. ENGINE_API_KEY)
  config set KEY VALUE   change a setting and apply it
                         (LLM_API_KEY, LLM_BASE_URL, AGENT_MODEL, LLM_MODEL, …)
  login [--limit USD]    connect a new OpenRouter key in your browser
  sample                 index three sample clips into their own collection
  connect-claude         add this install's tools to Claude Code
  open                   open the Studio in your browser
  version                image versions
  uninstall [--purge]    remove containers (keep data) / everything incl. data
USAGE
    ;;
  *) echo "ambientctl: unknown command '$cmd' (see: ambientctl help)" >&2; exit 2 ;;
esac
CTL
  } >"$target"
  chmod 755 "$target"
}

# ------------------------------------------------------------------ main ----
main() {
  local assume_yes=0 no_start=0 no_open=0
  local sample="${AMBIENT_SAMPLE:-}"
  local dir="${AMBIENT_DIR:-$HOME/.ambient}"
  local version="${AMBIENT_VERSION:-}"

  while [ $# -gt 0 ]; do
    case "$1" in
      -y|--yes) assume_yes=1 ;;
      --dir) shift; dir="${1:?--dir needs a path}" ;;
      --version) shift; version="${1:?--version needs a tag}" ;;
      --no-start) no_start=1 ;;
      --no-open) no_open=1 ;;
      --no-sample) sample=0 ;;
      -h|--help) usage; exit 0 ;;
      *) die "unknown option: $1 (see --help)" ;;
    esac
    shift
  done
  [ "$assume_yes" = 1 ] && HAVE_TTY=0

  say "${BOLD}Ambient${RESET} — video-understanding agent (engine + Studio)"

  # -- prerequisites ---------------------------------------------------------
  step "Checking prerequisites"
  command -v docker >/dev/null 2>&1 || die "Docker is not installed.
  macOS / Windows: install Docker Desktop — https://www.docker.com/products/docker-desktop/
  Linux:           curl -fsSL https://get.docker.com | sh"
  docker info >/dev/null 2>&1 || die "Docker is installed but not running (or you lack permission).
  Start Docker Desktop, or on Linux: sudo systemctl start docker
  (and add yourself to the docker group: sudo usermod -aG docker \$USER)"
  docker compose version >/dev/null 2>&1 || die "Docker Compose v2 ('docker compose') is required.
  It ships with Docker Desktop; on Linux install the docker-compose-plugin package."
  ok "Docker $(docker version --format '{{.Server.Version}}' 2>/dev/null || echo '?'), $(docker compose version --short 2>/dev/null || echo 'compose v2')"

  mkdir -p "$dir/bin"
  dir="$(cd "$dir" && pwd)"
  local env_file="$dir/.env"
  local existing=0; [ -f "$env_file" ] && existing=1
  # The sample costs a cent or two on your key: by default only for a person at
  # a terminal, on a first install (a re-run must not bring back a sample you
  # removed, or pay for it again). AMBIENT_SAMPLE=1 asks for it anyway.
  if [ -z "$sample" ]; then
    sample=0; [ "$HAVE_TTY" = 1 ] && [ "$existing" = 0 ] && sample=1
  fi

  # -- configuration ---------------------------------------------------------
  # Keep everything from a previous install (secrets above all: a new database
  # password would lock you out of your existing data); ask only for what's new.
  local project bind port_s port_e engine_image studio_image
  project="${AMBIENT_PROJECT:-$(env_get "$env_file" COMPOSE_PROJECT_NAME)}"; project="${project:-ambient}"
  bind="${AMBIENT_BIND:-$(env_get "$env_file" AMBIENT_BIND)}"; bind="${bind:-127.0.0.1}"
  port_s="${AMBIENT_STUDIO_PORT:-$(env_get "$env_file" AMBIENT_STUDIO_PORT)}"; port_s="${port_s:-3000}"
  port_e="${AMBIENT_ENGINE_PORT:-$(env_get "$env_file" AMBIENT_ENGINE_PORT)}"; port_e="${port_e:-8080}"
  engine_image="${AMBIENT_ENGINE_IMAGE:-$(env_get "$env_file" AMBIENT_ENGINE_IMAGE)}"; engine_image="${engine_image:-$DEFAULT_ENGINE_IMAGE}"
  studio_image="${AMBIENT_STUDIO_IMAGE:-$(env_get "$env_file" AMBIENT_STUDIO_IMAGE)}"; studio_image="${studio_image:-$DEFAULT_STUDIO_IMAGE}"
  version="${version:-$(env_get "$env_file" AMBIENT_VERSION)}"; version="${version:-latest}"

  local base_url model video_model llm_key bash_tool pg_pass engine_key auth_secret
  base_url="${AMBIENT_LLM_BASE_URL:-$(env_get "$env_file" LLM_BASE_URL)}"
  model="${AMBIENT_MODEL:-$(env_get "$env_file" AGENT_MODEL)}"
  video_model="${AMBIENT_VIDEO_MODEL:-$(env_get "$env_file" LLM_MODEL)}"
  llm_key="${AMBIENT_LLM_KEY:-$(env_get "$env_file" LLM_API_KEY)}"
  bash_tool="$(env_get "$env_file" ENABLE_BASH_TOOL)"; bash_tool="${bash_tool:-false}"
  pg_pass="$(env_get "$env_file" POSTGRES_PASSWORD)"; pg_pass="${pg_pass:-$(gen_secret)}"
  engine_key="$(env_get "$env_file" ENGINE_API_KEY)"; engine_key="${engine_key:-$(gen_secret)}"
  auth_secret="$(env_get "$env_file" AUTH_SECRET)"; auth_secret="${auth_secret:-$(gen_secret)}"
  local member_secret emb_base emb_key emb_model
  member_secret="$(env_get "$env_file" MEMBER_KEY_SECRET)"; member_secret="${member_secret:-$(gen_secret)}"
  # Search embeddings follow the LLM endpoint and key unless set apart (kept from .env).
  emb_base="$(env_get "$env_file" EMBEDDING_BASE_URL)"
  emb_key="$(env_get "$env_file" EMBEDDING_API_KEY)"
  emb_model="$(env_get "$env_file" EMBEDDING_MODEL)"
  # Who sets the engine's embedding settings: "llm" = this installer (the LLM
  # endpoint and key), "own" = left alone. An install from before the installer
  # set them keeps what it had: its videos are embedded with that model, and
  # another model's vectors do not match them. AMBIENT_EMBEDDINGS=llm switches.
  local embeddings
  embeddings="${AMBIENT_EMBEDDINGS:-$(env_get "$env_file" AMBIENT_EMBEDDINGS)}"
  if [ -z "$embeddings" ]; then
    embeddings=llm; [ "$existing" = 1 ] && embeddings=own
  fi
  case "$embeddings" in llm|own) ;; *) die "AMBIENT_EMBEDDINGS must be llm or own (got: $embeddings)" ;; esac
  # An agent's token sees private collections too, by default where only this
  # machine reaches the install. A value already in .env (even empty) is kept.
  local mcp_private
  if grep -qE '^MCP_ADMIN_SEES_PRIVATE=' "$env_file" 2>/dev/null; then
    mcp_private="$(env_get "$env_file" MCP_ADMIN_SEES_PRIVATE)"
  else
    mcp_private=""; [ "$bind" = "127.0.0.1" ] && mcp_private=1
  fi

  # -- ports -----------------------------------------------------------------
  # Checked before any prompt, so nothing typed is wasted. A port you asked for
  # (AMBIENT_*_PORT) must be free; a default or previously saved one that's taken
  # is swapped for the next free port. A running install already holds its own
  # ports, so they aren't checked.
  local running=0
  if [ "$existing" = 1 ] && (cd "$dir" && docker compose ps -q 2>/dev/null | grep -q .); then
    running=1
  fi
  if [ "$no_start" = 0 ] && [ "$running" = 0 ]; then
    port_s="$(resolve_port "Studio" "$port_s" "${AMBIENT_STUDIO_PORT:-}")" || exit 1
    port_e="$(resolve_port "API" "$port_e" "${AMBIENT_ENGINE_PORT:-}" "$port_s")" || exit 1
    ok "Ports: Studio $port_s, API $port_e"
  fi

  step "Configuring"
  if [ "$existing" = 1 ]; then
    ok "Existing install in $dir — keeping its settings and secrets"
  fi
  # No questions: the endpoint and model have defaults (AMBIENT_LLM_BASE_URL,
  # AMBIENT_MODEL to choose others), and the key comes from the browser sign-in
  # once the images are here (below).
  base_url="${base_url:-$DEFAULT_BASE_URL}"
  model="${model:-$DEFAULT_MODEL}"
  # One model does both jobs unless a separate video model was set
  # (AMBIENT_VIDEO_MODEL, or LLM_MODEL kept from an existing .env).
  video_model="${video_model:-$model}"
  ok "LLM: $base_url · agent $model · video $video_model · key $([ -n "$llm_key" ] && echo set || echo "to connect")"
  # Search embeddings default to a model only OpenRouter serves. On another
  # endpoint they need their own settings; until then indexing fails at its
  # last step, so say so now and don't index a sample that cannot finish.
  local embed_note=""
  if [ "$embeddings" = own ]; then
    embed_note="Search embeddings are left as this install had them. To run them on your LLM key, re-run with AMBIENT_EMBEDDINGS=llm (videos indexed before then need indexing again)."
  else
    case "${emb_base:-$base_url}" in
      https://openrouter.ai/*) ;;
      *) embed_note="Search needs an embedding model, and ${emb_base:-$base_url} does not serve the default (google/gemini-embedding-2). Point it at OpenRouter:
       ambientctl config set EMBEDDING_BASE_URL https://openrouter.ai/api/v1
       ambientctl config set EMBEDDING_API_KEY <openrouter-key>
     or set EMBEDDING_MODEL to one your endpoint has. Until then videos fail to index."
         sample=0 ;;
    esac
  fi
  if [ -n "$embed_note" ]; then warn "$embed_note"; fi


  # -- files -----------------------------------------------------------------
  step "Writing $dir"
  write_compose "$dir/docker-compose.yml" "$([ "$embeddings" = llm ] && echo 1 || echo 0)"
  ok "docker-compose.yml"

  local tmp_env
  tmp_env="$(mktemp "$dir/.env.XXXXXX")"
  chmod 600 "$tmp_env"
  cat >"$tmp_env" <<ENV
# Ambient settings — written by install.sh.
# Change them with:  ambientctl config set KEY VALUE   (applies immediately)
COMPOSE_PROJECT_NAME=$project
AMBIENT_VERSION=$version
AMBIENT_ENGINE_IMAGE=$engine_image
AMBIENT_STUDIO_IMAGE=$studio_image
# 127.0.0.1 = reachable from this machine only.
AMBIENT_BIND=$bind
AMBIENT_STUDIO_PORT=$port_s
AMBIENT_ENGINE_PORT=$port_e

# LLM — any OpenAI-compatible chat-completions endpoint.
LLM_BASE_URL=$base_url
LLM_API_KEY=$llm_key
# Agent: plans and answers. Video model: watches clips (must accept video input).
AGENT_MODEL=$model
LLM_MODEL=$video_model

# Search embeddings. llm = set here: empty values below mean the LLM endpoint
# and key above, with google/gemini-embedding-2 (served by OpenRouter).
# own = the installer leaves them alone (an install from before it set them).
AMBIENT_EMBEDDINGS=$embeddings
EMBEDDING_BASE_URL=$emb_base
EMBEDDING_API_KEY=$emb_key
EMBEDDING_MODEL=$emb_model

# Lets the agent run shell commands inside the engine container.
ENABLE_BASH_TOOL=$bash_tool

# Generated secrets. Keep them: a different POSTGRES_PASSWORD locks you out of
# the existing database. ENGINE_API_KEY is the API key for the Anthropic SDK.
POSTGRES_PASSWORD=$pg_pass
ENGINE_API_KEY=$engine_key
AUTH_SECRET=$auth_secret
MEMBER_KEY_SECRET=$member_secret

# 1 = an agent connected with a token (MCP) also sees your private collections.
MCP_ADMIN_SEES_PRIVATE=$mcp_private
ENV
  mv "$tmp_env" "$env_file"
  ok ".env (private: only you can read it)"

  write_ambientctl "$dir/bin/ambientctl" "$dir"
  local ctl="$dir/bin/ambientctl" ctl_hint="$dir/bin/ambientctl"
  mkdir -p "$HOME/.local/bin" 2>/dev/null || true
  if ln -sf "$ctl" "$HOME/.local/bin/ambientctl" 2>/dev/null; then
    case ":$PATH:" in
      *":$HOME/.local/bin:"*) ctl_hint="ambientctl" ;;
    esac
  fi
  ok "ambientctl"

  if [ "$no_start" = 1 ]; then
    say ""; say "Config written. Start with: $ctl_hint start"
    return 0
  fi

  # -- start -----------------------------------------------------------------
  cd "$dir"
  if [ "${AMBIENT_SKIP_PULL:-0}" != 1 ]; then
    step "Pulling images (first time: a few minutes)"
    local pull_log
    pull_log="$(mktemp)"
    if ! docker compose pull 2>&1 | tee "$pull_log"; then
      # GHCR answers "unauthorized"/"denied" both for a private package and for
      # an image or tag that doesn't exist, so name the exact refs.
      if grep -qiE 'unauthorized|denied|manifest unknown|not found' "$pull_log"; then
        rm -f "$pull_log"
        die "The registry refused these images:
    $engine_image:$version
    $studio_image:$version
  Either the tag doesn't exist, or the images aren't public. Try a published
  tag (--version <tag>), or log in first: docker login ghcr.io"
      fi
      rm -f "$pull_log"
      die "Could not pull the images. Check your connection, then re-run the installer."
    fi
    rm -f "$pull_log"
  fi

  # -- model key ---------------------------------------------------------------
  # With OpenRouter (the default) the browser makes the key: no account page to
  # find, nothing to paste. Elsewhere, or if that doesn't work, paste one.
  if [ -z "$llm_key" ] && [ "$HAVE_TTY" = 1 ]; then
    step "Connecting a model key"
    case "$base_url" in
      https://openrouter.ai/*)
        say "  Approve a new OpenRouter key in your browser. One key runs the agent, captions and search."
        if AMBIENT_DIR="$dir" "$ctl" login --no-restart </dev/tty; then
          llm_key="$(env_get "$env_file" LLM_API_KEY)"
        fi ;;
    esac
    if [ -z "$llm_key" ]; then
      ask_secret llm_key "Or paste an API key for $base_url (empty = add it later)"
      if [ -n "$llm_key" ]; then AMBIENT_DIR="$dir" "$ctl" config put LLM_API_KEY "$llm_key"; fi
    fi
    if [ -n "$llm_key" ]; then ok "Model key connected"; else warn "No model key yet (later: $ctl_hint login)"; fi
  fi

  step "Starting Ambient"
  if ! docker compose up -d --wait; then
    warn "Something didn't come up healthy. Recent logs:"
    docker compose ps >&2 || true
    docker compose logs --tail=40 >&2 || true
    die "Start failed. Fix the issue above, then run: $ctl_hint start"
  fi
  ok "All services healthy"

  local host="localhost"; [ "$bind" = "0.0.0.0" ] && host="<this-host>"
  local studio_url="http://$host:$port_s" open_at="" out

  # -- first steps -------------------------------------------------------------
  if [ "$sample" = 1 ] && [ -n "$llm_key" ]; then
    step "Indexing a sample"
    if out="$(AMBIENT_DIR="$dir" "$ctl" sample 2>&1)"; then
      ok "$out"
      open_at="$(printf '%s' "$out" | grep -oE 'http://[^ ]+' | tail -1 || true)"
    else
      warn "The sample did not start: $out"
    fi
  fi

  say ""
  say "${GREEN}${BOLD}Ambient is running.${RESET}"
  say ""
  say "  Studio   $studio_url"
  say "  API      http://$host:$port_e   (Anthropic SDK base_url)"
  say "  API key  $ctl_hint config get ENGINE_API_KEY"
  say "  Data     $dir  +  Docker volumes (${project}_videos, ${project}_postgres)"
  if [ -z "$llm_key" ]; then
    say ""
    warn "No model key yet — connect one before asking questions:"
    say "       $ctl_hint login          (OpenRouter, in your browser)"
    say "       $ctl_hint config set LLM_API_KEY <your-key>"
  fi
  if [ -n "$embed_note" ]; then
    say ""
    warn "$embed_note"
  fi
  # Connecting a coding agent is yours to do: it changes that agent's settings.
  say ""
  say "  Connect Claude Code (makes a token and adds the 'ambient' tools):"
  say "       $ctl_hint connect-claude"
  say "  Other agents: the Studio's Connect page has the token and the snippet ($studio_url/connect)"
  say ""
  say "  Manage:  $ctl_hint status | logs | stop | start | update | config | login | uninstall"
  if [ "$ctl_hint" != "ambientctl" ]; then
    say "  ${DIM}(add ~/.local/bin to your PATH to run it as just 'ambientctl')${RESET}"
  fi

  if [ "$no_open" = 0 ] && [ "$HAVE_TTY" = 1 ] && [ "$bind" != "0.0.0.0" ]; then
    open_url "${open_at:-$studio_url}"
  fi
}

main "$@"
