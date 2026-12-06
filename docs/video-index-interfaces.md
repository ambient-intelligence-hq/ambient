# Video index: interfaces (agreed 2026-12-06)

Companion to `video-index-plan.md`. This file fixes the seams between the
pieces before any implementation. The end-user API (REST + MCP) comes next,
once these are agreed.

Everything new lives in one package, `ambient/index/`. It imports nothing from
`ambient/server/`, so the server (mode B) and the local MCP (mode C) can both
use it.

```
ambient/index/
  types.py            # data types below
  config.py           # IndexConfig resolution: ingest override → collection → settings
  registry.py         # build_segmenter / build_embedder / build_reranker / build_connector
  pipeline.py         # IndexPipeline: the ingest stages
  search.py           # SearchService: filter → retrieve → RRF → merge → rerank
  connectors/         # base.py, file.py, youtube.py, s3.py, hf.py, mcap.py
  segmenters/         # base.py, fixed.py, shots.py, vlm.py (Tempora-1 and similar)
  captioner.py        # Captioner (VLM, batched)
  transcriber.py      # Transcriber (faster-whisper)
  embedders/          # base.py, local.py, openai.py, gemini.py, ...
  rerankers/          # base.py, http.py (Cohere-style), local.py, llm.py
  store/              # base.py (SegmentIndex), postgres.py, sqlite.py
```

## Conventions

- **Async everywhere at the seam.** Each interface method is `async`. Blocking
  work (ffmpeg, local models) is wrapped in `asyncio.to_thread` inside the
  implementation, the same way `ToolDispatcher` treats tools today.
- **Times are float seconds** from the start of the video.
- **Moment id** is `"{video_id}@{start:.1f}-{end:.1f}"`. `parse_moment_id` and
  `format_moment_id` live in `types.py`.
- **Media access goes through the existing backend.** Nothing here calls ffmpeg
  directly; frames and clips come from `make_video_tools(video_id)`
  (`tools/video_backend.py`), so range proxy and e2b both keep working.
- **Usage is reported, not returned.** LLM-backed implementations record
  tokens and cost through the existing `_record_usage` path in `ambient/llm.py`.

## Data types (`types.py`)

```python
@dataclass(frozen=True)
class SourceRef:
    uri: str                         # "s3://bucket/a.mp4", "hf://datasets/org/name#episode=12&camera=wrist"
    source_type: str                 # "file" | "youtube" | "s3" | "gs" | "r2" | "hf" | "mcap"
    etag: str | None = None          # dedupe key together with uri
    size_bytes: int | None = None
    duration_s: float | None = None  # when the connector knows it, for cost estimates
    span: tuple[float, float] | None = None   # sub-range of a packed file (LeRobot v3)
    meta: dict[str, Any] = field(default_factory=dict)   # episode, camera, task, topic, path

@dataclass(frozen=True)
class SourceHandle:
    local_path: str | None = None    # exactly one of local_path / url is set
    url: str | None = None           # range-readable (presigned or public)
    span: tuple[float, float] | None = None

@dataclass
class Segment:
    start: float
    end: float
    level: int = 0                   # 0 = event/segment, 1 = ~5 min span, 2 = whole video
    label: str | None = None
    caption: str | None = None
    transcript: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)   # on_screen_text, objects, ...

@dataclass(frozen=True)
class Word:                          # one spoken word with its timing; Transcriber output only.
    start: float                     # slice_transcript() turns list[Word] into Segment.transcript.
    end: float
    text: str
    speaker: str | None = None

@dataclass(frozen=True)
class MMDoc:                         # what gets embedded
    text: str | None = None
    frames: list[Frame] | None = None    # existing Frame type from ambient.utils
    clip: Clip | None = None             # existing Clip type; used when the model takes video

@dataclass(frozen=True)
class EmbeddingModelInfo:
    model: str
    dims: int
    modalities: frozenset[str]       # {"text"} | {"text","image"} | {"text","image","video"}
    interleaved: bool                # can text and media share one input?
    max_tokens: int
    max_frames: int | None = None
    max_video_s: float | None = None
    query_prompt: str | None = None  # or provider task type
    document_prompt: str | None = None

@dataclass(frozen=True)
class Moment:
    moment_id: str
    video_id: str
    start: float
    end: float
    score: float
    label: str | None
    caption: str | None
    transcript_snippet: str | None
    meta: dict[str, Any]
    why: dict[str, Any]              # {"bm25_rank": 3, "joint_rank": 1, "rerank_score": 0.82}

@dataclass(frozen=True)
class SearchQuery:
    text: str
    collection_id: str | None = None
    video_ids: list[str] | None = None
    time_range: tuple[float, float] | None = None
    meta_filter: dict[str, Any] | None = None     # exact-match on segment meta
    k: int = 10
    level: int = 0
    rerank: bool | None = None       # None = the caller's default (off for MCP, on for REST)

@dataclass(frozen=True)
class IndexConfig:                   # resolved once per ingest; stored on the files row
    segmenter: str                   # "fixed" | "shots" | "vlm"
    segment_instruction: str | None
    segment_thinking: bool
    segment_fields: tuple[str, ...]
    transcribe: bool
    embedding_provider: str
    embedding_model: str
    embedding_dimensions: int | None
    embedding_frames_only: bool
```

