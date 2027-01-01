# Video index: runbook

How to run the video index (ingest → segment → caption → embed → search →
agent) and drive it from scripts such as `evals/fineart/run_eval.py`. Design:
`video-index-plan.md`, `video-index-interfaces.md`, `video-index-api.md`.

## 1. Configure

Everything is pluggable through `.env` (pydantic settings, `ambient/config.py`).
The agreed setup for the FineART eval: OpenRouter for the LLMs and for Gemini
Embedding 2 (text + frames), DeepSeek Flash as the agent.

```bash
# LLM gateway: captions, roll-ups, the VLM segmenter, the agent
LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_API_KEY=...
LLM_MODEL=<deepseek flash slug on OpenRouter>
AGENT_BASE_URL=https://openrouter.ai/api/v1
AGENT_API_KEY=...
AGENT_MODEL=<deepseek flash slug on OpenRouter>

# Embeddings: OpenAI-compatible /embeddings, joint text + frames per segment
EMBEDDING_PROVIDER=openai
EMBEDDING_BASE_URL=https://openrouter.ai/api/v1
EMBEDDING_API_KEY=...
EMBEDDING_MODEL=google/gemini-embedding-2
EMBEDDING_DIMENSION=1536          # MRL truncation; keep <= 2000 for pgvector HNSW

# Index
SANDBOX_BACKEND=inprocess         # media read on this host (no e2b / S3 needed)
INDEX_BACKEND=auto                # postgres if pgvector is available, else sqlite
SEGMENTER=fixed                   # default for new collections; vlm | shots
TRANSCRIBER=none                  # FineART has no audio; auto = OpenAI-compatible STT
INGEST_CONCURRENCY=6              # stream messages handled at once per worker
INDEX_CONCURRENCY=6               # videos indexed at once per worker
```

Tempora-1 on Modal (the video-chunker app; not OpenAI-compatible): set the
collection's `"segmenter": "tempora_modal"` and

```bash
SEGMENTER_BASE_URL=https://<modal app>.modal.run   # POST /chunk_async, GET /job/<id>
SEGMENTER_API_KEY=<bearer token>
SEGMENTER_CONCURRENCY=4                            # the deployment serves 4 requests at once
```

Videos over 3 minutes are cut into 3-minute windows with 20 s overlap and
stitched. The video's `task` metadata is sent as the endpoint's `task` field
(and as a `Task:` line for the generic `vlm` segmenter). If the segmenter
fails, the video falls back to fixed segments and the file row records
`index_segmenter_fallback`.

Tempora on GLM 5.3 Flash (an OpenAI-compatible endpoint, e.g. Fireworks): set the
collection's `"segmenter": "tempora_glm"` and

```bash
TEMPORA_GLM_MODEL=accounts/<account>/models/<model>   # the fine-tuned model's id
TEMPORA_GLM_API_KEY=<key of the account that serves it>
TEMPORA_GLM_BASE_URL=https://api.fireworks.ai/inference/v1   # the default
TEMPORA_GLM_CONCURRENCY=4                             # requests in flight per process (raise it: a slot is held
                                                      # only while the model answers, ~10 s)
TEMPORA_GLM_DECODE_CONCURRENCY=4                      # windows decoded into sheets at once (CPU and memory)
```

- **Request:** the engine builds the request itself: frames at 3 fps tiled into time-stamped
  contact sheets, exactly as in training. It needs PyAV (the `index` extra).
- **Instruction:** always the wording the model was trained with; a collection's
  `segment_instruction` is not sent.
- **`segment_return`** (true | false, default true): one rule of that wording is changed and
  the task line gets an ending (a video with no task gets that ending as its task line), so
  a robot arm's return to rest is its own segment. With the
  trained wording the model stops at the last manipulation, and the caption model fills the
  seconds after it. Set false for the wording WGO was scored with.
- **Output:** a label and a one-sentence caption per segment. It does not read on-screen text.
- **Long videos:** over 2 minutes they are sent as 2-minute windows with 20 s overlap and stitched.
- **`segment_task`** (off | metadata | auto): the one-line task it is given. `auto`, its
  default, uses the video's `task` metadata, else writes one from 16 frames with the
  caption model. A written task is kept on the video as `index_segment_task`.
