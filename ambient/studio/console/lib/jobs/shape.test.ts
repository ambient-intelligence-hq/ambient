// Unit tests for how the jobs page reads a run.
// Run: pnpm exec tsx --test lib/jobs/shape.test.ts
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  actionsFor,
  callFacts,
  filterRuns,
  fmtDuration,
  fmtUsd,
  manifestFiles,
  mergeRunLists,
  needsDetailRead,
  outputText,
  parseBudget,
  retryOf,
  rowFacts,
  rowSpan,
  runView,
  sourceLabel,
  statusCounts,
  summarize,
  timeLeftSeconds,
} from "./shape";
import type { RunSummary, StepRow } from "./types";

const run = (over: Partial<RunSummary> = {}): RunSummary => ({
  budget_usd: 1,
  concurrency: 4,
  cost_per_item: 0.01,
  created_at: "2026-12-16T10:00:00Z",
  current_limit: 4,
  dataset: null,
  done: 0,
  failed: 0,
  failed_by_kind: {},
  id: "run_1",
  kind: "trial",
  manifest: true,
  max_attempts: 3,
  pause_reason: null,
  pending: 0,
  projected_remaining_usd: null,
  recipe_name: "brand-logos",
  recipe_version: 3,
  reused: 0,
  running: 0,
  seconds_per_item: 30,
  source: null,
  spent: 0,
  status: "done",
  total: 10,
  updated_at: "2026-12-16T10:05:00Z",
  ...over,
});

describe("runView", () => {
  it("says a running run is running, in the accent", () => {
    const v = runView(run({ status: "running" }));
    assert.equal(v.label, "Running");
    assert.equal(v.tone, "live");
    assert.equal(v.attention, false);
  });

  it("gives each pause its reason", () => {
    const budget = runView(run({ pause_reason: "budget", status: "paused" }));
    assert.equal(budget.reason, "Budget reached");
    assert.match(budget.notice ?? "", /\$1\.00 budget/);
    assert.equal(budget.attention, true);
    assert.equal(
      runView(run({ pause_reason: "by_hand", status: "paused" })).reason,
      "Paused by hand"
    );
    assert.match(
      runView(run({ pause_reason: "spend_cap", status: "paused" })).notice ??
        "",
      /carries on by itself/
    );
    assert.equal(
      runView(run({ pause_reason: "relay_offline", status: "paused" })).reason,
      "Paused: relay_offline"
    );
  });

  it("calls a finished run with failed videos failed, with the kind as a fact", () => {
    const v = runView(
      run({ done: 16, failed: 1, failed_by_kind: { rows_rejected: 1 } })
    );
    assert.equal(v.label, "Failed");
    assert.equal(v.tone, "bad");
    assert.equal(v.reason, "1 video with rejected rows");
    assert.equal(v.attention, true);
    assert.equal(
      runView(
        run({ failed: 3, failed_by_kind: { rows_failed: 1, rows_rejected: 2 } })
      ).reason,
      "3 videos failed"
    );
  });

  it("does not ask for attention on a cancelled run", () => {
    const v = runView(run({ failed: 2, status: "cancelled" }));
    assert.equal(v.label, "Cancelled");
    assert.equal(v.attention, false);
  });
});

describe("filters and summary", () => {
  const runs = [
    run({ id: "a", running: 3, spent: 0.2, status: "running" }),
    run({ id: "b", pause_reason: "budget", spent: 0.25, status: "paused" }),
    run({ done: 9, failed: 1, id: "c", spent: 0.1 }),
    run({
      created_at: "2026-12-10T10:00:00Z",
      dataset: "Robot arms",
      done: 10,
      id: "d",
      recipe_name: "grasp-labels",
      spent: 2,
    }),
  ];

  it("counts by state", () => {
    assert.deepEqual(statusCounts(runs), {
      all: 4,
      attention: 2,
      done: 1,
      running: 1,
    });
    assert.deepEqual(
      filterRuns(runs, "attention", "").map((r) => r.id),
      ["b", "c"]
    );
  });

  it("filters by manifest or dataset, ignoring case", () => {
    assert.deepEqual(
      filterRuns(runs, "all", "robot").map((r) => r.id),
      ["d"]
    );
    assert.deepEqual(
      filterRuns(runs, "all", "GRASP").map((r) => r.id),
      ["d"]
    );
    assert.equal(filterRuns(runs, "running", "grasp").length, 0);
  });

  it("sums today's spend over the runs started today", () => {
    const s = summarize(runs, new Date("2026-12-16T18:00:00Z"));
    assert.equal(s.running, 1);
    assert.equal(s.inFlight, 3);
    assert.equal(s.attention, 2);
    assert.equal(s.startedToday, 3);
    assert.ok(Math.abs(s.spentToday - 0.55) < 1e-9);
    assert.equal(s.videosDone, 19);
    assert.equal(s.videosFailed, 1);
  });
});