## 1. Connector (`connectors/base.py`)

```python
class Connector(Protocol):
    schemes: ClassVar[tuple[str, ...]]            # ("s3", "r2")
    def list(self, uri: str, *, glob: str | None = None,
             limit: int | None = None) -> AsyncIterator[SourceRef]: ...
    async def open(self, ref: SourceRef) -> SourceHandle: ...
```

- `list` on a single-file URI yields one ref. It never downloads media.
- `open` returns something the range proxy can read. Connectors that can't
  serve ranges (MCAP, YouTube) materialise an mp4 into `VIDEO_FOLDER` or S3
  first and return that.
- Credentials are passed to the connector's constructor by the registry, from
  the collection's settings.

## 2. Segmenter (`segmenters/base.py`)

```python
class Segmenter(Protocol):
    name: ClassVar[str]
    provides_captions: bool                       # True for the VLM segmenter with a caption field
    async def segment(self, video_id: str, *, duration_s: float,
                      instruction: str | None = None,
                      fields: Sequence[str] = (),
                      thinking: bool = False) -> list[Segment]: ...
```

- Returns raw level-0 segments. `normalize_segments(segs, duration_s)` in
  `segmenters/base.py` then sorts, clips, drops slivers under 0.5 s, resolves
  overlaps and fills gaps. Every implementation's output goes through it.
- `VLMSegmenter` owns windowing (3 min windows, 20 s overlap) and seam
  stitching. Its endpoint and model come from `SEGMENTER_BASE_URL` /
  `SEGMENTER_MODEL`.
- On any failure the pipeline falls back to `FixedSegmenter` and records that
  on the files row.

## 3. Captioner and Transcriber

```python
class Captioner(Protocol):
    async def caption(self, video_id: str, segments: list[Segment]) -> list[Segment]: ...
    async def rollup(self, video_id: str, segments: list[Segment],
                     duration_s: float) -> list[Segment]: ...   # returns level 1 and 2 rows

class Transcriber(Protocol):
    async def transcribe(self, video_id: str) -> list[Word]: ...
```

- `caption` fills `caption` (and `label` when missing) in place and is skipped
  when `segmenter.provides_captions`.
- `rollup` is text-only: it summarises level-0 captions into ~5 min spans and a
  whole-video summary. The whole-video summary replaces what
  `get_video_description` writes to `files.description` today.
- `slice_transcript(words, segments)` in `transcriber.py` assigns words to
  segments by midpoint.

## 4. Embedder (`embedders/base.py`)

```python
class Embedder(Protocol):
    info: EmbeddingModelInfo
    async def embed_documents(self, docs: Sequence[MMDoc]) -> list[list[float]]: ...
    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]: ...
```

- The pipeline builds each `MMDoc` from `info`: clip if the model takes video
  and the segment fits `max_video_s`; otherwise frames sampled to fit
  `max_frames`; otherwise text only.
- Adapters batch internally and apply query/document prompts or task types.
- Vectors are L2-normalised by the adapter, so the store always uses cosine.

## 5. Reranker (`rerankers/base.py`)

```python
class Reranker(Protocol):
    needs_media: bool                             # True only for a vision-capable `llm` reranker
    async def rerank(self, query: str, candidates: Sequence[Moment],
                     top_n: int) -> list[Moment]: ...
```

- Returns the candidates reordered, with `why["rerank_score"]` set.
- Text rerankers read `label + caption + transcript_snippet`. When
  `needs_media` is true, `SearchService` attaches a few frames per candidate.

## 6. SegmentIndex (`store/base.py`)

```python
class SegmentIndex(Protocol):
    async def replace_segments(self, video_id: str, collection_id: str | None,
                               segments: Sequence[Segment], meta: dict[str, Any]) -> list[int]: ...
    async def put_embeddings(self, segment_ids: Sequence[int], kind: str,   # "joint" | "frames"
                             model: str, vectors: Sequence[Sequence[float]]) -> None: ...
    async def search_bm25(self, q: SearchQuery, limit: int) -> list[Hit]: ...
    async def search_vector(self, q: SearchQuery, vector: Sequence[float], *,
                            kind: str, model: str, limit: int) -> list[Hit]: ...
    async def get_segments(self, segment_ids: Sequence[int]) -> list[StoredSegment]: ...
    async def get_span(self, video_id: str, start: float, end: float,
                       level: int = 0) -> list[StoredSegment]: ...
    async def delete_video(self, video_id: str) -> None: ...
```

