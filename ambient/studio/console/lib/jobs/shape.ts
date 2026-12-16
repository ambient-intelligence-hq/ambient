// How the jobs page reads a run: its state in words, what needs someone, what
// can be done to it, and the facts of a failed row. Pure functions, so the page
// and its tests agree. Nothing here guesses why something failed: it says what
// the engine recorded.

import type { StatusTone } from "@/components/ds/status-pill";
import type {
  CallBrief,
  JobRun,
  JobRunDetail,
  RunSummary,
  StepRow,
} from "./types";

export type RunView = {
  label: "Running" | "Paused" | "Done" | "Failed" | "Cancelled";
  tone: StatusTone;
  // One line for the list entry, when the run waits or failed.
  reason: string | null;
  // A longer sentence for the detail.
  notice: string | null;
  // Paused, or finished with failed videos: someone has to look.
  attention: boolean;
};

export const plural = (n: number, one: string, many = `${one}s`) =>
  `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;

export function fmtUsd(n: number | null | undefined): string {
  if (n === null || n === undefined || !Number.isFinite(n)) {
    return "$0";
  }
  if (n === 0) {
    return "$0";
  }
  if (n < 0.01) {
    return `$${n.toFixed(4).replace(/0+$/, "")}`;
  }
  if (n < 0.1) {
    return `$${n.toFixed(3)}`;
  }
  return `$${n.toFixed(2)}`;
}

// What a failed video's kind means, said as a fact of its rows.
const FAILED_KINDS: Record<string, string> = {
  rows_failed: "with rows that got no answer",
  rows_rejected: "with rejected rows",
};

function failedReason(byKind: Record<string, number>, failed: number): string {
  const kinds = Object.entries(byKind).filter(([, n]) => n > 0);
  if (kinds.length === 1) {
    const [kind, n] = kinds[0];
    return `${plural(n, "video")} ${FAILED_KINDS[kind] ?? `failed: ${kind}`}`;
  }
  return `${plural(failed, "video")} failed`;
}

export function runView(run: JobRunDetail): RunView {
  if (run.status === "running") {
    return {
      attention: false,
      label: "Running",
      notice: null,
      reason: null,
      tone: "live",
    };
  }
  if (run.status === "paused") {
    const budget = fmtUsd(run.budget_usd);
    const [reason, notice] =
      run.pause_reason === "budget"
        ? [
            "Budget reached",
            `The run reached its ${budget} budget. Raise the budget to carry on; rows so far are kept.`,
          ]
        : run.pause_reason === "by_hand"
          ? [
              "Paused by hand",
              "Paused by hand. Videos that were in flight finished; resume to carry on.",
            ]
          : run.pause_reason === "spend_cap"
            ? [
                "Engine's daily spend cap reached",
                "The engine reached its daily spend cap. The run carries on by itself when the cap allows.",
              ]
            : run.pause_reason === "engine_paused"
              ? [
                  "Engine paused",
                  "The engine is paused. The run carries on by itself when the engine is resumed.",
                ]
              : [
                  run.pause_reason ? `Paused: ${run.pause_reason}` : "Paused",
                  null,
                ];
    return {
      attention: true,
      label: "Paused",
      notice,
      reason,
      tone: "neutral",
    };
  }
  if (run.status === "cancelled") {
    return {
      attention: false,
      label: "Cancelled",
      notice: "Cancelled. Rows recorded before it stopped are kept.",
      reason: null,
      tone: "neutral",
    };
  }
  if (run.failed > 0) {
    const reason = failedReason(run.failed_by_kind ?? {}, run.failed);
    return {
      attention: true,
      label: "Failed",
      notice: `${reason}. ${plural(run.done, "video")} finished. Each failed row is in the Rows tab with the facts of its call.`,
      reason,
      tone: "bad",
    };
  }
  return {
    attention: false,
    label: "Done",
    notice: null,
    reason: null,
    tone: "good",
  };
}

// Whether a run's progress has to be read again, given its list row and the
// last read. The engine bumps updated_at on a change of state, budget or
// limit, not as videos finish, so a running or paused run (videos in flight
// still finish) is read on every poll, at most once in two seconds across
// every open page. A cancelled run's last videos may still finish: read it
// once a minute. A done run is read again only when its row changes.
export const OPEN_READ_MS = 2000;
export const CANCELLED_READ_MS = 60_000;

export function needsDetailRead(
  run: Pick<JobRun, "status" | "updated_at">,
  last: { at: number; updatedAt: string },
  now: number
): boolean {
  if (last.updatedAt !== run.updated_at) {
    return true;
  }
  const age = now - last.at;
  if (run.status === "running" || run.status === "paused") {
    return age >= OPEN_READ_MS;
  }
  if (run.status === "cancelled") {
    return age >= CANCELLED_READ_MS;
  }
  return false;
}

// Runs from several reads of the list, each once, newest first.
export function mergeRunLists<T extends { id: string; created_at: string }>(
  ...lists: T[][]
): T[] {
  const byId = new Map<string, T>();
  for (const run of lists.flat()) {
    if (!byId.has(run.id)) {
      byId.set(run.id, run);
    }
  }
  return [...byId.values()].sort(
    (a, b) => Date.parse(b.created_at) - Date.parse(a.created_at)
  );
}

export type StatusFilter = "all" | "running" | "attention" | "done";

export function matchesStatus(
  run: JobRunDetail,
  filter: StatusFilter
): boolean {
  if (filter === "all") {
    return true;
  }
  if (filter === "running") {
    return run.status === "running";
  }
  const view = runView(run);
  if (filter === "attention") {
    return view.attention;
  }
  return view.label === "Done";
}

export function matchesText(run: RunSummary, q: string): boolean {
  const needle = q.trim().toLowerCase();
  if (!needle) {
    return true;
  }
  return [run.recipe_name, run.dataset ?? "", run.source ?? "", run.id]
    .join(" ")
    .toLowerCase()
    .includes(needle);
}

export function filterRuns(
  runs: RunSummary[],
  filter: StatusFilter,
  q: string
): RunSummary[] {
  return runs.filter((r) => matchesStatus(r, filter) && matchesText(r, q));
}

export function statusCounts(
  runs: JobRunDetail[]
): Record<StatusFilter, number> {
  return {
    all: runs.length,
    attention: runs.filter((r) => matchesStatus(r, "attention")).length,
    done: runs.filter((r) => matchesStatus(r, "done")).length,
    running: runs.filter((r) => matchesStatus(r, "running")).length,
  };
}

const sameDay = (a: Date, b: Date) =>
  a.getFullYear() === b.getFullYear() &&
  a.getMonth() === b.getMonth() &&
  a.getDate() === b.getDate();

export type JobsSummary = {
  running: number;
  // Videos being worked on across running runs.
  inFlight: number;
  attention: number;
  // Spend of the runs started today (the engine keeps spend per run, not per day).
  spentToday: number;
  startedToday: number;
  videosDone: number;
  videosTotal: number;
  videosFailed: number;
};

export function summarize(runs: JobRunDetail[], now: Date): JobsSummary {
  const today = runs.filter((r) => sameDay(new Date(r.created_at), now));
  const running = runs.filter((r) => r.status === "running");
  return {
    attention: runs.filter((r) => runView(r).attention).length,
    inFlight: running.reduce((a, r) => a + (r.running ?? 0), 0),
    running: running.length,
    spentToday: today.reduce((a, r) => a + (r.spent ?? 0), 0),
    startedToday: today.length,
    videosDone: runs.reduce((a, r) => a + r.done, 0),
    videosFailed: runs.reduce((a, r) => a + r.failed, 0),
    videosTotal: runs.reduce((a, r) => a + r.total, 0),
  };
}

// Seconds left for a running run: seconds per video × videos left ÷ how many
// it runs at once. Null when it is not running or has no timing yet.
export function timeLeftSeconds(run: JobRunDetail): number | null {
  if (run.status !== "running" || !run.seconds_per_item) {
    return null;
  }
  const left = Math.max(0, run.total - run.done - run.failed);
  if (left === 0) {
    return 0;
  }
  const atOnce = Math.max(
    1,
    Math.min(run.current_limit || run.concurrency, left)
  );
  return (run.seconds_per_item * left) / atOnce;
}

export function fmtDuration(seconds: number): string {
  if (seconds < 60) {
    return `${Math.max(1, Math.round(seconds))} s`;
  }
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) {
    return `${minutes} min`;
  }
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return m ? `${h} h ${m} min` : `${h} h`;
}

export function fmtAgo(iso: string, now: Date): string {
  const s = (now.getTime() - new Date(iso).getTime()) / 1000;
  if (s < 45) {
    return "just now";
  }
  if (s < 3600) {
    return `${Math.round(s / 60)} min ago`;
  }
  if (s < 86_400) {
    return `${Math.round(s / 3600)} h ago`;
  }
  const days = Math.round(s / 86_400);
  return days === 1 ? "yesterday" : `${days} days ago`;
}

export function fmtWhen(iso: string): string {
  return new Date(iso).toLocaleString("en-GB", {
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    month: "short",
    year: "numeric",
  });
}

// Where a run's videos came from, in words.
export function sourceLabel(
  run: Pick<RunSummary, "source" | "dataset">
): string {
  if (run.dataset) {
    return run.dataset;
  }
  const source = run.source ?? "";
  const [kind, ...rest] = source.split(":");
  const value = rest.join(":");
  if (kind === "collection") {
    return value;
  }
  if (kind === "sample") {
    return `Sample ${value}`;
  }
  if (kind === "retry") {
    return `Retry of ${value}`;
  }
  return "A list of videos";
}

// The run a retry was made from, when it is one.
export function retryOf(run: Pick<RunSummary, "source">): string | null {
  const m = /^retry:(.+)$/.exec(run.source ?? "");
  return m ? m[1] : null;
}

export type ActionKey =
  | "pause"
  | "cancel"
  | "resume"
  | "raise_budget"
  | "retry";

// What can be done to a run in its state: the first is the primary action.
export function actionsFor(run: JobRunDetail): ActionKey[] {
  if (run.status === "running") {
    return ["pause", "cancel"];
  }
  if (run.status === "paused") {
    if (run.pause_reason === "budget") {
      return ["raise_budget", "cancel"];
    }
    if (
      run.pause_reason === "spend_cap" ||
      run.pause_reason === "engine_paused"
    ) {
      // It carries on by itself; resuming by hand would only pause it again.
      return ["cancel"];
    }
    return ["resume", "raise_budget", "cancel"];
  }
  return run.failed > 0 ? ["retry"] : [];
}

// A budget typed by a person, checked before it is sent: a number above what
// the run has spent (it would pause again at once otherwise) and within the
// most one run may be given.
export function parseBudget(
  input: string,
  spent: number,
  max: number
): { ok: true; value: number } | { ok: false; message: string } {
  const value = Number(input.trim().replace(/^\$/, ""));
  if (!input.trim() || !Number.isFinite(value) || value <= 0) {
    return { message: "Enter a budget in dollars.", ok: false };
  }
  if (value <= spent) {
    return {
      message: `The run has spent ${fmtUsd(spent)}; the budget has to be more than that.`,
      ok: false,
    };
  }
  if (value > max) {
    return { message: `At most ${fmtUsd(max)} for one run.`, ok: false };
  }
  return { ok: true, value: Math.round(value * 100) / 100 };
}

const num = (v: number | null | undefined) =>
  typeof v === "number" ? v.toLocaleString("en-US") : null;

// The facts of one call, in short: how it ended and what it used.
export function callFacts(call: CallBrief): string[] {
  if (!call.kept) {
    return ["call record no longer kept"];
  }
  const facts: string[] = [];
  if (call.kind === "agent") {
    if (call.finish_reason) {
      facts.push(`session ended: ${call.finish_reason}`);
    }
    if (typeof call.model_requests === "number") {
      facts.push(
        typeof call.max_turns === "number"
          ? `${num(call.model_requests)} model requests, at most ${num(call.max_turns)} turns`
          : `${num(call.model_requests)} model requests`
      );
    }
    if (typeof call.tool_calls === "number") {
      facts.push(plural(call.tool_calls, "tool call"));
    }
  } else if (call.finish_reason) {
    facts.push(`finish reason: ${call.finish_reason}`);
  }
  if (typeof call.tokens_out === "number") {
    facts.push(
      typeof call.max_tokens === "number"
        ? `${num(call.tokens_out)} of ${num(call.max_tokens)} tokens out`
        : `${num(call.tokens_out)} tokens out`
    );
  }
  if (typeof call.tokens_in === "number") {
    facts.push(`${num(call.tokens_in)} tokens in`);
  }
  if (call.answer_chars === 0) {
    facts.push("answer empty");
  }
  const failedCheck = (call.checks ?? []).find((c) => !c.ok);
  if (failedCheck) {
    facts.push(`check failed: ${failedCheck.check}`);
  }
  return facts;
}

// A failed or dropped row's facts: its kind, then its last call's.
export function rowFacts(row: StepRow): string[] {
  const last = row.calls.at(-1);
  return [
    ...(row.error_kind ? [row.error_kind] : []),
    ...(last ? callFacts(last) : []),
    ...(row.attempts > 1 ? [`${row.attempts} attempts`] : []),
  ];
}

// A row's output on one line, as JSON with a space after each comma and
// colon, so it wraps between values rather than inside them.
export function outputText(output: unknown): string {
  if (output === null || output === undefined) {
    return "";
  }
  if (typeof output === "string") {
    return output;
  }
  return JSON.stringify(output, null, 1).replace(/\n\s*/g, " ");
}

// A row's place in its video, in seconds: "12.5–20 s", or null for a row with
// no time.
export function rowSpan(row: {
  start: number | null;
  end: number | null;
}): string | null {
  if (row.start === null || row.start === undefined) {
    return null;
  }
  const t = (s: number) => `${Math.round(s * 100) / 100}`;
  return row.end === null || row.end === undefined || row.end === row.start
    ? `at ${t(row.start)} s`
    : `${t(row.start)}–${t(row.end)} s`;
}

// Manifest files in the order a person reads them: the manifest, then prompts,
// schemas, code, the rest.
export function manifestFiles(files: Record<string, string>): string[] {
  const rank = (p: string) =>
    p === "manifest.yaml"
      ? 0
      : p.startsWith("prompts/")
        ? 1
        : p.startsWith("schemas/")
          ? 2
          : p.startsWith("steps/")
            ? 3
            : 4;
  return Object.keys(files).sort(
    (a, b) => rank(a) - rank(b) || a.localeCompare(b)
  );
}