describe("needsDetailRead", () => {
  const at = "2026-12-16T10:00:00Z";
  const last = (ageMs: number) => ({ at: 100_000 - ageMs, updatedAt: at });
  const now = 100_000;

  it("reads a run again when its row changed", () => {
    assert.equal(
      needsDetailRead(
        { status: "done", updated_at: "2026-12-16T11:00:00Z" },
        last(0),
        now
      ),
      true
    );
  });

  it("reads running and paused runs every poll, at most every two seconds", () => {
    for (const status of ["running", "paused"] as const) {
      assert.equal(
        needsDetailRead({ status, updated_at: at }, last(500), now),
        false
      );
      assert.equal(
        needsDetailRead({ status, updated_at: at }, last(2000), now),
        true
      );
    }
  });

  it("reads a cancelled run once a minute and a done run only on change", () => {
    assert.equal(
      needsDetailRead(
        { status: "cancelled", updated_at: at },
        last(30_000),
        now
      ),
      false
    );
    assert.equal(
      needsDetailRead(
        { status: "cancelled", updated_at: at },
        last(60_000),
        now
      ),
      true
    );
    assert.equal(
      needsDetailRead(
        { status: "done", updated_at: at },
        last(86_400_000),
        now
      ),
      false
    );
  });
});

describe("mergeRunLists", () => {
  it("adds older open runs to the recent ones, once each, newest first", () => {
    const recent = [
      { created_at: "2026-12-16T10:00:00Z", id: "c" },
      { created_at: "2026-12-15T10:00:00Z", id: "b" },
    ];
    const running = [{ created_at: "2026-12-01T10:00:00Z", id: "old" }];
    const paused = [{ created_at: "2026-12-15T10:00:00Z", id: "b" }];
    assert.deepEqual(
      mergeRunLists(recent, running, paused).map((r) => r.id),
      ["c", "b", "old"]
    );
  });
});

describe("timeLeftSeconds", () => {
  it("is seconds per video times videos left over how many run at once", () => {
    const r = run({
      done: 2,
      seconds_per_item: 30,
      status: "running",
      total: 10,
    });
    assert.equal(timeLeftSeconds(r), (30 * 8) / 4);
  });

  it("uses the lowered limit after a rate limit", () => {
    const r = run({ current_limit: 2, done: 2, status: "running", total: 10 });
    assert.equal(timeLeftSeconds(r), (30 * 8) / 2);
  });

  it("never divides by more videos than are left", () => {
    const r = run({ done: 9, status: "running", total: 10 });
    assert.equal(timeLeftSeconds(r), 30);
  });

  it("is null when not running or not yet timed", () => {
    assert.equal(timeLeftSeconds(run({ status: "paused" })), null);
    assert.equal(
      timeLeftSeconds(run({ seconds_per_item: null, status: "running" })),
      null
    );
  });
});

describe("actionsFor", () => {
  it("follows the state", () => {
    assert.deepEqual(actionsFor(run({ status: "running" })), [
      "pause",
      "cancel",
    ]);
    assert.deepEqual(
      actionsFor(run({ pause_reason: "budget", status: "paused" })),
      ["raise_budget", "cancel"]
    );
    assert.deepEqual(
      actionsFor(run({ pause_reason: "by_hand", status: "paused" })),
      ["resume", "raise_budget", "cancel"]
    );
    assert.deepEqual(
      actionsFor(run({ pause_reason: "engine_paused", status: "paused" })),
      ["cancel"]
    );
    assert.deepEqual(actionsFor(run({ failed: 1 })), ["retry"]);
    assert.deepEqual(actionsFor(run({ failed: 1, status: "cancelled" })), [
      "retry",
    ]);
    assert.deepEqual(actionsFor(run()), []);
  });
});

describe("parseBudget", () => {
  it("takes dollars above what was spent, within the ceiling", () => {
    assert.deepEqual(parseBudget("2", 0.5, 5), { ok: true, value: 2 });
    assert.deepEqual(parseBudget("$1.239", 0.5, 5), { ok: true, value: 1.24 });
  });

  it("refuses the rest with a reason", () => {
    assert.equal(parseBudget("", 0, 5).ok, false);
    assert.equal(parseBudget("abc", 0, 5).ok, false);
    assert.equal(parseBudget("-1", 0, 5).ok, false);
    const low = parseBudget("0.25", 0.25, 5);
    assert.equal(low.ok, false);
    assert.match(low.ok ? "" : low.message, /spent \$0\.25/);
    const high = parseBudget("9", 0, 5);
    assert.match(high.ok ? "" : high.message, /At most \$5\.00/);
  });
});

