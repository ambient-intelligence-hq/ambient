// Shapes returned by the engine's video-index routes (docs/video-index-api.md).
// Shared by the server-side engine client and client components, so this file
// must stay free of server-only imports.

export type IndexStatus =
  | "pending"
  | "processing"
  | "ready"
  | "failed"
  | "skipped";

// A stage's state in a video's `index_stages`. "partial": ran, some items failed
// (the video is still indexed). "cancelled": was running when another stage failed.
export type StageStatus =
  | "processing"
  | "ready"
  | "partial"
  | "skipped"
  | "failed"
  | "cancelled";

export const INDEX_STAGES = [
  "segment",
  "caption",
  "transcribe",
  "rollup",
  "embed",
] as const;
export type IndexStage = (typeof INDEX_STAGES)[number];

export type Segmenter =
  | "fixed"
  | "shots"
  | "vlm"
  | "tempora_modal"
  | "tempora_glm";
// The one-line task a segmenter is given: none, the video's own, or one
// written from a few frames when the video has none.
export type SegmentTask = "off" | "metadata" | "auto";
export type EmbeddingInput = "frames" | "text";

// A collection's index recipe (the collection keys of IndexConfig).
export interface IndexRecipe {
  embedding_dimensions?: number | null;
  embedding_frames_only?: boolean;
  embedding_input?: EmbeddingInput;
  embedding_model?: string;
  embedding_provider?: string;
  rerank_model?: string | null;
  rerank_provider?: string | null;
  segment_fields?: string[];
  segment_instruction?: string | null;
  segment_max_seconds?: number | null;
  // tempora_glm: a robot arm's return to rest is its own segment. On unless false.
  segment_return?: boolean;
  segment_seconds?: number;
  // Unset means the segmenter's own default (its `default_task`).
  segment_task?: SegmentTask | null;
  // The metadata fields the task line is made of, in order ("task",
  // "task_instructions"). Unset means the video's own `task`.
  segment_task_fields?: string[] | null;
  segment_thinking?: boolean;
  // Answers per clip that are voted into one (tempora_glm: 1 or 3).
  segment_votes?: number;
  segmenter?: Segmenter;
  transcribe?: boolean;
}

// What a collection says about itself. Members see public collections only.
export interface CollectionDetails {
  attribution?: string;
  description?: string;
  licence?: string;
  sample_questions?: string[];
  source_url?: string;
  visibility?: "private" | "public";
}

export interface Collection extends Required<CollectionDetails> {
  counts: {
    files: number;
    indexed: number;
    failed: number;
    pending: number;
    duration_s: number;
  };
  created_at: string;
  id: string;
  index: Required<Pick<IndexRecipe, "segmenter" | "embedding_model">> &
    IndexRecipe;
  name: string;
  // Only on GET /collections/{id}: median seconds per pipeline timing key.
  stage_timings?: { videos: number; median_s: Record<string, number> };
  type: "collection";
  updated_at: string;
}

export interface MetadataFacet {
  // null where the source does not say (a large dataset's preview lists its
  // task names without counting each task's episodes).
  count: number | null;
  distinct: number;
  values: { value: string; count: number | null }[];
}
export type MetadataFacets = Record<string, MetadataFacet>;

export interface CollectionVideo {
  created_at: string | null;
  duration_s: number | null;
  filename: string | null;
  import_id: string | null;
  index_error: string | null;
  index_seconds: number | null;
  index_stages: Partial<Record<IndexStage, StageStatus>>;
  index_status: IndexStatus | null;
  index_warnings: string[];
  metadata: Record<string, unknown>;
  segments_count: number | null;
  video_id: string;
}

export interface CollectionVideosPage {
  data: CollectionVideo[];
  facets: MetadataFacets;
  has_more: boolean;
  offset: number;
  total: number;
}

export interface CollectionVideosQuery {
  index_status?: IndexStatus | "indexing";
  limit?: number;
  offset?: number;
  q?: string;
  sort?: "created" | "name";
}

export interface CostEstimate {
  assumptions: string;
  breakdown: Record<"segment" | "caption" | "transcribe" | "embed", number>;
  cost_usd: number;
  duration_s: number;
}

