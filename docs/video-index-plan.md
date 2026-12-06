# Video index, search and MCP: implementation plan

Status: agreed design, ready to start. Source: the whiteboard
"Ambient: the Pareto feature set" and its comment threads (2026-12-06),
plus the competitor teardown in `reports/Video AI data platforms teardown.md`.

## Goal

Ambient can already answer questions about one video by inspecting its pixels.
This plan adds a library around that:

1. **Ingest and index.** Videos arrive from many sources. Each is segmented,
   captioned, transcribed and embedded once, then stored.
2. **Search.** Find candidate moments across a collection with hybrid retrieval.
3. **Analysis.** The Ambient agent, or any MCP client, searches, then inspects
   the candidates with the existing pixel tools, then answers with citations.
4. **MCP for local agents.** The same tools are available to Claude Code, Codex
   or any other agent, either against the server or fully locally.
5. **Watcher (later).** Live video flows into events of interest, which trigger
   alerts and webhooks and are saved for later retrieval.

The core idea is to **retrieve first, then inspect**. The index only has to
suggest candidates cheaply. `search_clip`, `focus_clip` and `grab_frames` then
check the pixels and supply the citations.

## Agreed decisions

| Topic | Decision |
|---|---|
| Unit of retrieval | A moment id, `vid@start-end` (seconds). Every result and citation uses it. |
| Segmentation | Pluggable `Segmenter`: **Fixed** (45 s, matching the existing tiles; the default), **Tempora-1 or a similar VLM**, **Shots** |
| Tempora instruction | A server default instruction. Overridden per collection and again per ingest. |
| Tempora thinking | **Off** by default. Overridden per collection and again per ingest. |
| Captioning | Always captioned. If the segmenter already returns captions (Tempora with a `caption` field), the captioner is skipped. |
| Transcription | Run whenever there is an audio track (faster-whisper with word timestamps), then slice the transcript per segment |
| Embeddings | One **joint** vector per segment from caption text + video (frames or clip) in a single interleaved call. An optional frames-only vector guards against the caption text dominating. |
| Embedding / rerank providers | **Pluggable, like the LLM/agent config:** any provider and model, set by `EMBEDDING_*` / `RERANK_*` settings. Default is EmbeddingGemma 2 (open, runs locally); Gemini Embedding 2 is the hosted option. See §3a. |
| Retrieval | Filter first, then **BM25** (caption + transcript + on-screen text) and the **joint vector**, fused by RRF (k = 60). The frames-only vector becomes a third RRF input only if the eval shows it helps. Rerank is optional. |
| Rerank default | Off for MCP (the calling agent reranks and inspects). On for the plain search API. |
| Storage | Store pointers, not clips. The range proxy and tiles already cut clips on demand. |
| MCP | **B (tools over HTTP to the server)** and **C (fully local, no server)** are both built now, with identical tool names |
| Connectors | Upload and YouTube (both exist), S3/GCS/R2 prefixes, HF datasets including LeRobot, MCAP/ROS bags. Live RTSP/HLS comes later with the Watcher. |
| Watcher | Kept out of the first cut. Segments are append-only so live input can be added later without a schema change. |

## Architecture

```
Connectors ──► Ingestion ─────────────────────────────────────────────► Persist
               Segment ─► Caption (skip if segmenter gave one) ─┐
                  │                                             ├─► Joint embed (caption + frames) ─┐
                  └──────────── frames ─────────────────────────┘   [opt] frames-only embed ─────────┤
               Transcribe ─► slice per segment ─────────────────────► BM25 text ─────────────────────┴─► segments rows

Query ─► Filter (collection, video ids, time, metadata)
      ─► [ BM25 | joint vector | (frames-only vector) ] ─► RRF ─► (rerank) ─► moments
         embedder + reranker = any provider/model (§3a)
                                                                               │
Ambient agent / MCP client ◄── loop: search → inspect (search_clip, focus_clip, grab_frames) → search again
```

