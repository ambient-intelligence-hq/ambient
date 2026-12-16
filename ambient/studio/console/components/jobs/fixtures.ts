// Made-up runs for the jobs page's stories, in the engine's shapes. A fetcher
// answers the page's /api/jobs paths from them, so the stories draw the real
// components with no engine.

import type { EngineStatus } from "@/lib/engine-status";
import type {
  ItemsPage,
  JobCall,
  JobRecipe,
  JobStep,
  RowsPage,
  RunSummary,
  StepRow,
} from "@/lib/jobs/types";

export const NOW = new Date("2026-12-16T14:14:00Z");

const at = (minutesAgo: number) =>
  new Date(NOW.getTime() - minutesAgo * 60_000).toISOString();

const base = {
  concurrency: 4,
  current_limit: 4,
  failed_by_kind: {},
  manifest: true,
  max_attempts: 3,
  pause_reason: null,
  pending: 0,
  projected_remaining_usd: null,
  reused: 0,
  running: 0,
  updated_at: at(1),
} satisfies Partial<RunSummary>;

export const RUNS: RunSummary[] = [
  {
    ...base,
    budget_usd: 1,
    cost_per_item: 0.03,
    created_at: at(12),
    dataset: "Egocentric kitchen",
    done: 7,
    failed: 0,
    id: "run_5c549f6cfcd0",
    kind: "trial",
    pending: 9,
    projected_remaining_usd: 0.39,
    recipe_name: "brand-logos",
    recipe_version: 3,
    running: 4,
    seconds_per_item: 96,
    source: "collection:col_kitchen",
    spent: 0.21,
    status: "running",
    total: 20,
  },
  {
    ...base,
    budget_usd: 0.25,
    cost_per_item: 0.0227,
    created_at: at(2 * 24 * 60 + 300),
    dataset: "Egocentric kitchen",
    done: 11,
    failed: 0,
    id: "run_436f5f20e867",
    kind: "trial",
    pause_reason: "budget",
    pending: 9,
    projected_remaining_usd: 0.2,
    recipe_name: "brand-logos",
    recipe_version: 2,
    seconds_per_item: 88,
    source: "collection:col_kitchen",
    spent: 0.25,
    status: "paused",
    total: 20,
  },
  {
    ...base,
    budget_usd: 0.5,
    cost_per_item: 0.0053,
    created_at: at(20 * 60 + 53),
    dataset: null,
    done: 2,
    failed: 1,
    failed_by_kind: { rows_rejected: 1 },
    id: "run_e5762e9d8487",
    kind: "trial",
    recipe_name: "scene-records",
    recipe_version: 4,
    seconds_per_item: 41,
    source: "sample:arms-3",
    spent: 0.016,
    status: "done",
    total: 3,
  },
  {
    ...base,
    budget_usd: 5,
    cost_per_item: 0.0193,
    created_at: at(4 * 24 * 60 - 120),
    dataset: "Egocentric kitchen",
    done: 120,
    failed: 0,
    id: "run_c9bb1f51997c",
    kind: "full",
    recipe_name: "caption-check",
    recipe_version: 2,
    seconds_per_item: 31,
    source: "collection:col_kitchen",
    spent: 2.31,
    status: "done",
    total: 120,
  },
  {
    ...base,
    budget_usd: 0.5,
    cost_per_item: 0.002,
    created_at: at(6 * 24 * 60),
    dataset: null,
    done: 2,
    failed: 0,
    id: "run_128899cc213c",
    kind: "trial",
    pending: 1,
    recipe_name: "window-records",
    recipe_version: 1,
    seconds_per_item: 7,
    source: "retry:run_0a2c9e11b7d4",
    spent: 0.004,
    status: "cancelled",
    total: 3,
  },
];

export const ENGINE: EngineStatus = {
  cap_reached: false,
  cap_resets_at: null,
  daily_spend_cap_usd: 25,
  imports_allowed: true,
  pause_reason: null,
  paused: false,
  paused_at: null,
  runs_allowed: true,
  spend_today_usd: 6.42,
};

const step = (over: Partial<JobStep> & Pick<JobStep, "id">): JobStep => ({
  cost_usd: 0,
  dropped: 0,
  failed: 0,
  hash: `${over.id}-hash`,
  ok: 0,
  publish: null,
  uses: "model",
  ...over,
});

