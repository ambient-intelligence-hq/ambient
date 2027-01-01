from functools import lru_cache
from pathlib import Path
from typing import Optional
from pydantic_settings import BaseSettings, SettingsConfigDict
from dataclasses import dataclass
import os
import json
import re
import logging
from enum import Enum

from dotenv import load_dotenv

log = logging.getLogger(__name__)

# The repo-root .env. Resolved from this file (not the CWD) so the server picks
# it up no matter where it's launched from.
_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"

# Load .env into os.environ as well as into Settings below. 
load_dotenv(_ENV_FILE, override=False)


class Settings(BaseSettings):
    """
    Settings for the application. Environment variables are loaded from the .env file and overrides the default values.
    Environment variables are case-insensitive. example S3_ENDPOINT matches with s3_endpoint.
    """

    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )
    s3_endpoint: str | None = None
    s3_bucket: str | None = None
    s3_video_base_key: str = "videos"
    # How browsers fetch video bytes (see ambient/server/media_urls.py).
    # MEDIA_PUBLIC_BASE: base URL of a public bucket or CDN over the same keys;
    # videos in public collections are served from it. Unset: signed URLs only.
    media_public_base: str | None = None
    media_url_ttl_seconds: int = 3600
    # Copy imported videos to object storage when a bucket is configured, so
    # any replica (and the browser) can read them.
    import_store_sources: bool = True
    # Imports from the Hub (or a bucket) queue a video without downloading it; the index
    # job fetches it, so the disk holds the videos being indexed, not the whole import.
    import_fetch_when_indexed: bool = True
    # Still images written at index time: a poster per video and a thumbnail per
    # segment (see ambient/server/thumbnails.py).
    index_thumbnails: bool = True
    thumbnail_max_dim: int = 480
    thumbnail_max_per_video: int = 400
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None

    llm_model: str = "qwen/qwen3.5-27b"
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    agent_base_url: str | None = None
    agent_api_key: str | None = None


    agent_model: str = "google/gemini-3.1-pro-preview"

    # Default agent seeded at startup so SDK callers can create sessions without
    # first calling agents.create / environments.create.
    default_agent_name: str = "Video Analyst"
    default_agent_system: str = "Analyze videos and answer with citations."

    # Surface the main agent's extended-thinking/reasoning as `agent.thinking`
    # session events (with the reasoning text attached) so clients can display it.
    expose_thinking: bool = True
    # Accumulate token usage + cost (main agent LLM calls and tool LLM calls) and
    # expose it on the session resource / run.completed and per-request span events.
    track_usage: bool = True

    redis_url: str = "redis://localhost:6379/0"
    database_url: str = "postgresql://ambient:ambient@localhost:5432/ambient"
    sqlite_db_path: str = "ambient_db.sqlite"
    sqlite_collection_name: str = "video_clips"
    
    # vllm embedding client
    # embedding_model: str = "Qwen/Qwen3-VL-embedding-2B"
    # embedding_service_base_url: str = "https://infinitylogesh--embedding-service-serve.modal.run"
    # embedding_service_api_key: str = ""
    # embedding_dimension: int = 512
    # embedding_client: str = "vllm"

    # gemini embedding client
    embedding_service_api_key: str = ""
    embedding_service_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    embedding_model: str = "models/gemini-embedding-2-preview"
    embedding_dimension: int = 1536
    embedding_client: str = "gemini"

    # ---- Video index (ambient/index): segment -> caption -> embed -> search ----
    # Pluggable like the LLM/agent settings. Each *_model / *_base_url / *_api_key
    # left unset falls back to the LLM gateway (llm_*), except the embedder, which
    # falls back to the embedding_service_* / embedding_client settings above.
    index_enabled: bool = True
    index_backend: str = "auto"                 # auto | postgres | sqlite
    index_sqlite_path: str = os.path.expanduser("~/.local/share/ambient/index.sqlite")
    # Collection tables (ambient/index/tables.py): one DuckDB file per collection,
    # queried with SQL in a separate locked-down process. Needs the `index` extra.
    tables_folder: str = os.path.expanduser("~/.local/share/ambient/tables")
    tables_max_frames_mb: int = 512             # per-frame Parquet larger than this is left out
    tables_max_rows: int = 500                  # rows one query may return
    tables_query_timeout_s: float = 5.0
    tables_query_memory_mb: int = 256
    # How long a signed link to one of a collection's table files works. A caller
    # gets fresh links each time it asks for the collection's details.
    tables_link_ttl_s: int = 86400
    # A run's rows as one Parquet file: how long its link works, and the most rows in one file.
    run_export_link_ttl_s: int = 3600
    run_export_max_rows: int = 500_000
    # A collection's files are written again once its data (an indexed video, a
    # published layer) has not changed for this long. Checked on the ingest sweep.
    tables_rebuild_quiet_s: int = 180
    # Segmentation: fixed | shots | vlm (Tempora-1 or any VLM returning chunks JSON)
    segmenter: str = "fixed"
    segment_seconds: float = 45.0
    # Split segments longer than this into equal pieces that are captioned and
    # embedded on their own, so a short action inside a long step can be found.
    # None = off (keeps the segmenter's steps as they are).
    segment_max_seconds: float | None = None
    segmenter_model: str | None = None
    segmenter_base_url: str | None = None
    segmenter_api_key: str | None = None
    segmenter_instruction: str | None = None    # None -> the built-in default
    segmenter_thinking: bool = False
    segmenter_input: str = "frames"             # frames | video (video_url clip)
    segmenter_fps: float = 1.0
    segmenter_window_s: float = 180.0
    segmenter_overlap_s: float = 20.0
    segmenter_max_dim: int = 448
    segmenter_concurrency: int = 4              # tempora_modal: concurrent jobs per process
    # Tempora on GLM 5.3 Flash (SEGMENTER=tempora_glm): an OpenAI-compatible endpoint that
    # serves the fine-tuned model. Its own settings, so one engine can offer it next to
    # tempora_modal. Off until the model and key are set.
    tempora_glm_model: str | None = None
    tempora_glm_api_key: str | None = None
    tempora_glm_base_url: str = "https://api.fireworks.ai/inference/v1"
    tempora_glm_concurrency: int = 4            # requests in flight per process
    tempora_glm_decode_concurrency: int = 4     # windows decoded into sheets at once per process (CPU, memory)
    # Captioning (segments the segmenter did not caption) and roll-up summaries.
    caption_model: str | None = None
    caption_base_url: str | None = None
    caption_api_key: str | None = None
    caption_frames_per_segment: int = 8
    caption_batch_size: int = 4
    caption_max_dim: int = 512
    caption_concurrency: int = 4
    rollup_span_s: float = 300.0
    # Transcription: auto (openai-compatible STT when the video has audio) | none
    transcriber: str = "auto"
    stt_model: str = "whisper-1"
    stt_base_url: str | None = None             # None -> https://api.openai.com/v1
    stt_api_key: str | None = None              # None -> openai_api_key
    openai_api_key: str | None = None
    # Embedding: openai (any OpenAI-compatible /embeddings, e.g. OpenRouter) |
    # gemini (native embedContent) | local (sentence-transformers) | hash (tests)
    embedding_provider: str | None = None       # None -> embedding_client
    embedding_base_url: str | None = None       # None -> embedding_service_base_url
    embedding_api_key: str | None = None        # None -> embedding_service_api_key
    embedding_fps: float = 0.5
    embedding_max_frames: int = 6
    embedding_max_dim: int = 512
    embedding_batch_size: int = 8
    embedding_frames_only: bool = False
    embedding_input: str = "frames"             # frames (caption + frames) | text (caption only)
    embedding_models_file: str = os.path.join(os.path.dirname(__file__), "artifacts", "embedding_models.json")
    # Reranking (None = off): http (Cohere-style /rerank) | llm | none
    rerank_provider: str | None = None
    rerank_model: str | None = None
    rerank_base_url: str | None = None
    rerank_api_key: str | None = None
    rerank_top_n: int = 30
    search_merge_max_s: float = 30.0            # adjacent hits merge into one moment up to this length
    index_concurrency: int = 2                  # videos indexed at once per worker
    # Import cost estimates (rough; prices per million tokens unless noted)
    estimate_image_tokens: int = 258
    estimate_llm_usd_per_mtok: float = 0.30
    estimate_llm_out_usd_per_mtok: float = 1.20
    estimate_embed_image_usd_per_mtok: float = 0.45
    estimate_embed_text_usd_per_mtok: float = 0.15
    estimate_text_tokens_per_segment: int = 80
    estimate_stt_usd_per_min: float = 0.006
    # tempora_glm, per hour of video and per vote: 3 frames a second at 144 tokens each.
    estimate_tempora_glm_usd_per_hour: float = 0.23

    # Local video storage when running from source. The Docker image and installer
    # set VIDEO_FOLDER=/data/videos. Override with VIDEO_FOLDER.
    video_folder: str = os.path.expanduser("~/.local/share/ambient/videos")
    # Most disk the video files in video_folder may take, in GB (0 = no limit).
    # Past it, the files used longest ago are removed, but only ones that can be
    # fetched again: kept in object storage, or imported from a bucket or the Hub.
    video_cache_max_gb: float = 0.0
    # Disk to leave free on the volume that holds video_folder, in GB. Before a
    # video is downloaded, files used longest ago (only ones that can be fetched
    # again) are removed until the download fits with this much to spare. It
    # counts everything on the volume (Hub cache, thumbnails, tables), so it works
    # without knowing the volume's size. 0 = only make room for the file itself.
    video_cache_min_free_gb: float = 2.0
    # Clips and frames a session's agent has seen, kept so a resumed session has the
    # same media. Used when S3 isn't configured. Defaults to "session-media" next to
    # video_folder, which is /data/session-media in the Docker image.
    session_media_folder: str | None = None
    box_video_folder: str = "/tmp/videos/"
    video_clip_duration: int = 60 # secs
    video_clip_fps: int = 5
    video_clip_max_dimentions: Optional[int] = 768
    # Video-capable LLM providers cap how many video attachments a single prompt
    # may carry (observed: "At most 20 video(s) may be provided in one prompt").
    # The runner windows retained clips (plus the whole-video self-analysis block)
    # to stay under this before every completion, so a long, clip-heavy session
    # never dies with a provider HTTP 400. Keep a small margin under the real cap.
    max_clips_per_prompt: int = 18
    max_frames_per_prompt: int = 500
    # Per-request media budget defaults for endpoints vlm.fyi hasn't measured
    # (ambient/media_budget.py). Frame equivalents = images + video-clip frames;
    # 600 stays under vLLM's default decoded-media cap (~715 MB, ~720 frames).
    # Off restores the old behavior (flat 500-image trim, measured caps only lower
    # the image cap, no context sizing) as a kill switch and for A/B runs.
    media_budget_enabled: bool = True
    media_budget_frames: int = 600
    media_budget_inline_bytes: int = 27_000_000   # base64 data URLs per request

    # Server / agent API
    api_key: str = "dev-token"
    # The default key is fine on loopback (local dev). Listening on any other
    # address with it is refused at start unless this is set (ALLOW_DEFAULT_API_KEY=1),
    # e.g. for a throwaway docker compose stack on a private machine.
    allow_default_api_key: bool = False
    # Optional second key held to the public scope (ambient/server/scope.py):
    # public collections and their videos, search and sessions over them, no
    # changes. For a front end that serves people who are not admins.
    api_key_read: str | None = None
    # Secret shared with Studio for members' keys. A request for a user carries
    # their id in X-Ambient-Owner and, as its key, HMAC-SHA256(this secret, id)
    # in hex (ambient/server/auth.py). Unset: no member requests, admins only.
    member_key_secret: str | None = None
    # Whether a member's own sessions (questions about a video, chat) must run on
    # their relay, on their key. Off: they run on the server's key under the
    # daily cap, owned and kept apart all the same. Turn on once members can run
    # a relay. Agent-step sessions of a member's job always use their relay.
    member_sessions_need_relay: bool = False
    server_host: str = "127.0.0.1"
    server_port: int = 8080
    server_db_path: str = "ambient_server.sqlite"
    # A session idle this long (or older than the hard TTL) has its e2b sandbox
    # stopped and its conversation dropped from worker memory; the session stays
    # usable and its next message boots a fresh sandbox. 0 turns a test off.
    # The reaper runs every SESSION_REAP_SECONDS (0 = never). See server/reaper.py.
    session_idle_ttl_seconds: int = 30 * 60
    session_hard_ttl_seconds: int = 24 * 60 * 60
    session_reap_seconds: int = 60
    # Selects where the video tools' media ops run:
    #   "inprocess" -> ffmpeg on the host, in-process, via the range proxy
    #                  (local cached file when present, else HTTP range reads from S3/R2)
    #   "e2b"       -> media ops run in an E2B sandbox (LLM calls always stay on the host)
    sandbox_backend: str = "inprocess"
    # Self-video-analysis (the agent model views clips itself via self_focus_clip +
    # a whole-video context prefix, instead of delegating to a separate vision
    # sub-model) is ON by default whenever the agent model is vision-capable. Set
    # DISABLE_SELF_VIDEO_ANALYSIS_TOOL=1 to force the delegated (focus_clip) path.
    # See self_video_analysis_enabled().
    disable_self_video_analysis_tool: bool = False
    # When True, clip tools skip the S3 upload and leave clip_url unset so the LLM
    # payload embeds the local clip as a base64 data URL instead. Lets the core
    # agent run with no S3/R2 bucket (see notebooks/test_sdk.ipynb).
    inline_clips: bool = False

    # Bash tool: lets the agent run shell commands (ffmpeg/ffprobe, file inspection,
    # etc.). Selects the same backend as media tools — the per-session E2B sandbox
    # when active, else the HOST. SECURITY: on the host backend this executes
    # arbitrary shell with the server process's privileges and NO OS isolation, so
    # it is OFF by default; enable only when you trust the model + prompt, and
    # prefer the e2b backend for anything untrusted. Host runs get soft hygiene
    # only: a timeout, an output byte cap, cwd confinement, and process-group kill.
    enable_bash_tool: bool = False
    bash_timeout_seconds: int = 120           # per-command wall clock before SIGKILL
    bash_max_output_bytes: int = 20000        # stdout/stderr each truncated to this
    bash_cwd: str | None = None               # host working dir; None -> video_folder
    # External-video support: the agent may point the video tools at another video
    # by passing an absolute `video_path` (e.g. one it downloaded via the bash tool).
    # Paths are confined to these roots. Host paths (range proxy) are validated to
    # exist and live under a host root; box paths (e2b, inside the sandbox) are
    # prefix-checked against the box roots (existence is checked in-box). Comma-sep;
    # host roots default to [video_folder, bash_cwd, tempdir] plus any listed here.
    external_video_allowed_roots: str = ""              # extra host roots (comma-sep)
    # upload_artifact: exfiltrate a file the agent produced (in the e2b sandbox or on
    # the host) to S3 and hand back an s3:// path + presigned download URL. Available
    # whenever S3 is configured (s3_bucket set); objects are keyed under
    # artifacts/<video_id>/. Host uploads are confined to the external-video roots.
    artifact_url_ttl_seconds: int = 604800   # presigned download-URL lifetime (7d, SigV4 max)
    artifact_max_size_mb: int = 1024         # reject uploads larger than this
    sandbox_cpu_seconds: int = 600
    sandbox_memory_mb: int = 4096
    sandbox_wall_seconds: int = 1800
    e2b_template: str = "video-analysis-v1"
    # Turn budget for one user message. Session create uses this when
    # metadata.max_turns_per_run is omitted (Studio never sends it). Override
    # with MAX_TURNS_PER_RUN.
    max_turns_per_run: int = 120
    # Per-run spend caps for one user message (0 = no cap). When a run reaches one,
    # it stops dispatching tools and the agent writes its final answer from what it
    # has gathered; it is warned as it nears the cap. Normal runs use about 5-50
    # tool calls; runaway runs (e.g. the bash tool turning every image into its own
    # step) went past 150 calls and 10M input tokens. Override per session with
    # metadata.max_tool_calls_per_run / metadata.max_input_tokens_per_run.
    max_tool_calls_per_run: int = 60
    max_input_tokens_per_run: int = 0
    # Wall-clock cap for one run in seconds (0 = no cap), checked between turns.
    # Override per session with metadata.max_seconds_per_run.
    max_seconds_per_run: int = 0
    # Ceiling for runs started in the public scope (X-Ambient-Scope: public, or
    # the read key). Session metadata may lower these but not raise them; 0 lifts
    # one. Full-key callers are not held to them. See ambient/server/run_caps.py.
    public_max_turns_per_run: int = 30
    public_max_tool_calls_per_run: int = 25
    public_max_input_tokens_per_run: int = 1_500_000
    public_max_seconds_per_run: int = 300
    # Largest upload POST /v1/files accepts, in MB (0 = no cap). The body is
    # written to disk as it arrives, never held in memory.
    max_upload_mb: int = 4096
    # Where the import routes may read from. Schemes: file, s3, r2, gs, hf,
    # lerobot (a bare path and lerobot:// are local, so they need "file").
    # IMPORT_LOCAL_ROOTS, when set, confines local sources to those folders
    # (comma-separated). See ambient/server/import_sources.py.
    import_allowed_schemes: str = "file,s3,r2,gs,hf,lerobot"
    import_local_roots: str | None = None
    # Browser origins allowed to call the API cross-origin, comma-separated
    # ("*" = any). Unset: no CORS headers, so browsers on other origins are refused.
    cors_allowed_origins: str | None = None
    # Hosts an agent definition's base_url may point at, comma-separated ("*" = any).
    # Unset: only the hosts of LLM_BASE_URL / AGENT_BASE_URL. See
    # ambient/server/endpoints.py.
    agent_base_url_allowlist: str | None = None
    # Runs in flight at once, counted in Redis across workers (0 = no limit). Past
    # MAX_CONCURRENT_RUNS a new message gets 429 "busy". MAX_RUNS_PER_USER applies
    # to sessions created with metadata.user_id. See ambient/server/concurrency.py.
    max_concurrent_runs: int = 0
    max_runs_per_user: int = 1
    # ffmpeg jobs one worker process runs at once (0 = no limit); the rest wait.
    max_concurrent_media_jobs: int = 16
    # Threads each ffmpeg job may use per decoder, filter graph and encoder.
    # 0 leaves ffmpeg's default: one per CPU the host shows, which is too many
    # in a container.
    ffmpeg_threads: int = 2
    # Daily budget in USD for model calls made by agent runs and search reranking
    # (0 = no cap). At the cap, new agent runs are refused until the next UTC day;
    # search keeps working without the paid rerank step. See ambient/server/spend.py.
    daily_spend_cap_usd: float = 0.0
    # Prices for models the catalogue (artifacts/models.json) does not list, as
    # JSON: {"<model id>": {"input_per_mtok": 0.2, "output_per_mtok": 0.8}} in USD
    # per million tokens. A model with no price anywhere is costed at 0, so
    # neither the daily cap nor a job's budget counts it. See ambient/server/pricing.py.
    model_prices: str | None = None
    # Jobs (ambient/jobs, routes under /v1/jobs): one recipe run over many videos.
    # JOBS_WORKER=false keeps the routes but runs nothing in this process.
    jobs_worker: bool = True
    jobs_poll_seconds: float = 2.0
    # Most items one run may work on at once, whatever the request asks for.
    jobs_max_concurrency: int = 16
    # Manifest runs keep a record of every model call (what was sent, what came
    # back). JOB_CALL_RETENTION_DAYS is how long; 0 keeps them for good.
    job_call_retention_days: float = 30.0
    # With MAX_CONCURRENT_RUNS set, jobs leave this many run slots free for people.
    jobs_reserved_run_slots: int = 1
    # Keep one row per search and per question in the usage_events table.
    # USAGE_LOG_QUERIES=false keeps the row but leaves the query text out.
    usage_log: bool = True
    usage_log_queries: bool = True
    # Analysis-clip quality for the local (non-gemini) vision endpoint. Lower
    # fps/dimension and a size cap make each focus_clip/search_clip analysis call
    # dramatically faster on the vLLM endpoint (60s@2fps/768px≈18s vs
    # 30s@1fps/512px≈4.5s) at some loss of temporal/spatial detail. Tunable via
    # ANALYSIS_* env vars so the benchmark can sweep speed/accuracy.
    analysis_fps: int = 2
    analysis_max_dim: int = 768
    analysis_max_size_mb: int = 8

    # Fast mode (single dense-frame vision pass, no tools). Thinking is left ON by
    # default (better quality on reasoning models) with a large token budget so the
    # reasoning trace + the final answer aren't truncated. Set
    # `fast_disable_thinking=True` to instead force a direct answer (also sends
    # vLLM's `chat_template_kwargs={"enable_thinking": false}`).
    fast_max_tokens: int = 64000
    fast_disable_thinking: bool = False
    

    # Video-description generation (the high-level overview computed at ingestion).
    # Exposed as knobs; an optional faster `description_model` is the main lever
    # for trimming the description LLM call once the source download is off the
    # path. Frame count is kept at 50 (do not reduce) for description quality.
    description_max_frames: int = 50           # overview frames sent to the LLM
    description_max_dim: int = 768             # frame longest-edge for the description
    description_model: str | None = None       # None -> settings.llm_model

    # If True, the first agent run waits (bounded) for the video description to
    # land before its first LLM call, so the first answer is grounded in the
    # description. Session readiness is unaffected (still ~instant); only the first
    # run blocks. On timeout it falls back to the metadata seed + later injection.
    first_turn_wait_for_description: bool = True
    first_turn_description_timeout_seconds: int = 300

    # Background video-description ingestion. On upload we enqueue the video id
    # on a Redis stream; a per-worker consumer boots an ephemeral E2B sandbox,
    # runs get_video_description, and persists the result on the files row.
    ingest_stream: str = "ingest:video"
    ingest_group: str = "ingest-workers"
    ingest_concurrency: int = 2          # max concurrent sandbox boots per worker
    ingest_block_ms: int = 5000          # XREADGROUP block timeout
    ingest_max_attempts: int = 3         # give up (status=failed) after N tries
    ingest_stale_seconds: int = 300      # a 'processing' row older than this is reclaimable
    ingest_sweep_seconds: int = 300      # re-enqueue stuck pending/processing rows this often
    ingest_wait_timeout_seconds: int = 60   # how long a tool call waits for an in-flight job
    ingest_wait_poll_seconds: float = 1.5   # poll cadence while waiting

    # Source-video streaming (video I/O optimization): the sandbox reads the
    # source via a presigned URL with HTTP range reads instead of downloading
    # the whole file. See docs/video-io-optimizations-spec.md.
    stream_source_video: bool = True
    source_url_ttl: int = 7200                  # presigned source-URL lifetime (s)
    stream_min_bytes: int = 100 * 1024 * 1024   # below this, download instead
    overview_seek_concurrency: int = 8          # parallel seeks for overview sampling
    # Parallel S3 uploads per media command inside the box. Injected into the
    # sandbox via _media_env (the box reads UPLOAD_CONCURRENCY from os.environ), so
    # it's tunable from .env without rebuilding the template. Kept modest because
    # several media commands run concurrently per box (_MAX_CONCURRENT_CMDS): the
    # product bounds in-box threads, and too high a value exhausts them (EAGAIN /
    # "no result envelope"). 8 also stays under botocore's default pool of 10,
    # avoiding connection-pool churn.
    upload_concurrency: int = 8

    # Pre-transcoded clip tiles (removes fetch_clip latency). At ingestion the
    # whole video is transcoded once into fixed, GOP-aligned tiles at the target
    # provider quality and uploaded to S3; fetch_clip then assembles the covering
    # tiles instead of transcoding on demand. Tiles must match the provider's
    # fps/dimension or fetch_clip falls back to on-demand transcode.
    tiling_enabled: bool = True
    tile_seconds: int = 45                       # tile length (also the GOP/keyframe interval)
    tile_fps: int = 2                            # must match provider_quality_settings.fps
    tile_max_dim: int = 768                      # must match provider_quality_settings.max_dimentions
    tile_workers: int = 8                        # parallel decode ranges; set to the box vCPU count

    # YouTube URL imports. The API records the URL and the ingest worker asks an
    # ephemeral E2B sandbox to download/remux/upload it before description.
    youtube_import_enabled: bool = True
    # Cap the YouTube download height. Downstream consumers never use more than
    # 768px (tiles, description frames, provider quality caps), so 720p loses
    # nothing while downloading 3-10x less. 0 = uncapped (old behavior).
    youtube_max_height: int = 720
    youtube_max_duration_seconds: int = 3 * 60 * 60
    youtube_max_size_bytes: int = 5 * 1024 * 1024 * 1024
    youtube_download_timeout_seconds: int = 900
    # Multi-process coordination. Each worker process gets a unique id at import
    # time; the Redis ownership lease is keyed by session and stamped with it.
    worker_id: str = ""
    server_workers: int = 1
    model_definitions_file: str = os.path.join(os.path.dirname(__file__),"artifacts","models.json")
    # Per-model preferred OpenRouter upstream + image-block cap (routing + frames budget).
    openrouter_providers_file: str = os.path.join(os.path.dirname(__file__),"artifacts","openrouter_providers.json")
    # Measured per-provider limits, vendored from vlm.fyi (scripts/sync_capabilities.py).
    capabilities_file: str = os.path.join(os.path.dirname(__file__),"artifacts","capabilities.json")