- **`segment_task_fields`** (list of metadata fields, default the video's `task`): what that
  line is made of. `["task", "task_instructions"]` sends "Prepare cappuccinos: grind the beans,
  ...": the first field as it is, the rest after a colon, with notes about filming ("Record
  with your phone turned sideways") left out. LeRobot imports keep each episode's text fields
  (instructions, category, country, ...) on its videos, and the import preview shows the
  first episodes' fields so the line can be checked before importing. On 10 wake-egocentric
  videos the title plus instructions named steps better than the title alone (9 to 4 at the
  moments where they differed).
- **`segment_votes`** (1 | 3): with 3, each window is sent three times with the frames
  shifted by 0.1 s and the answers are voted into one. More names come out right, at
  three times the cost.
- **Cost:** about $0.23 per hour of video per vote (`ESTIMATE_TEMPORA_GLM_USD_PER_HOUR`).

Optional per stage (each falls back to `LLM_*`): `SEGMENTER_MODEL`,
`SEGMENTER_BASE_URL`, `SEGMENTER_API_KEY`, `SEGMENTER_INPUT=frames|video`,
`SEGMENTER_FPS`, `CAPTION_MODEL`, `CAPTION_BASE_URL`, `CAPTION_API_KEY`,
`CAPTION_FRAMES_PER_SEGMENT`, `RERANK_PROVIDER=http|llm`, `RERANK_MODEL`, ...
Embedding frame sampling: `EMBEDDING_FPS` (0.5), `EMBEDDING_MAX_FRAMES` (6),
`EMBEDDING_MAX_DIM` (512).

Check the config before any large run (costs a fraction of a cent):

```bash
uv run python -m ambient.index.check
```

It calls the caption LLM with two frames and embeds a text+frames document,
printing hosts, models, dimensions and a similarity sanity check.

### Storage

- **Postgres** needs pgvector. `docker-compose.yml` now uses
  `pgvector/pgvector:pg16` (same major as before, so the data volume carries
  over); recreate the container to pick it up. Keyword search uses ParadeDB
  `pg_search` (real BM25) when installed, else `ts_rank_cd` (logged at startup).
- **SQLite** (`INDEX_BACKEND=sqlite`, `INDEX_SQLITE_PATH`) has real BM25 (FTS5)
  and exact vector search; fine for a single host and for the eval.
- With `INDEX_BACKEND=auto`, a Postgres without pgvector falls back to SQLite.

## 2. Run the server

```bash
docker compose up -d postgres redis
uv sync --extra e2b --extra index --extra youtube --group mcp
uv run python -m ambient.server          # http://127.0.0.1:8080, x-api-key: dev-token
```

Indexing runs in the server's ingest worker (Redis stream). Imports are queued
from the API process.

## 3. Drive it over REST (what run_eval needs)

All requests carry `x-api-key: <API_KEY>`.

**Collection** (holds the indexing recipe):

```bash
POST /v1/collections
{"name": "fineart", "index": {"segmenter": "vlm",
  "segment_instruction": "Split the episode into the robot's manipulation steps..."}}
```

`index` keys: `segmenter` (fixed | shots | vlm | tempora_modal | tempora_glm),
`segment_seconds`, `segment_instruction`, `segment_thinking`, `segment_fields`,
`segment_task`, `segment_task_fields`, `segment_votes`, `segment_return`, `transcribe`, `embedding_provider` (openai | openrouter | gemini | local | hash),
`embedding_model`, `embedding_dimensions`, `embedding_input` (frames | text),
`embedding_frames_only`, `rerank_provider`, `rerank_model`. Omitted keys take the server defaults. A
`default` collection always exists.

**Import** a local LeRobot dataset (or `hf://datasets/org/name`, `s3://...`,
`file:///dir`). Always dry-run first for the estimate:

```bash
POST /v1/imports
{"uri": "lerobot:///abs/path/evals/fineart/data", "collection_id": "fineart",
 "options": {"episodes": [522, 530, ...], "cameras": ["cam_high", "cam_left_wrist"]},
 "dry_run": true}
# -> {"status": "estimated", "counts": {"listed": 240}, "estimate": {"cost_usd": ..., "breakdown": {...}}}

POST /v1/imports   (same body, "dry_run": false, "max_cost_usd": 10)
GET  /v1/imports/{id}   # poll until status == "completed"
# counts: listed, queued, skipped_duplicate, skipped_in_flight, failed_to_queue, indexed, failed, indexing
```

Each (episode, camera) becomes one video with metadata
`{"dataset", "episode_index", "camera", "task"}`. A local LeRobot root only
yields episodes whose mp4 is on disk. Video ids are stable per
(collection, source), so the same episode imported into two collections (for
example `fixed` vs `vlm` segmentation) gives two independent videos.

**Or upload** files one by one (multipart; `metadata` and `index` are JSON
strings):

```bash
POST /v1/files  file=@ep522_cam_high.mp4  collection_id=fineart
                metadata='{"episode_index": 522, "camera": "cam_high", "task": "..."}'
GET  /v1/files/{id}     # index_status: pending | processing | ready | failed; index_stages per stage
```

Uploads into a non-default collection get an id scoped to that collection, so
the same bytes in two collections are two videos. Re-uploading the same bytes
with different metadata, or after a failed index, re-indexes it.

**Search** (q01–q07):

```bash
POST /v1/search
{"query": "closing a zip bag", "collection_id": "fineart", "k": 10,
 "filter": {"camera": "cam_high"}}            # optional exact-match metadata filter
# -> {"data": [{"moment_id": "vid_x@31.0-44.0", "video_id": "vid_x", "start": 31.0, "end": 44.0,
#               "score": ..., "label": ..., "caption": ...,
#               "metadata": {"episode_index": 522, "camera": "cam_high", "task": "..."},
#               "why": {"bm25_rank": 2, "joint_rank": 1}}], "pending_files": 0}
```

Map a moment to the scorer's `{episode_index, start, end}` with
`metadata.episode_index`, `start`, `end`. Both cameras of an episode are
separate videos: filter by camera, or dedupe by episode. `"rerank": true` uses
the configured reranker (none by default).

**Segments** of one video (q09 step breakdown, the pipeline's own output):

```bash
GET /v1/collections/{id}/videos            # video_id + metadata for every file
GET /v1/files/{video_id}/segments?level=0  # [{start, end, label, caption, ...}]
```

Levels: 0 = segments, 1 = ~5 min spans (long videos only), 2 = whole-video summary.

**Agent over the collection** (q08, q10):

```bash
POST /v1/sessions {"resources": [{"type": "collection", "collection_id": "fineart"}]}
GET  /v1/sessions/{id}                     # wait for status "idle"
POST /v1/sessions/{id}/events {"events": [{"type": "user.message", "content": "..."}]}
GET  /v1/sessions/{id}/events/stream       # SSE; the answer is the last agent.message;
                                           # stop at session.status_idle
```

The collection agent has `search_moments`, `list_videos`, `get_segments` plus the
usual pixel tools (`focus_clip`, `grab_frames`, ...), each taking a `video_id`.
Answers cite moment ids. Several `{"type": "file"}` resources also make a
multi-video session.

**Other**: `GET /v1/moments?id=<moment_id>` (segments, neighbours),
`GET /v1/moments/frames?id=<moment_id>&n=8`, `GET /v1/files/{id}/transcript`,
`PATCH /v1/collections/{id}` (`"reindex": true` to apply a new recipe),
`POST /v1/collections/{id}/reindex`.

## 4. MCP

```bash
uv run --group mcp python integrations/mcp_ambient.py --server http://127.0.0.1:8080
uv run --group mcp python integrations/mcp_ambient.py --local   # no server, SQLite index
```

Tools: `search_moments`, `inspect_moment`, `get_frames`, `get_transcript`,
`ingest_video`, `get_index_status`, `list_collections`, `list_videos`,
`analyze_video`; resource `ambient://manual`.

## 5. Throughput and cost notes

- Fixed segmentation: one batched caption call per 4 segments, ~6 frames per
  segment embedded. VLM segmentation: one call per 3-minute window at 1 fps
  (`SEGMENTER_FPS`), and captions come from the segmenter.
- In the smoke run a FineART episode (70–100 s) indexed in ~9 s with fixed
  segments and ~43 s with the VLM segmenter (DeepSeek Flash, frames at 1 fps);
  raise `INDEX_CONCURRENCY` / `INGEST_CONCURRENCY` for 240 videos.
- The import estimate is rough (token-based, prices in `ESTIMATE_*` settings).

## 6. Known limits (first cut)

- Imports queue from the API process; an API restart mid-import stops queueing
  (already-queued videos still index). Re-POST the import: indexed videos are
  skipped as duplicates.
- `reindex` reruns the whole pipeline (no stage-only reruns yet).
- Uploads still run the old description job alongside the index job; the index
  summary fills `description` only when none exists.
- Transcription chunking for audio over 24 MB is not built.

## Importing an open dataset

`datasets/open_datasets.json` lists the open datasets worth importing, with the
licence, attribution, source and sample questions each collection should carry.
`scripts/import_open_dataset.py` uses it against a running engine
(`AMBIENT_URL`, `AMBIENT_API_KEY`). Run it from a workstation pointed at the
engine you want the videos in.

```bash
uv run python scripts/import_open_dataset.py list
# What it would bring in and cost. Saves nothing, costs nothing.
uv run python scripts/import_open_dataset.py estimate comma2k19 --uri file:///data/comma2k19
# Start it. The engine refuses when its estimate is over the cap.
uv run python scripts/import_open_dataset.py import comma2k19 --uri file:///data/comma2k19 --max-cost-usd 20
uv run python scripts/import_open_dataset.py status comma2k19
# After checking search results and the licence:
uv run python scripts/import_open_dataset.py publish comma2k19 --checked
```

The collection is created private. `publish` refuses while videos are still
indexing or have failed, when nothing was indexed, when no licence is recorded,
and without `--checked`. Try a small `--limit` first to see the real cost per
hour before a full import.