const STEPS: Record<string, JobStep[]> = {
  run_5c549f6cfcd0: [
    step({
      call: { model: "qwen/qwen3.8-27b" },
      cost_usd: 0.06,
      id: "describe",
      ok: 48,
    }),
    step({
      cost_usd: 0.15,
      failed: 1,
      id: "find",
      model: "deepseek/deepseek-v4.1-flash-1017",
      ok: 19,
      uses: "agent",
    }),
  ],
  run_c9bb1f51997c: [
    step({
      call: { model: "google/gemma-3-12b-it" },
      cost_usd: 2.31,
      id: "check",
      ok: 2140,
      publish: "caption-checks",
    }),
  ],
  run_e5762e9d8487: [
    step({
      call: { model: "qwen/qwen4-35b-a3b" },
      cost_usd: 0.006,
      id: "see",
      ok: 9,
    }),
    step({
      call: { model: "qwen/qwen4-35b-a3b" },
      cost_usd: 0.01,
      failed: 2,
      id: "check",
      ok: 7,
    }),
    step({ cost_usd: 0, dropped: 1, id: "verdict", ok: 6, uses: "code" }),
  ],
};

const row = (over: Partial<StepRow> & Pick<StepRow, "row_id">): StepRow => ({
  attempts: 1,
  calls: [],
  cost_usd: 0.002,
  end: 20,
  error: null,
  error_kind: null,
  moment_id: null,
  output: null,
  start: 10,
  state: "ok",
  step: "check",
  video_id: "arm_left_07",
  ...over,
});

const FAILED_CALL = {
  answer_chars: 0,
  checks: [
    { check: "json", message: "no JSON object in the answer", ok: false },
  ],
  finish_reason: "length",
  frames_sent: 16,
  frames_taken: 16,
  kept: true,
  max_tokens: 4000,
  model: "qwen/qwen4-35b-a3b",
  rows_in_call: 1,
  seconds: 38.2,
  thinking_chars: 15_880,
  tokens_in: 9120,
  tokens_out: 4000,
};

export const ROWS: StepRow[] = [
  row({
    calls: [{ ...FAILED_CALL, call_id: "call_f17979a5be234630" }],
    error: "no JSON object in the answer",
    error_kind: "bad_answer",
    output: null,
    row_id: "r1",
    state: "failed",
    video_id: "arm_right_02",
  }),
  row({
    calls: [{ ...FAILED_CALL, call_id: "call_0b1d2e3f4a5b6c7d" }],
    end: 30,
    error: "no JSON object in the answer",
    error_kind: "bad_answer",
    row_id: "r2",
    start: 20,
    state: "failed",
    video_id: "arm_right_02",
  }),
  row({
    output: { reason: "the gripper closes on the cube", status: "followed" },
    row_id: "r3",
  }),
  row({
    end: 30,
    output: {
      reason: "the arm stops short of the bowl",
      status: "not_followed",
    },
    row_id: "r4",
    start: 20,
  }),
  row({
    output: { reason: "both arms idle", status: "followed" },
    row_id: "r5",
    video_id: "arm_left_08",
  }),
];

const ITEMS: ItemsPage = {
  data: [
    ["arm_left_07", "done", 3, 0.005, 38],
    ["arm_left_08", "done", 3, 0.005, 41],
    ["arm_right_02", "failed", 3, 0.006, 44],
  ].map(([id, state, rows, cost, seconds], position) => ({
    attempts: 1,
    cost_usd: cost as number,
    error: null,
    error_kind: state === "failed" ? "rows_rejected" : null,
    finished_at: at(10),
    item_id: id as string,
    output: { rows: rows as number },
    position,
    reused_from: null,
    seconds: seconds as number,
    started_at: at(11),
    state: state as "done" | "failed",
  })),
  has_more: false,
  last_position: 2,
};