@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

@dataclass
class provider_quality_settings:
    crf: Optional[int] = None
    fps: Optional[int] = 2
    max_dimentions: Optional[int] = 768
    max_size_mb: Optional[int] = None

class model_modalities(Enum):
    TEXT = "text"
    IMAGE = "image"
    VIDEO = "video"
    AUDIO = "audio"


def get_provider_quality_settings(model: str) -> provider_quality_settings:
    if "gemini" in model:
        return provider_quality_settings(max_size_mb=14)
    else:
        return provider_quality_settings(
            fps=settings.analysis_fps,
            max_dimentions=settings.analysis_max_dim,
            max_size_mb=settings.analysis_max_size_mb,
        )

# Quant/format suffixes that repackagers (unsloth, TheBloke, ...) append to a
# model name but that never appear in the catalog id. Stripped so a served quant
# resolves to its base model. GGUF `q*` is matched only in its shaped form so a
# tier like "-q3" isn't mistaken for a quant.
_QUANT_RE = re.compile(
    r"^(nvfp\d+|fp\d+|bf16|int\d+|w\d+a\d+|q\d+(?:_[a-z0-9]+)*|\d+bit|awq|gptq|gguf|ggml|exl\d*|mlx|bnb|onnx)$",
    re.IGNORECASE,
)
# Model tiers/variants that must NEVER be stripped — defense against a future
# over-broad quant pattern, so e.g. gpt-5.6-luna stays != gpt-5.6-luna-pro.
_KEEP_TOKENS = {
    "pro", "mini", "nano", "micro", "turbo", "flash", "lite", "max", "plus", "air",
    "preview", "thinking", "instruct", "chat", "base", "vl", "vision", "coder", "reasoner",
}


