// What the engine's /v1/jobs routes answer (docs/jobs.md), as the jobs page
// reads it. Only the fields the page uses are typed; the rest pass through.

export type RunStatus = "running" | "paused" | "done" | "cancelled";

// GET /v1/jobs/runs: one entry per run, without progress.
export interface JobRun {
  budget_usd: number | null;
  concurrency: number;
  created_at: string;
  // What the run may have in flight now: halved for a while after a rate limit.
  current_limit: number;
  id: string;
  kind: "trial" | "full";
  max_attempts: number;
  // budget, by_hand, spend_cap, engine_paused (engine.py), or null.
  pause_reason: string | null;
  recipe_name: string;
  recipe_version: number;
  // "collection:<id>", "sample:<name>", "retry:<run id>", or null for a list
  // of video ids.
  source: string | null;
  status: RunStatus;
  updated_at: string;
}

// GET /v1/jobs/runs/{id}: the run with its progress.
export interface JobRunDetail extends JobRun {
  cost_per_item: number | null;
  done: number;
  failed: number;
  failed_by_kind: Record<string, number>;
  pending: number;
  projected_remaining_usd: number | null;
  reused: number;
  running: number;
  seconds_per_item: number | null;
  spent: number;
  total: number;
}

// One entry of the Studio's run list: the run's progress, the name of the
// collection it ran on when there is one, and whether its recipe is a
// manifest (only those have steps and rows). Owner and key state are added
// here once runs have them.
export interface RunSummary extends JobRunDetail {
  dataset: string | null;
  // Set when the run's progress could not be read on this poll: the progress
  // shown is the last read (or none), and this says why.
  details_error?: string;
  manifest: boolean;
}

export interface RunsPage {
  data: RunSummary[];
  // The most one run may be given to spend (MCP_JOB_MAX_BUDGET_USD).
  max_budget_usd?: number;
  // When the list was read, for "spent today".
  read_at: string;
}

// GET /v1/jobs/runs/{id}/steps
export interface JobStep {
  call?: { model?: string | null; [key: string]: unknown } | null;
  // What the rows this run made cost; reused rows cost nothing now.
  cost_usd: number;
  dropped: number;
  failed: number;
  hash: string;
  id: string;
  model?: string | null;
  ok: number;
  publish: string | null;
  // Rows this run made (or retried), and rows it took from earlier runs.
  new?: number;
  reused?: number;
  reused_cost_usd?: number;
  uses: "model" | "agent" | "code";
}

export interface StepsPage {
  data: JobStep[];
  kind: string;
  run_id: string;
}

// One model call behind a row, in short (the engine's _call_brief).
export interface CallBrief {
  answer_chars?: number | null;
  call_id: string;
  checks?: { check: string; ok: boolean; message?: string }[];
  cost_usd?: number | null;
  error?: { kind?: string; message?: string } | null;
  finish_reason?: string | null;
  frames_sent?: number | null;
  frames_taken?: number | null;
  kept: boolean;
  kind?: "agent";
  max_tokens?: number | null;
  max_turns?: number | null;
  model?: string | null;
  model_requests?: number | null;
  rows_in_call?: number;
  seconds?: number | null;
  session_id?: string | null;
  thinking_chars?: number | null;
  tokens_in?: number | null;
  tokens_out?: number | null;
  tool_calls?: number | null;
}

// GET /v1/jobs/runs/{id}/rows
export interface StepRow {
  attempts: number;
  calls: CallBrief[];
  cost_usd: number | null;
  end: number | null;
  error: string | null;
  error_kind: string | null;
  moment_id: string | null;
  output: unknown;
  row_id: string;
  start: number | null;
  state: "ok" | "dropped" | "failed";
  step: string;
  video_id: string;
}

export interface RowsPage {
  data: StepRow[];
  has_more: boolean;
  next_offset: number;
}

// GET /v1/jobs/runs/{id}/items
export interface JobItem {
  attempts: number;
  cost_usd: number | null;
  error: string | null;
  error_kind: string | null;
  finished_at: string | null;
  item_id: string;
  output: { rows?: number; [key: string]: unknown } | null;
  position: number;
  reused_from: string | null;
  seconds: number | null;
  started_at: string | null;
  state: "pending" | "running" | "done" | "failed";
}

export interface ItemsPage {
  data: JobItem[];
  has_more: boolean;
  last_position: number;
}

// GET /v1/jobs/recipes/{name}?version=
export interface JobRecipe {
  created_at: string;
  name: string;
  spec: {
    executor?: string;
    // A manifest's files: path -> text.
    manifest?: Record<string, string>;
    [key: string]: unknown;
  };
  version: number;
}

interface Clipped {
  chars?: number;
  cut?: boolean;
  text?: string | null;
}

// GET /v1/jobs/calls/{id}: one call as it happened.
export interface JobCall {
  call_id: string;
  checks?: { check: string; ok: boolean; message?: string }[];
  cost_usd?: number | null;
  created_at?: string;
  error?: { kind?: string; message?: string; seconds?: number } | null;
  manifest?: string;
  model?: string | null;
  request?: {
    kind?: string;
    system?: string | null;
    prompt?: Clipped | null;
    settings?: Record<string, unknown> | null;
    frames?: { taken?: number; sent?: number } | null;
    schema?: unknown;
  } | null;
  response?: {
    finish_reason?: string | null;
    usage?: Record<string, unknown> | null;
    answer?: Clipped | null;
    thinking?: Clipped | null;
    seconds?: number | null;
    [key: string]: unknown;
  } | null;
  row_ids?: string[];
  step: string;
  video_id: string;
}

export type RunAction = "pause" | "resume" | "cancel" | "retry";