export type ImportStatus =
  | "estimated"
  | "running"
  | "completed"
  | "failed"
  | "cancelled"
  | "refused";

export interface ImportRecord {
  collection_id: string;
  counts: {
    listed: number;
    skipped_duplicate: number;
    // Files another import was already indexing (left alone, not re-queued).
    skipped_in_flight?: number;
    queued: number;
    failed_to_queue: number;
    indexed: number;
    failed: number;
    indexing: number;
  };
  created_at: string;
  errors: { uri: string; message: string }[];
  estimate: CostEstimate;
  id: string;
  // True while the engine is still listing the source (counts and the
  // estimate fill in once it is done).
  listing?: boolean;
  status: ImportStatus;
  type: "import";
  updated_at: string;
  uri: string;
}

export interface ImportRequest {
  collection_id?: string;
  dry_run?: boolean;
  glob?: string;
  // A Hugging Face access token for an hf:// source (gated or private): used to
  // list and download it, never stored with the import.
  hf_token?: string;
  index?: IndexRecipe;
  limit?: number;
  // How the source's files become fields and tables; applied only when sent.
  mapping?: ImportMapping;
  max_cost_usd?: number;
  metadata?: Record<string, unknown>;
  options?: {
    episodes?: number[];
    cameras?: string[];
    tasks?: string[];
    splits?: string[];
    groups?: string[];
  };
  uri: string;
}

// POST /imports/estimate: a source to list (uri, …); or for uploads and YouTube
// links just their durations in seconds (null where unknown); or, for a large
// source already previewed, its video count and total footage.
export type EstimateRequest = Omit<
  ImportRequest,
  "uri" | "dry_run" | "max_cost_usd"
> & {
  uri?: string;
  durations?: (number | null)[];
  videos?: number;
  total_seconds?: number;
};

export interface MappingTable {
  files: string[];
  format: "csv" | "jsonl" | "parquet";
  // The column that names each row's video; null loads the table unlinked.
  key: string | null;
  name: string;
  // Column -> field copied onto the video.
  promote: Record<string, string>;
  // Rows get a split column from the name of the file they came from.
  split_from_files?: boolean;
  // One table read from the same file in several folders: rows get a folder column.
  folder_column?: boolean;
}

export interface ImportMapping {
  preset: "lerobot" | "video_folder" | "folders" | "inferred" | "files" | "custom";
  tables: MappingTable[];
  version?: number;
  // levels: a field name (or *) per folder level; pattern is the strict form.
  videos: { pattern?: string; levels?: string[] };
}

export interface MappingTableReport {
  columns: { name: string; type: string }[];
  files?: number;
  key?: string | null;
  name: string;
  rows: number;
  rows_matched?: number;
  rows_unmatched?: number;
  unmatched_sample?: string[];
  videos_matched?: number;
  videos_without_rows?: number;
}

// One folder that sorts the dataset's videos into kinds.
export interface MappingGroup {
  labelled: number;
  name: string;
  rows_unmatched: number;
  sample: { table: string; columns: string[]; rows: unknown[][] } | null;
  splits: Record<string, number>;
  unmatched_sample: string[];
  variants: string[];
  videos: number;
}

export interface MappingField {
  distinct: number;
  from: "folder" | "table";
  values: { value: string; count: number }[];
  videos: number;
}

export interface ImportPreview {
  // Every split the source has, with its size, whatever is chosen.
  splits?: Record<string, number>;
  mapping?: ImportMapping;
  mapping_needs_confirmation?: boolean;
  mapping_notes?: string[];
  mapping_report?: {
    // Counted over the whole source, not the videos listed for the estimate.
    fields?: Record<string, MappingField>;
    groups?: MappingGroup[];
    splits?: Record<string, number>;
    tables: MappingTableReport[];
    videos_found: number;
    videos_labelled?: number;
    videos_outside_pattern?: number;
  } | null;
  mapping_source?: "proposed" | "given";
  // complete: false when the preview stopped listing early (a large source);
  // listed is then a lower bound.
  counts: { listed: number; complete?: boolean };
  detected: string | null;
  estimate: CostEstimate;
  // The first episodes' task and text fields (a LeRobot dataset's title,
  // instructions, ...): what a task line can be made of.
  examples?: Record<string, unknown>[];
  index: IndexRecipe;
  metadata: MetadataFacets;
  sample: {
    uri: string;
    filename: string | null;
    duration_s: number | null;
    metadata: Record<string, unknown>;
  }[];
  type: "import_preview";
  uri: string | null;
}