def _core_model_key(model: str) -> str:
    """Normalize a model id to a comparable core: drop the org prefix and any
    OpenRouter `:variant`, lowercase, read Fireworks-style `4p1` versions as `4.1`,
    and strip trailing quant/format tokens."""
    m = (model or "").strip().lower().split("/")[-1].split(":")[0]
    m = re.sub(r"(?<=\d)p(?=\d)", ".", m)
    parts = m.split("-")
    while len(parts) > 1 and _QUANT_RE.match(parts[-1]) and parts[-1] not in _KEEP_TOKENS:
        parts.pop()
    return "-".join(parts)


def match_model(model: str, model_id: str) -> bool:
    """True if `model` (e.g. a served quant like unsloth/Qwen3.8-27B-NVFP4) refers
    to the same model as the catalog `model_id` (e.g. qwen/qwen3.8-27b). Matches on
    the normalized core, so it bridges org prefix, case, quant suffix, Fireworks
    `p`-versions (deepseek-v4p1) and hyphenation (qwen-3.8 vs qwen3.8)."""
    if not model or not model_id:
        return False
    if model == model_id:
        return True
    a, b = _core_model_key(model), _core_model_key(model_id)
    return a == b or a.replace("-", "") == b.replace("-", "")


def _find_input_modalities(entries: list, model: str) -> Optional[list]:
    """First entry whose id matches `model`, returning its input_modalities (or None)."""
    for entry in entries or []:
        if match_model(model, (entry or {}).get("id")):
            mods = (entry.get("architecture") or {}).get("input_modalities", [])
            if isinstance(mods, list):
                return mods
    return None


