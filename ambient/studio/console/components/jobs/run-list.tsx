"use client";

import { type MouseEvent, useCallback } from "react";
import { Chip } from "@/components/ds";
import { fmtAgo, fmtUsd, runView, sourceLabel } from "@/lib/jobs/shape";
import type { RunSummary } from "@/lib/jobs/types";
import { cn } from "@/lib/utils";
import { EmptyNote, ProgressBar, RunPill, videosLine } from "./parts";

// One entry per run: state, manifest and version, trial or full, dataset, how
// long ago, videos done of total with a bar, spend of budget. A paused or
// failed run says why on the entry.
export function RunList({
  runs,
  selected,
  onSelect,
  now,
  emptyText,
}: {
  runs: RunSummary[];
  selected: string | null;
  onSelect: (id: string) => void;
  now: Date;
  emptyText: string;
}) {
  if (runs.length === 0) {
    return (
      <div className="border border-line bg-panel">
        <EmptyNote>{emptyText}</EmptyNote>
      </div>
    );
  }
  return (
    <ul aria-label="Runs" className="border border-line bg-panel">
      {runs.map((run) => (
        <li className="border-line border-b last:border-b-0" key={run.id}>
          <RunEntry
            now={now}
            onSelect={onSelect}
            run={run}
            selected={run.id === selected}
          />
        </li>
      ))}
    </ul>
  );
}

function RunEntry({
  run,
  selected,
  onSelect,
  now,
}: {
  run: RunSummary;
  selected: boolean;
  onSelect: (id: string) => void;
  now: Date;
}) {
  const view = runView(run);
  const click = useCallback(
    (e: MouseEvent<HTMLButtonElement>) => onSelect(e.currentTarget.value),
    [onSelect]
  );
  return (
    <button
      aria-current={selected ? "true" : undefined}
      className={cn(
        "grid w-full grid-cols-1 gap-3 border-l-2 px-4 py-3.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-[3px] focus-visible:ring-ring/40 focus-visible:ring-inset sm:grid-cols-[minmax(0,1fr)_164px] sm:gap-4",
        selected
          ? "border-l-brand bg-panel-raised"
          : "border-l-transparent hover:bg-wash"
      )}
      onClick={click}
      type="button"
      value={run.id}
    >
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-2">
          <RunPill run={run} />
          <span className="truncate font-medium tracking-[-0.015em]">
            {run.recipe_name}
          </span>
          <Chip>v{run.recipe_version}</Chip>
          <Chip>{run.kind}</Chip>
        </div>
        <div className="mt-1.5 truncate text-[12.5px] text-muted-foreground">
          {sourceLabel(run)} · {fmtAgo(run.created_at, now)}
        </div>
        {view.reason ? (
          <div
            className={cn(
              "mt-1 text-[12.5px]",
              view.tone === "bad" ? "text-bad" : "text-text-secondary"
            )}
          >
            {view.reason}
          </div>
        ) : null}
        {run.details_error ? (
          <div
            className="mt-1 font-ds-mono text-[11.5px] text-muted-foreground"
            title={run.details_error}
          >
            Progress could not be read just now; showing the last read.
          </div>
        ) : null}
      </div>
      <div className="text-[12px] text-muted-foreground tabular-nums sm:text-right">
        <div>{videosLine(run)}</div>
        <ProgressBar
          className="my-1.5"
          done={run.done}
          failed={run.failed}
          total={run.total}
        />
        <div>
          {fmtUsd(run.spent)}
          {run.budget_usd ? ` of ${fmtUsd(run.budget_usd)}` : ""}
        </div>
      </div>
    </button>
  );
}