export interface IndexCapabilities {
  caption: { model: string | null };
  collection_keys: string[];
  default_instruction: string;
  embedding: {
    provider: string;
    model: string;
    dimensions: number;
    takes_images: boolean;
    inputs: EmbeddingInput[];
    known_models: {
      model: string;
      dims: number | null;
      takes_images: boolean;
    }[];
  };
  index_concurrency?: number;
  ingest_override_keys: string[];
  rerank: { available: boolean; provider: string | null; model: string | null };
  segment_task_modes?: SegmentTask[];
  segmenters: {
    id: Segmenter;
    available: boolean;
    provides_captions: boolean;
    can_report_return?: boolean;
    default_task?: SegmentTask;
    // It always sends the wording it was trained with.
    fixed_instruction?: boolean;
    model?: string | null;
    reason?: string;
    votes?: number[];
  }[];
  transcribe: { available: boolean; model: string | null };
}

export interface SearchRequest {
  collection_id?: string;
  filter?: Record<string, unknown> | null;
  group_by?: string | string[];
  k?: number;
  level?: number;
  query: string;
  rerank?: boolean;
  time_range?: [number, number];
  video_ids?: string[];
}

// One search result: a time span of one video. `moment_id` is
// `<video_id>@<start>-<end>`.
export interface Moment {
  caption: string | null;
  collection_id: string | null;
  end: number;
  label: string | null;
  metadata: Record<string, unknown>;
  moment_id: string;
  score: number;
  start: number;
  transcript_snippet: string | null;
  type: "moment";
  video_id: string;
  // Ranking signals (bm25_rank, vector_rank, …) and, with group_by, `also`:
  // moment ids of the same event in other views.
  why: Record<string, unknown> & { also?: string[] };
}

export interface SearchResponse {
  data: Moment[];
  has_more: boolean;
  pending_files: number;
}

// GET /files/{id}/segments. level 0: a segment; 1: a span summary; 2: the video.
export interface IndexedSegment {
  caption: string | null;
  collection_id: string | null;
  end: number;
  extra: Record<string, unknown>;
  id: number;
  label: string | null;
  level: number;
  meta: Record<string, unknown>;
  moment_id: string;
  start: number;
  transcript: string | null;
  video_id: string;
}

// A segment inside GET /moments.
export interface MomentSegment {
  caption: string | null;
  end: number;
  label: string | null;
  level: number;
  on_screen_text?: string;
  start: number;
  transcript: string | null;
}

export interface TranscriptResponse {
  segments: { start: number; end: number; text: string }[];
  video_id: string;
}

export interface MomentDetail {
  caption: string | null;
  end: number;
  label: string | null;
  metadata: Record<string, unknown>;
  moment_id: string;
  next_moment_id: string | null;
  prev_moment_id: string | null;
  segments: MomentSegment[];
  start: number;
  transcript: string | null;
  type: "moment";
  video_id: string;
}

// What an agent session covers. One video is the existing single-video chat.
export type SessionScope =
  | { kind: "video"; videoId: string }
  | { kind: "collection"; collectionId: string }
  | { kind: "videos"; videoIds: string[] };

const MOMENT_RE = /^(.+)@(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)$/;

export function parseMomentId(
  id: string
): { videoId: string; start: number; end: number } | null {
  const m = MOMENT_RE.exec(id.trim());
  if (!m) {
    return null;
  }
  return { end: Number(m[3]), start: Number(m[2]), videoId: m[1] };
}

export function formatMomentId(videoId: string, start: number, end: number) {
  return `${videoId}@${start.toFixed(1)}-${end.toFixed(1)}`;
}