@lru_cache(maxsize=1)
def _openrouter_catalog() -> list:
    """Live OpenRouter model catalog, fetched once (best-effort). [] on failure."""
    import urllib.request
    try:
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/models", headers={"User-Agent": "ambient"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read()).get("data", []) or []
    except Exception as e:  # noqa: BLE001 - network/parse failure is non-fatal
        log.warning("OpenRouter model catalog fetch failed: %s", e)
        return []


@lru_cache(maxsize=None)
def get_model_modalities(model: str) -> list[str]:
    """Get the input modalities for a model.

    Tries the local models file first; on a miss, falls back to the live
    OpenRouter catalog so newly-released models
    still resolve. Returns [] when nothing matches.
    """
    model_definitions = {}
    try:
        with open(settings.model_definitions_file, "r") as f:
            model_definitions = json.load(f)
    except Exception as e:
        raise Exception(f"Error loading model definitions file: {e}")

    modalities = _find_input_modalities(model_definitions.get("data", []), model)
    if modalities is None:
        modalities = _find_input_modalities(_openrouter_catalog(), model)
    modalities = modalities or []
    return [model_modalities(modality) for modality in modalities if modality in model_modalities]


def self_video_analysis_enabled(model: Optional[str] = None) -> bool:
    """Whether the agent should analyze video/clips itself (self_focus_clip + a
    whole-video context prefix) rather than delegating to a separate vision model.

    Default ON when the (agent) model is vision-capable — supports IMAGE or VIDEO
    input — and off when `DISABLE_SELF_VIDEO_ANALYSIS_TOOL` is set. `model` defaults
    to `settings.agent_model` (used for the process-global tool selection); the
    runner passes its per-session model so its behavior tracks that session's model.
    Only meaningful in agent mode — fast mode never runs the agent loop or tools.
    """
    if settings.disable_self_video_analysis_tool:
        return False
    mods = get_model_modalities(model or settings.agent_model)
    return bool(mods) and (model_modalities.IMAGE in mods or model_modalities.VIDEO in mods)