The arrow from retrieval to the agent is a loop, not a one-way pipe: the agent
calls search as a tool, inspects the results, and searches again.

## 1. Connectors

### Interface

```python
class Connector(Protocol):
    scheme: str                      # "s3", "gs", "r2", "hf", "mcap", "file", "youtube"
    def list(self, uri: str, filters: ImportFilters) -> Iterator[SourceRef]: ...
    def open(self, ref: SourceRef) -> SourceHandle: ...   # local path, presigned URL, or byte-range reader
```

Each `SourceRef` becomes a `files` row (`source_type`, `source_uri`, `etag` or
content hash, plus metadata) and is enqueued on the existing Redis ingest
stream. Everything downstream stays unchanged.

- **Dedupe** on URI plus etag or content hash, so re-importing a prefix only
  picks up new files. This extends the content-addressed id used today for
  YouTube.
- **Bulk import:** `POST /v1/imports {uri, collection, filters, limit}` returns
  an import id with progress counts (`listed`, `queued`, `indexed`, `failed`).
  It extends today's single-video `POST /v1/files/import`, which currently
  accepts only `source_type="youtube"`.
- **Cost estimate before any spend:** listed minutes × the per-minute rates of
  segmentation, captioning, transcription and embedding. Ties into the budget
  cap.

### Sources

| Source | How | Notes |
|---|---|---|
| Upload / local file | exists | Local mode reads in place |
| YouTube / URL | exists (`/v1/files/import`) | |
| S3 / R2 prefix | list the prefix with a glob filter. Read in place: the range proxy already range-reads S3/R2. | Credentials per collection |
| GCS prefix | S3-compatible interop, or copy once | |
| HF datasets `hf://datasets/org/name` | `huggingface_hub`, with a token for gated sets. Plain mp4 files are read directly. | Uses the HF cache locally |
| LeRobot v2.1 | one mp4 per episode per camera → one video | Each episode's task text becomes metadata |
| LeRobot v3 | episodes packed into chunked mp4s, with offsets in parquet metadata → one *video span* per (episode, camera) | Needs span-aware video ids |
| MCAP / ROS bags | ffmpeg extracts the image or H.264 topics into one mp4 per camera, aligned to log time | Store the topic name |
| Live RTSP / HLS | later, with the Watcher | |

**Metadata passthrough:** episode, camera, task, topic, folder path and dataset
row fields become filterable fields on segments, so a search can be limited to
"only wrist camera, only failed episodes". The LeRobot task text is also a good
default Tempora instruction for that dataset.

## 2. Segmentation

```python
class Segmenter(Protocol):
    name: str                         # "fixed" | "shots" | "tempora"
    def segment(self, video_id: str, *, instruction: str | None,
                fields: list[str], thinking: bool) -> list[Segment]: ...

@dataclass
class Segment:
    start: float; end: float
    label: str | None = None
    caption: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)   # on_screen_text, objects, ...
```

- **Fixed (default):** 45 s windows that line up with the existing tiles
  (`tile_seconds=45`, `tile_fps=2`, `tile_max_dim=768`). These segments cost
  nothing to compute and match how clips are already fetched.