- `Hit` is `(segment_id, rank, score)`. Fusion, merging and reranking are not
  the store's job; they live in `SearchService` so Postgres and SQLite behave
  identically.
- Filters in `SearchQuery` (collection, video ids, time range, meta) are
  applied inside both search methods.
- `replace_segments` is atomic per video, so a re-index never leaves a mix.

## 7. Orchestrators

```python
class IndexPipeline:
    def __init__(self, index: SegmentIndex, *, files: FileStatusSink): ...
    async def run(self, video_id: str, cfg: IndexConfig, *,
                  stages: Sequence[str] | None = None) -> None: ...
    # stages: "segment" → "caption" ∥ "transcribe" → "rollup" → "embed"

class SearchService:
    def __init__(self, index: SegmentIndex): ...
    async def search(self, q: SearchQuery) -> list[Moment]: ...
    async def get_moment(self, moment_id: str) -> MomentDetail: ...
```

- `FileStatusSink` is a two-method protocol
  (`set_stage(video_id, stage, status, error=None)`, `get(video_id)`).
  The server backs it with `Store.update_file`; local mode backs it with SQLite.
  This is what keeps `ambient/index/` free of server imports.
- `IngestWorker._run_job` gains one more concurrent task, `_index_job`, next to
  `_desc_job` / `_upload_job` / `_tiling_job`. It calls `IndexPipeline.run`.
- `stages` lets a failed stage be retried alone, and lets a re-embed run
  without re-captioning.

## Registry (`registry.py`)

```python
def build_connector(uri: str, collection: Collection | None) -> Connector: ...
def build_segmenter(cfg: IndexConfig) -> Segmenter: ...
def build_embedder(provider: str, model: str, *, dimensions: int | None = None) -> Embedder: ...
def build_reranker(provider: str | None, model: str | None) -> Reranker | None: ...
def build_index() -> SegmentIndex: ...            # postgres on the server, sqlite with --local
```

Each is a small dict lookup, the same shape as `TOOL_REGISTRY`.

## Points to agree

1. ~~Async or sync~~ **Agreed: async at every seam.**
2. ~~Captions from the segmenter~~ **Agreed: `provides_captions`; the captioner
   is skipped when the segmenter returns captions.**
3. ~~Where fusion happens~~ **Agreed: in `SearchService` (Python). A
   `search_hybrid` SQL fast path can be added to the Postgres store later.**
4. ~~Re-indexing~~ **Agreed: replace for now.** Versioned index runs are a
   later decision.
5. ~~Metadata filters~~ **Agreed: exact-match only for the first cut.**
6. ~~Video description~~ **Agreed: the roll-up's whole-video summary replaces
   `get_video_description`.**
7. ~~Collection membership~~ **Agreed: one collection per video for now.**

## Where a collection comes in

A collection exists **before** ingest. It is a row holding the indexing recipe
(segmenter, instruction, thinking, embedding provider and model, source
credentials). A `default` collection is seeded at startup, the same way the
default agent and environment are, so callers who never mention collections
still work.

1. `POST /v1/collections` creates one (or the default is used).
2. An upload or import names `collection_id`; it is written on the `files` row.
3. `IngestWorker._index_job` resolves `IndexConfig`: per-ingest override →
   that collection → server settings.
4. `IndexPipeline` writes `collection_id` on every `segments` row.
5. Search filters on it, and embeds the query with the collection's pinned model.

Proposed first cut: a video belongs to exactly one collection, because its
segments and vectors are produced by that collection's recipe. Video ids are
content-addressed today, so the same bytes sent to a second collection would
need either a membership table (same recipe, shared segments) or a second
index run (different recipe). Deferred with versioning.

## Deployment: one codebase, roles not services

Indexing and search are a library (`ambient/index/`), not separate
microservices.

- **Search** runs in-process in the API workers. It is a few database queries
  plus one query-embedding call; a network hop in front of it would cost more
  than it saves.
- **Indexing** already runs off the request path: `IngestWorker` consumes a
  Redis stream with a consumer group. Add `SERVER_ROLE=api|worker|all`
  (default `all`) so the same image can run as API-only replicas and as
  dedicated index workers when indexing load needs to scale on its own.
- **Model serving** is the part that is worth running separately (Tempora on
  vLLM, a GPU embedder, Whisper). The pluggable providers already allow that:
  point `*_BASE_URL` at the endpoint.
- **Local mode** needs all of it in one process, which is the other reason to
  keep it a library.
- **Splitting later stays cheap** as long as three rules hold: `ambient/index/`
  never imports `ambient/server/`; the API and the index worker talk only
  through the Redis stream and the database, never through in-process state;
  and callers reach search only through `SearchService`, so an HTTP client
  with the same methods can replace it.
