"use client";

import { AlertCircleIcon } from "lucide-react";
import {
  type ChangeEvent,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { Cell, CellGrid, CornerBox, Eyebrow } from "@/components/ds";
import { PageHeader, PromptField } from "@/components/library/page-header";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import type { EngineStatus } from "@/lib/engine-status";
import {
  filterRuns,
  fmtUsd,
  plural,
  type StatusFilter,
  statusCounts,
  summarize,
} from "@/lib/jobs/shape";
import type { RunSummary } from "@/lib/jobs/types";
import { cn } from "@/lib/utils";
import { EmptyNote } from "./parts";
import type { OnRunAction } from "./run-actions";
import { RunDetail } from "./run-detail";
import { RunList } from "./run-list";

const FILTERS: { key: StatusFilter; label: string }[] = [
  { key: "all", label: "All" },
  { key: "running", label: "Running" },
  { key: "attention", label: "Needs attention" },
  { key: "done", label: "Done" },
];

// The jobs page as it draws: given the runs, the engine's own report and the
// selected run, everything else is decided here. The container (jobs-page.tsx)
// reads the data and keeps the selection in the address.
export function JobsView({
  runs,
  error,
  engine,
  selected,
  extraRun,
  maxBudgetUsd,
  now,
  onSelect,
  onAction,
}: {
  runs: RunSummary[] | undefined;
  error?: string;
  engine?: EngineStatus | null;
  selected: string | null;
  // The selected run when the list does not have it (a link to an older run).
  extraRun?: RunSummary | null;
  maxBudgetUsd: number;
  now: Date;
  onSelect: (id: string) => void;
  onAction: OnRunAction;
}) {
  const [filter, setFilter] = useState<StatusFilter>("all");
  const [q, setQ] = useState("");
  const detailRef = useRef<HTMLDivElement>(null);
  const all = runs ?? [];
  const visible = filterRuns(all, filter, q);
  const counts = statusCounts(all);
  const summary = summarize(all, now);
  const chosen =
    all.find((r) => r.id === selected) ??
    (extraRun && extraRun.id === selected ? extraRun : null);
  // As in the mock: when the selected run is filtered out, show the first that is left.
  const shown =
    chosen && (visible.some((r) => r.id === chosen.id) || !all.includes(chosen))
      ? chosen
      : (visible[0] ?? null);

  // On narrow screens the detail sits under the list: bring it into view.
  const select = useCallback(
    (id: string) => {
      onSelect(id);
      if (window.matchMedia("(max-width: 1279px)").matches) {
        requestAnimationFrame(() =>
          detailRef.current?.scrollIntoView({
            behavior: "smooth",
            block: "start",
          })
        );
      }
    },
    [onSelect]
  );
  const pickFilter = useCallback(
    (value: string) => setFilter(value as StatusFilter),
    []
  );
  const typeQuery = useCallback(
    (e: ChangeEvent<HTMLInputElement>) => setQ(e.target.value),
    []
  );

  return (
    <div className="mx-auto flex w-full max-w-[1440px] flex-col gap-7 px-4 pt-8 pb-16 md:px-10">
      <PageHeader
        actions={<EngineKey status={engine} />}
        breadcrumb={runs ? `Jobs · ${plural(all.length, "run")}` : "Jobs"}
        description="Annotation runs started from coding agents: what is running, what waits on someone, what it cost and what came out."
        live={summary.running > 0}
        title="Jobs"
      />

      {runs ? (
        <>
          {/* A failed re-read keeps what was read last, and says so. */}
          {error ? (
            <ErrorState
              message={error}
              title="The latest could not be read. This is what was read before; it will try again."
            />
          ) : null}
          <SummaryCells summary={summary} />
          <div className="flex flex-wrap items-center gap-3">
            <Tabs onValueChange={pickFilter} value={filter}>
              <TabsList aria-label="Filter runs by state">
                {FILTERS.map(({ key, label }) => (
                  <TabsTrigger key={key} value={key}>
                    {label}
                    <span className="font-ds-mono text-[11px] text-text-faint">
                      {counts[key]}
                    </span>
                  </TabsTrigger>
                ))}
              </TabsList>
            </Tabs>
            <span className="flex-1" />
            <PromptField className="w-full sm:w-80">
              <input
                aria-label="Filter by manifest or dataset"
                className="min-w-0 flex-1 bg-transparent text-[13px] text-foreground outline-none placeholder:text-text-faint"
                onChange={typeQuery}
                placeholder="Filter by manifest or dataset"
                type="search"
                value={q}
              />
            </PromptField>
          </div>
          <div className="grid grid-cols-1 items-start gap-6 xl:grid-cols-[minmax(0,1fr)_minmax(0,1.15fr)]">
            <RunList
              emptyText={
                all.length === 0
                  ? "No jobs yet. Jobs are started from a coding agent connected to this Studio: ask it to label, filter or extract something across a dataset."
                  : "No jobs match."
              }
              now={now}
              onSelect={select}
              runs={visible}
              selected={shown?.id ?? null}
            />
            <div className="scroll-mt-6" ref={detailRef}>
              {shown ? (
                <RunDetail
                  key={shown.id}
                  maxBudgetUsd={maxBudgetUsd}
                  now={now}
                  onAction={onAction}
                  onSelectRun={select}
                  run={shown}
                />
              ) : (
                <CornerBox>
                  <EmptyNote>Pick a job to see it.</EmptyNote>
                </CornerBox>
              )}
            </div>
          </div>
        </>
      ) : error ? (
        <ErrorState message={error} title="The jobs could not be read." />
      ) : (
        <>
          <Skeleton className="h-[104px] rounded-none" />
          <div className="grid grid-cols-1 gap-6 xl:grid-cols-[minmax(0,1fr)_minmax(0,1.15fr)]">
            <Skeleton className="h-[480px] rounded-none" />
            <Skeleton className="h-[480px] rounded-none" />
          </div>
        </>
      )}
    </div>
  );
}

function SummaryCells({ summary }: { summary: ReturnType<typeof summarize> }) {
  const cells = [
    {
      k: "Running now",
      live: summary.running > 0,
      sub:
        summary.running > 0
          ? `${plural(summary.inFlight, "video")} being worked on`
          : "nothing is running",
      v: summary.running.toLocaleString("en-US"),
    },
    {
      k: "Needs attention",
      sub: "paused, or finished with failed videos",
      v: summary.attention.toLocaleString("en-US"),
    },
    {
      // What today's runs spent so far. The engine's whole spend today
      // (questions included) is in the header.
      k: "Spent by today's runs",
      sub:
        summary.startedToday > 0
          ? `${plural(summary.startedToday, "run")} started today`
          : "no run started today",
      v: fmtUsd(summary.spentToday),
    },
    {
      k: "Videos done",
      sub: summary.videosFailed
        ? `of ${summary.videosTotal.toLocaleString("en-US")}, ${summary.videosFailed.toLocaleString("en-US")} failed`
        : `of ${summary.videosTotal.toLocaleString("en-US")} in these runs`,
      v: summary.videosDone.toLocaleString("en-US"),
    },
  ];
  return (
    <CellGrid
      aria-label="Summary"
      className="grid-cols-2 xl:grid-cols-4"
      role="group"
      // Four across on a wide screen, two on a narrow one, never a gap.
      style={{ gridTemplateColumns: undefined }}
    >
      {cells.map((c) => (
        <Cell className="px-4 py-3.5" key={c.k}>
          <Eyebrow live={c.live}>{c.k}</Eyebrow>
          <div className="mt-1.5 font-medium text-[24px] tracking-[-0.02em] tabular-nums">
            {c.v}
          </div>
          <div className="text-[12.5px] text-muted-foreground">{c.sub}</div>
        </Cell>
      ))}
    </CellGrid>
  );
}

// The server's key, as an admin sees it: the engine's daily cap and today's
// spend. Which model key a user's run uses comes with the relay.
function EngineKey({ status }: { status?: EngineStatus | null }) {
  if (!status) {
    return null;
  }
  const tone =
    status.paused || status.cap_reached ? "bg-text-faint" : "bg-good";
  const words = status.paused
    ? "Engine paused"
    : status.cap_reached
      ? "Daily cap reached"
      : "Server key in use";
  return (
    <div className="flex flex-wrap items-center gap-2.5 rounded-md border border-line bg-panel px-3 py-2 text-[13px]">
      <span aria-hidden="true" className={cn("size-1.5 rounded-full", tone)} />
      <span className="font-medium">{words}</span>
      <span className="inline-flex h-6 items-center rounded-sm border border-line-strong px-2 font-ds-mono text-[11px] text-text-secondary">
        {status.daily_spend_cap_usd
          ? `daily cap ${fmtUsd(status.daily_spend_cap_usd)}, ${fmtUsd(status.spend_today_usd)} used`
          : `${fmtUsd(status.spend_today_usd)} today, no daily cap`}
      </span>
    </div>
  );
}

function ErrorState({ message, title }: { message: string; title: string }) {
  return (
    <div className="flex items-start gap-2.5 border border-line bg-panel px-4 py-3.5 text-[13px]">
      <AlertCircleIcon className="mt-0.5 size-4 shrink-0 text-bad" />
      <div>
        <div className="font-medium">{title}</div>
        <div className="mt-0.5 font-ds-mono text-[12px] text-muted-foreground">
          {message}
        </div>
      </div>
    </div>
  );
}

// Re-render now and then so "12 min ago" stays true.
export function useNow(everyMs = 30_000): Date {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const t = setInterval(() => setNow(new Date()), everyMs);
    return () => clearInterval(t);
  }, [everyMs]);
  return now;
}