- **Shots:** PySceneDetect boundaries, run as sub-spans inside a tile.
- **Tempora-1 or a similar VLM:** any endpoint that returns
  `{"chunks":[{"start","end","label", ...fields}]}`. Tempora-1 is served with
  vLLM (open weights at `ambient-intelligence-labs/tempora-1`); a hosted VLM
  such as Gemini, given the same JSON schema, is the fallback.
  - Config: `SEGMENTER=fixed|shots|tempora`, `SEGMENTER_BASE_URL`,
    `SEGMENTER_MODEL`, `SEGMENTER_INSTRUCTION`, `SEGMENTER_THINKING=false`.
  - Precedence (most specific wins): per-ingest override
    (`segment_instruction`, `segment_thinking` on the import or `ingest_video`
    call) → the collection's setting → server default.
  - Requested fields by default: `label`, `caption`, `on_screen_text`.
  - **Windowing:** the model takes at most 540 frames at 3 fps, about 3 minutes
    per call. Long videos are processed in 3-minute windows that overlap by
    about 20 s. At each seam, segments with high IoU and a matching label are
    merged.
  - **No audio input:** the transcript still runs. Putting the window's
    transcript into the instruction text is an experiment, not a default.
  - **Granularity:** benchmark segments average about 6 s. Keep two levels:
    Tempora events (fine), rolled up into spans of roughly 1–5 minutes with a
    summary (coarse).
  - Cost (as the Tempora-1 post states it): about $0.04/hr of video with
    thinking off and $0.10/hr with it on, on one H200.

**Default instruction (draft):**

> Split the video into contiguous segments wherever the activity, scene, topic
> or speaker changes. Every second belongs to exactly one segment. For each
> segment give a short label, a one-sentence caption of what is visible
> (people, objects, actions), and any on-screen text.

**Output validation (applies to every segmenter):**
1. Sort the segments and clip them to the video's duration.
2. Drop segments shorter than 0.5 s and resolve overlaps.
3. Fill any gaps with unlabelled segments, so every second is indexed.
4. If the output can't be parsed, or the call fails, fall back to Fixed.

## 3. Captioning, transcription, embeddings

- **Captions.** Used when the segmenter gives none (Fixed, Shots). Send 4–6
  segments per VLM call to cut cost. Captions are then rolled up into about
  5-minute spans and a whole-video summary. Today's
  `get_video_description` output becomes the top level and continues to seed
  sessions as it does now.
- **Transcript.** `get_video_description` only has a stub today
  (`_TRANSCRIPT = None`). Replace it with faster-whisper at word level, then
  slice the words into the segments' windows. That per-segment slice is what
  makes text search work for speech-heavy video.
- **BM25 text** is `label + caption + on_screen_text + transcript slice`. It is
  indexed lexically and not embedded.
- **Joint embedding:** one interleaved call per segment, with
  `label + caption` (kept short, because text shares the token budget with the
  frames) plus the segment's frames, or the clip itself when the provider
  takes video. This step needs the caption, so it runs after captioning.
  - Frame budget: EmbeddingGemma 2 defaults to about 32 frames, so a 45 s
    segment is sampled at 0.5 fps or the frame cap is raised. Gemini
    Embedding 2 takes about 120 s of video, and Tempora's ~6 s segments fit
    anywhere. The limits come from the model's capability entry (§3a), not
    hard-coded numbers.
- **Frames-only embedding (optional, `EMBEDDING_FRAMES_ONLY=true`):** the same
  model with no text. Only used if the eval shows it adds recall.
- If the configured embedder cannot take images or video, the joint vector
  falls back to a text-only embedding of the caption and the visual signal is
  off. This mirrors how `tools/__init__.py` picks `grab_frames` or
  `annotate_frames` from the agent model's modalities.

### 3a. Pluggable embedding and reranking

These follow the same pattern as the existing LLM and agent settings
(`llm_model` / `llm_base_url` / `llm_api_key`, `agent_model` / …), so any
provider and model can be dropped in from `.env`.

```python
# ambient/config.py
embedding_provider: str = "local"            # local | openai | gemini | vertex | voyage | jina | cohere
embedding_model: str = "google/embeddinggemma-2"
embedding_base_url: str | None = None        # OpenAI-compatible servers (vLLM, TEI, gateways)
embedding_api_key: str | None = None
embedding_dimensions: int | None = None      # MRL truncation, when the model supports it
embedding_fps: float = 0.5
embedding_frames_only: bool = False

rerank_provider: str | None = None           # None = off | local | cohere | jina | voyage | openai | llm
rerank_model: str | None = None
rerank_base_url: str | None = None
rerank_api_key: str | None = None
rerank_top_n: int = 30
```