@lru_cache(maxsize=1)
def _load_openrouter_providers() -> dict:
    try:
        with open(settings.openrouter_providers_file, "r") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001 - missing/broken table -> auto-route everywhere
        return {}


def get_openrouter_route(model: str) -> dict:
    """Preferred OpenRouter upstream + image-block cap for `model`.

    Single source of truth (``artifacts/openrouter_providers.json``) for both
    request routing (``llm.get_provider_params``) and the frames-path budget
    (``media_plan``). Resolves most-specific-first: exact model id, then the
    longest family-substring key (so ``qwen/qwen3.6-35b-a3b`` overrides ``qwen``),
    then ``_default``. Always returns a dict:

        {"provider": str | None,   # None -> auto-route (no pin)
         "image_cap": int,         # max image_url blocks for this route
         "video": bool,            # True -> provider samples video_url densely (usable)
         "mapped": bool}           # False -> nothing matched (fell to _default)
    """
    table = _load_openrouter_providers()
    route = {"provider": None, "image_cap": 100, "video": False}
    route.update(table.get("_default", {}))
    m = (model or "").lower()
    if model in table:
        return {**route, **table[model], "mapped": True}
    for key in sorted((k for k in table if not k.startswith("_")), key=len, reverse=True):
        if key.lower() in m:
            return {**route, **table[key], "mapped": True}
    return {**route, "mapped": False}


settings = get_settings()