const MANIFEST = `format: ambient.manifest/v1
name: scene-records
description: Whether each arm followed the plan, in 10-second windows.
source:
  windows: 10
steps:
  see:
    uses: model
    model: qwen/qwen4-35b-a3b
    rows: source
    frames: {fps: 1, max: 10, max_side: 512}
    prompt: prompts/see.md
    output: schemas/see.json
  check:
    uses: model
    model: qwen/qwen4-35b-a3b
    rows: see
    read: [see.line, source.plan]
    prompt: prompts/check.md
    output: schemas/check.json
  verdict:
    uses: code
    rows: check
    entry: steps/logic.py:verdict
`;

const RECIPE = (name: string, version: number): JobRecipe => ({
  created_at: at(25 * 60),
  name,
  spec: {
    executor: "manifest",
    manifest: {
      "manifest.yaml": MANIFEST.replace("scene-records", name),
      "prompts/check.md":
        "Did the arm follow the plan? The plan: {source.plan}\nWhat was seen: {see.line}",
      "prompts/see.md": "Say in one line what each arm does in these frames.",
      "schemas/check.json":
        '{\n  "type": "object",\n  "required": ["status", "reason"]\n}',
      "schemas/see.json": '{\n  "type": "object",\n  "required": ["line"]\n}',
      "steps/logic.py":
        "def verdict(rows):\n    return [r for r in rows if r['check.status'] != 'unclear']\n",
    },
  },
  version,
});

export const CALL: JobCall = {
  call_id: "call_f17979a5be234630",
  checks: [
    { check: "json", message: "no JSON object in the answer", ok: false },
  ],
  cost_usd: 0.0061,
  created_at: at(30),
  error: {
    kind: "bad_answer",
    message: "no JSON object in the answer",
    seconds: 38.2,
  },
  manifest: "scene-records",
  model: "qwen/qwen4-35b-a3b",
  request: {
    frames: { sent: 16, taken: 16 },
    prompt: {
      chars: 214,
      cut: false,
      text: "Did the arm follow the plan? The plan: pick up the cube and hand it over.\nWhat was seen: the right arm reaches for the cube.",
    },
    settings: { max_tokens: 4000, temperature: null, thinking: true },
    system:
      "You annotate video. Answer only from what the frames and the given fields show.",
  },
  response: {
    answer: { chars: 0, cut: false, text: "" },
    finish_reason: "length",
    seconds: 38.2,
    thinking: {
      chars: 15_880,
      cut: false,
      text: "The right arm moves toward the cube. In frame 4 the gripper is open…",
    },
    usage: {
      completion_tokens: 4000,
      completion_tokens_details: { reasoning_tokens: 4000 },
      prompt_tokens: 9120,
    },
  },
  row_ids: ["r1"],
  step: "check",
  video_id: "arm_right_02",
};

// Answers the page's /api/jobs paths from the fixtures above.
export function fixtureFetcher(url: string): unknown {
  const u = new URL(url, "http://story.local");
  const path = u.pathname.replace(/^.*\/api\/jobs\//, "");
  if (path === "runs") {
    return { data: RUNS, max_budget_usd: 5, read_at: NOW.toISOString() };
  }
  const run = /^runs\/(run_\w+)(?:\/(\w+))?$/.exec(path);
  if (run) {
    const [, id, part] = run;
    const found = RUNS.find((r) => r.id === id);
    if (!part) {
      return found;
    }
    if (part === "steps") {
      return {
        data: STEPS[id] ?? STEPS.run_e5762e9d8487,
        kind: found?.kind,
        run_id: id,
      };
    }
    if (part === "recipe" && found) {
      return RECIPE(found.recipe_name, found.recipe_version);
    }
    if (part === "items") {
      return ITEMS;
    }
    if (part === "rows") {
      const state = u.searchParams.get("state");
      const video = u.searchParams.get("video_id");
      const data = ROWS.filter(
        (r) => (!state || r.state === state) && (!video || r.video_id === video)
      ).map((r) => ({ ...r, step: u.searchParams.get("step") ?? r.step }));
      return {
        data,
        has_more: false,
        next_offset: data.length,
      } satisfies RowsPage;
    }
  }
  if (path.startsWith("calls/")) {
    return CALL;
  }
  const recipe = /^recipes\/(.+)$/.exec(path);
  if (recipe) {
    return RECIPE(
      decodeURIComponent(recipe[1]),
      Number(u.searchParams.get("version") ?? 1)
    );
  }
  throw new Error(`no fixture for ${path}`);
}