Each setting can be overridden per collection, as the segmenter is.

```python
class Embedder(Protocol):
    info: EmbeddingModelInfo        # modalities, dims, max_frames, max_video_s, max_tokens, interleaved
    def embed_documents(self, items: list[MMDoc]) -> list[list[float]]: ...   # MMDoc = text + frames | clip
    def embed_queries(self, texts: list[str]) -> list[list[float]]: ...

class Reranker(Protocol):
    def rerank(self, query: str, candidates: list[MomentDoc], top_n: int) -> list[Scored]: ...
```

- **Adapters.** Each provider gets a small adapter that maps the request onto
  its API:
  - `local`: sentence-transformers in-process. EmbeddingGemma 2 by default;
    any open checkpoint works.
  - `openai`: the standard `/v1/embeddings`. This covers vLLM, TEI and most
    gateways for text, plus vLLM's multimodal embedding input.
  - `gemini` / `vertex`: `embedContent` with interleaved parts.
  - `voyage`, `jina`, `cohere`: their multimodal embedding APIs.
- **Rerankers.** The Cohere-style `/rerank` shape is shared by Cohere, Jina,
  Voyage, vLLM and TEI, so one adapter covers most of them. `local` runs a
  cross-encoder in-process. `llm` reuses the existing LLM gateway (the same
  base URL and key as the agent) to rerank listwise, with a few frames per
  candidate when the model is vision-capable.
- **Capabilities.** An `embedding_models.json` file next to
  `artifacts/models.json` records each model's modalities, dimensions, frame
  and video limits, token limit, and query/document prompts or `task_type`.
  Unknown models fall back to text-only with a warning. This mirrors
  `get_model_modalities`.