describe("call facts", () => {
  it("says how a model call ended and what it used", () => {
    assert.deepEqual(
      callFacts({
        answer_chars: 147,
        call_id: "call_1",
        checks: [{ check: "json", message: "no JSON object", ok: false }],
        finish_reason: "length",
        kept: true,
        max_tokens: 12_000,
        tokens_in: 25_447,
        tokens_out: 12_000,
      }),
      [
        "finish reason: length",
        "12,000 of 12,000 tokens out",
        "25,447 tokens in",
        "check failed: json",
      ]
    );
  });

  it("says how an agent session ended", () => {
    assert.deepEqual(
      callFacts({
        call_id: "call_2",
        finish_reason: "max_turns",
        kept: true,
        kind: "agent",
        max_turns: 12,
        model_requests: 12,
        tool_calls: 30,
      }),
      [
        "session ended: max_turns",
        "12 model requests, at most 12 turns",
        "30 tool calls",
      ]
    );
  });

  it("notes an empty answer and a record past its keep time", () => {
    assert.ok(
      callFacts({ answer_chars: 0, call_id: "c", kept: true }).includes(
        "answer empty"
      )
    );
    assert.deepEqual(callFacts({ call_id: "c", kept: false }), [
      "call record no longer kept",
    ]);
  });

  it("puts a row's error kind first and uses its last call", () => {
    const row: StepRow = {
      attempts: 2,
      calls: [
        { call_id: "old", finish_reason: "stop", kept: true },
        { call_id: "new", finish_reason: "length", kept: true },
      ],
      cost_usd: 0.01,
      end: 30,
      error: "no JSON object in the answer",
      error_kind: "bad_answer",
      moment_id: "v@0-30",
      output: null,
      row_id: "r",
      start: 0,
      state: "failed",
      step: "judge",
      video_id: "v",
    };
    assert.deepEqual(rowFacts(row), [
      "bad_answer",
      "finish reason: length",
      "2 attempts",
    ]);
  });
});

describe("labels", () => {
  it("formats money at a useful precision", () => {
    assert.equal(fmtUsd(0), "$0");
    assert.equal(fmtUsd(null), "$0");
    assert.equal(fmtUsd(0.004), "$0.004");
    assert.equal(fmtUsd(0.0014), "$0.0014");
    assert.equal(fmtUsd(0.0621), "$0.062");
    assert.equal(fmtUsd(2.3141), "$2.31");
  });

  it("formats durations", () => {
    assert.equal(fmtDuration(12), "12 s");
    assert.equal(fmtDuration(600), "10 min");
    assert.equal(fmtDuration(4500), "1 h 15 min");
    assert.equal(fmtDuration(7200), "2 h");
  });

  it("names where the videos came from", () => {
    assert.equal(
      sourceLabel({ dataset: "Kitchen", source: "collection:col_1" }),
      "Kitchen"
    );
    assert.equal(
      sourceLabel({ dataset: null, source: "collection:col_1" }),
      "col_1"
    );
    assert.equal(
      sourceLabel({ dataset: null, source: "sample:e2e-two" }),
      "Sample e2e-two"
    );
    assert.equal(
      sourceLabel({ dataset: null, source: "retry:run_9" }),
      "Retry of run_9"
    );
    assert.equal(
      sourceLabel({ dataset: null, source: null }),
      "A list of videos"
    );
    assert.equal(retryOf({ source: "retry:run_9" }), "run_9");
    assert.equal(retryOf({ source: "sample:x" }), null);
  });

  it("says where a row sits in its video", () => {
    assert.equal(rowSpan({ end: 29.871, start: 0 }), "0–29.87 s");
    assert.equal(rowSpan({ end: 12, start: 12 }), "at 12 s");
    assert.equal(rowSpan({ end: null, start: 4 }), "at 4 s");
    assert.equal(rowSpan({ end: null, start: null }), null);
  });

  it("puts the manifest first, then prompts, schemas and code", () => {
    assert.deepEqual(
      manifestFiles({
        "manifest.yaml": "",
        "prompts/a.md": "",
        "prompts/b.md": "",
        "README.md": "",
        "schemas/x.json": "",
        "steps/logic.py": "",
      }),
      [
        "manifest.yaml",
        "prompts/a.md",
        "prompts/b.md",
        "schemas/x.json",
        "steps/logic.py",
        "README.md",
      ]
    );
  });

  it("writes an output on one line", () => {
    assert.equal(
      outputText({ brands: ["Heinz"], where: "on the counter" }),
      '{ "brands": [ "Heinz" ], "where": "on the counter" }'
    );
    assert.equal(outputText(null), "");
    assert.equal(outputText("plain"), "plain");
  });
});