- **Query vs document.** Asymmetric models get their own prompts or task types
  per side (for example Gemini's `RETRIEVAL_QUERY` / `RETRIEVAL_DOCUMENT`).
  The adapter handles this.
- **Same model on both sides.** Every vector stores `model` and `dims`, and a
  collection pins one embedding model. Queries are embedded with the
  collection's model. Changing a collection's model starts a background
  re-embed job, and search keeps using the old vectors until it finishes.
- **Batching, retries and cost.** Adapters batch documents, reuse the existing
  retry policy for 408/429/dropped connections, and report token and
  per-call usage into the same cost accounting the runner keeps.

## 4. Persistence

Postgres needs pgvector and a real BM25. Plain `ts_rank` has no IDF, so it is
not BM25. Use ParadeDB `pg_search` (or VectorChord-BM25) on the server; SQLite
FTS5's `bm25()` covers local mode. Change the `postgres:16` image in
`docker-compose.yml` to one that ships both extensions, for example
`paradedb/paradedb`, or `pgvector/pgvector:pg16` plus the BM25 extension.

```sql
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE collections (
  id TEXT PRIMARY KEY,
  payload_json JSONB NOT NULL,          -- name, segmenter, instruction, thinking, credentials ref
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);

CREATE TABLE segments (
  id BIGSERIAL PRIMARY KEY,
  video_id TEXT NOT NULL,
  collection_id TEXT,
  level SMALLINT NOT NULL,              -- 0 = event/segment, 1 = ~5 min span, 2 = whole video
  start_s REAL NOT NULL, end_s REAL NOT NULL,
  label TEXT, caption TEXT, transcript TEXT,
  meta JSONB NOT NULL DEFAULT '{}',     -- episode, camera, task, topic, on_screen_text, ...
  bm25_text TEXT                        -- label + caption + on_screen_text + transcript
);
CREATE INDEX ON segments USING bm25 (id, bm25_text) WITH (key_field = 'id');   -- pg_search
CREATE INDEX ON segments (collection_id, video_id, start_s);

-- Vectors live in their own table, so any provider/model/dimension can be
-- plugged in and several can coexist during a re-embed.
CREATE TABLE segment_embeddings (
  segment_id BIGINT NOT NULL REFERENCES segments(id) ON DELETE CASCADE,
  kind  TEXT NOT NULL,                  -- 'joint' | 'frames'
  model TEXT NOT NULL,                  -- e.g. 'google/embeddinggemma-2', 'gemini-embedding-2'
  dims  INT  NOT NULL,
  emb   vector NOT NULL,                -- dimension-free column
  PRIMARY KEY (segment_id, kind, model)
);
-- One partial HNSW index per (model, dims) actually in use, created when a
-- collection first pins that model:
-- CREATE INDEX ON segment_embeddings USING hnsw ((emb::vector(768)) vector_cosine_ops)
--   WHERE model = 'google/embeddinggemma-2' AND kind = 'joint';
```

- The `files` row records the indexing run that produced it: segmenter, model,
  instruction, thinking flag, the embedding models, and a status per stage
  (`segments_status`, `captions_status`, `transcript_status`,
  `embeddings_status`, alongside the existing `tiles_status`). One failed
  stage is retried on its own, and search can warn when a collection mixes
  segmentations.
- Segments are append-only per video, so the Watcher can add them as live
  windows close.

### Storage interface (shared by server and local)

```python
class SegmentIndex(Protocol):
    def upsert_segments(self, video_id: str, segs: list[SegmentRow]) -> None: ...
    def search(self, q: SearchQuery) -> list[Moment]: ...
    def get_moment(self, moment_id: str) -> MomentDetail: ...
```

- Server: Postgres, pgvector and `tsvector`.
- Local (C): SQLite, FTS5 and sqlite-vec.

The ingestion code is the same for both.

## 5. Search

1. **Filter:** collection, video ids, time range, metadata (`meta @> ...`).
2. **Retrievers**, each returning its top-k (k ≈ 50):
   - BM25 over `bm25_text`;
   - the joint vector, with the query embedded by the collection's embedder
     (`embed_queries`);
   - the frames-only vector, only if enabled.
3. **RRF fusion**, `score = Σ 1/(60 + rank_i)` (Cormack et al., SIGIR 2009).
   Once there is a labelled query set, try a tuned weighted sum of normalised
   scores (Bruch et al., TOIS 2023).
4. **Merge** adjacent or overlapping hits from the same video into one moment span.
5. **Rerank (optional):** the configured `Reranker` (§3a) over the fused
   top-N. Default off for MCP, on for the plain API.
6. **Return** moments: `{moment_id: "vid@12.0-57.5", score, label, caption,
   transcript_snippet, why: {bm25_rank, joint_rank, frames_rank, rerank_score}, meta}`.

## 6. Agent and MCP

### Tools (identical names in B and C)

| Tool | Purpose |
|---|---|
| `search_moments(query, collection?, video_ids?, filters?, k?)` | Hybrid search. Returns moments. |
| `inspect_moment(moment_id, question)` | VLM over that window (wraps `search_clip` / `focus_clip`) |
| `get_frames(moment_id, n?)` | Frames as images (wraps `grab_frames`) |
| `get_transcript(moment_id)` | The transcript slice |
| `ingest_video(uri, collection?, segment_instruction?, segment_thinking?)` | Any connector URI |
| `analyze_video(...)` | Keep the existing one-shot delegate (option A) |
| resource `ambient://manual` | How to use the tools: search, then inspect, then cite `vid@start-end` |

- **B, tools over HTTP:** the MCP server is a thin client of `/v1` search,
  ingest and inspect endpoints.
- **C, fully local:** `ambient-mcp --local` imports the same tool functions
  in-process, uses `SegmentIndex` on SQLite with local ffmpeg, and calls LLMs
  with the user's own key. Embeddings and Whisper run locally. The default
  segmenter is Fixed or Shots, because a 27B Tempora model is heavy on a laptop
  (it may fit with 4-bit MLX on a Mac with 32 GB or more). Tempora is available
  as an optional remote endpoint.
- The Ambient server agent gets `search_moments` as a tool, so a session can
  cover several videos or a whole collection.
- Citations: every answer cites moment ids, and a coverage % (the share of
  claims backed by an inspected moment) is reported.

## 7. Watcher (later, not in the first cut)

Live RTSP/HLS goes into rolling windows. Each window is segmented, captioned and
appended to the index. Standing queries are matched against new segments; a
match fires an alert or webhook, and the segments stay available for retrieval.
It reuses everything above.

## Build order

| # | Milestone | Est. | Done when |
|---|---|---|---|
| 1 | pgvector image, `collections` and `segments` schema, `SegmentIndex` (Postgres), Fixed segmenter from tiles, per-stage statuses | 1 w | Ingesting a video writes level-0 rows |
| 2 | Captions (batched) + roll-ups, faster-whisper transcript sliced per segment, BM25 index | 1 w | Rows have caption, transcript and `bm25_text`; BM25 query works |
| 3 | Pluggable `Embedder` (`local` EmbeddingGemma 2 + `gemini` + `openai` adapters), `embedding_models.json`, joint embeddings, `segment_embeddings` | 1.5 w | Switching `EMBEDDING_PROVIDER` re-embeds a collection |
| 3b | Search: filter, BM25 + joint vector, RRF, span merge; pluggable `Reranker` (`cohere`-style, `local`, `llm`); `POST /v1/search` | 1 w | Top-k moments for a query over a collection, with or without a reranker |
| 4 | MCP tools (B), `ambient://manual`, `search_moments` in the server agent, multi-video sessions | 1.5 w | Claude Code answers across a collection with `vid@start-end` citations |
| 5 | Connectors: S3/R2/GCS prefixes, HF + LeRobot, `POST /v1/imports` with a cost estimate | 1.5 w | Import an HF LeRobot dataset by URI |
| 6 | Tempora segmenter: windowing, seam stitching, validation, precedence of instruction and thinking | 1 w | `SEGMENTER=tempora` indexes a long video end to end |
| 7 | Eval set (about 50 labelled queries) to decide on the frames-only vector, the reranker default and RRF vs weighted fusion | 1 w | Recall@10 and MRR reported for each setting |
| 8 | Local mode C: SQLite, FTS5 and sqlite-vec `SegmentIndex`, `ambient-mcp --local` | 2 w | Same tool calls work with no server |
| 9 | MCAP / ROS bag connector | 1 w | Camera topics indexed with log-time alignment |
| — | Watcher, rerank model, face library, exports | later | |

Milestones 5 and 6 can run in parallel with 3 and 4, as can 7 and 8.

### End-to-end goal: the FineART eval (`evals/fineart/`)

A fixed target for the whole pipeline (import → segment → caption → embed →
search → agent): 120 episodes of `lerobot/FineART`, two cameras, 10 queries
with soft ground truth from the dataset's subtask labels. `score.py` scores a
`predictions.json`; `run_eval.py` (import the subset, run the queries, write
predictions) is still to be written and depends on milestones 1–5. See
`evals/fineart/README.md`.

What it requires of the pipeline: the HF connector must pass `episode_index`
and `camera` through as segment metadata, so moments map back to episodes.
FineART stores one mp4 per episode per camera, so it does not need span-aware
video ids. It complements, not replaces, the retrieval eval in milestone 7.

## Open questions

1. **Fixed segment length:** keep 45 s, matching the tiles, or go shorter
   (for example 15 s sub-windows inside each tile)?
2. **Caption model and budget:** which VLM, and what cost per hour of video is
   acceptable?
3. **What "offline" means for C:** no Ambient server, or no network at all? The
   second needs a local VLM for captioning and inspection.
4. **Collections:** a first-class object, as in the schema above, or just a tag?
5. **Default reranker:** none, a local cross-encoder, or `llm` via the gateway?
   Decide after the eval in milestone 7.
