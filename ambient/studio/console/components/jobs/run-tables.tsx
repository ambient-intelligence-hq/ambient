"use client";

import { ArrowRightIcon, XIcon } from "lucide-react";
import {
  type MouseEvent,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import useSWRInfinite from "swr/infinite";
import { Chip, StatusPill, type StatusTone } from "@/components/ds";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { jobsPath } from "@/lib/jobs/client";
import {
  fmtDuration,
  fmtUsd,
  outputText,
  rowFacts,
  rowSpan,
} from "@/lib/jobs/shape";
import type {
  ItemsPage,
  JobItem,
  JobStep,
  RowsPage,
  RunSummary,
  StepRow,
} from "@/lib/jobs/types";
import { cn } from "@/lib/utils";
import { EmptyNote, TH } from "./parts";

const ROWS_PAGE = 100;
const ITEMS_PAGE = 200;
const POLL_MS = 5000;

// Pages of a list, fetched one after another as "Show more" asks, read again
// while the run runs, and once more when its state changes (polling has
// stopped by then, and global mutate does not reach useSWRInfinite keys).
function usePages<P extends { data: T[]; has_more: boolean }, T>(
  run: RunSummary,
  getKey: (index: number, previous: P | null) => string | null
) {
  const running = run.status === "running";
  const pages = useSWRInfinite<P>(getKey, {
    keepPreviousData: true,
    refreshInterval: running ? POLL_MS : 0,
    revalidateAll: running,
  });
  const { mutate } = pages;
  const lastStatus = useRef(run.status);
  useEffect(() => {
    if (lastStatus.current !== run.status) {
      lastStatus.current = run.status;
      mutate();
    }
  }, [mutate, run.status]);
  const loaded = pages.data ?? [];
  const last = loaded.at(-1);
  return {
    error: pages.error as Error | undefined,
    hasMore: Boolean(last?.has_more),
    items: loaded.flatMap((p) => p.data),
    loading: !pages.data,
    loadingMore: pages.isValidating && pages.size > loaded.length,
    more: () => pages.setSize(pages.size + 1),
  };
}

type RowState = "all" | "failed" | "ok" | "dropped";

// The step a person most likely wants first: the first with failed rows, else
// the last (the manifest's result).
export function defaultStep(steps: JobStep[]): string | null {
  return steps.find((s) => s.failed > 0)?.id ?? steps.at(-1)?.id ?? null;
}

export function RowsPane({
  run,
  steps,
  videoId,
  onClearVideo,
  onOpenCall,
}: {
  run: RunSummary;
  steps: JobStep[] | undefined;
  videoId: string | null;
  onClearVideo: () => void;
  onOpenCall: (callId: string) => void;
}) {
  const [picked, setPicked] = useState<string | null>(null);
  const [state, setState] = useState<RowState>("all");
  const pickStep = useCallback((value: string) => setPicked(value), []);
  const pickState = useCallback(
    (value: string) => setState(value as RowState),
    []
  );
  const step = picked ?? (steps ? defaultStep(steps) : null);
  const info = steps?.find((s) => s.id === step);
  // Pages by offset (the engine's next_offset).
  const rows = usePages<RowsPage, StepRow>(run, (index, previous) =>
    step && (index === 0 || previous?.has_more)
      ? jobsPath(`runs/${run.id}/rows`, {
          limit: ROWS_PAGE,
          offset: previous?.next_offset ?? 0,
          state: state === "all" ? undefined : state,
          step,
          video_id: videoId ?? undefined,
        })
      : null
  );

  if (!steps) {
    return <Skeleton className="h-64 rounded-none" />;
  }
  if (!step) {
    return <EmptyNote>This manifest has no steps.</EmptyNote>;
  }
  const counts: Record<RowState, number | undefined> = {
    all: info ? info.ok + info.failed + info.dropped : undefined,
    dropped: info?.dropped,
    failed: info?.failed,
    ok: info?.ok,
  };
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <Tabs onValueChange={pickStep} value={step}>
          <TabsList aria-label="Step">
            {steps.map((s) => (
              <TabsTrigger key={s.id} value={s.id}>
                {s.id}
                {s.failed ? (
                  <span className="font-ds-mono text-[11px] text-bad">
                    {s.failed}
                  </span>
                ) : null}
              </TabsTrigger>
            ))}
          </TabsList>
        </Tabs>
        <Tabs onValueChange={pickState} value={state}>
          <TabsList aria-label="Row state">
            {(["all", "failed", "ok", "dropped"] as const).map((s) => (
              <TabsTrigger key={s} value={s}>
                {s === "all"
                  ? "All"
                  : s === "ok"
                    ? "OK"
                    : s[0].toUpperCase() + s.slice(1)}
                {counts[s] === undefined ? null : (
                  <span className="font-ds-mono text-[11px] text-text-faint">
                    {counts[s]?.toLocaleString("en-US")}
                  </span>
                )}
              </TabsTrigger>
            ))}
          </TabsList>
        </Tabs>
        {videoId ? (
          <Chip className="gap-1 pr-1">
            {videoId}
            <button
              aria-label="Show rows of every video"
              className="rounded-sm p-0.5 hover:bg-wash"
              onClick={onClearVideo}
              type="button"
            >
              <XIcon className="size-3" />
            </button>
          </Chip>
        ) : null}
      </div>
      {rows.error ? (
        <p className="font-ds-mono text-[12px] text-bad">
          {rows.error.message}
        </p>
      ) : rows.loading ? (
        <Skeleton className="h-64 rounded-none" />
      ) : rows.items.length === 0 ? (
        <div className="border border-line">
          <EmptyNote>
            {state === "all"
              ? "No rows recorded for this step yet."
              : `No ${state} rows.`}
          </EmptyNote>
        </div>
      ) : (
        <>
          <div className="border border-line">
            <Table className="min-w-[560px]">
              <TableHeader>
                <TableRow className="border-line hover:bg-transparent">
                  <TableHead className={TH}>Moment</TableHead>
                  <TableHead className={TH}>State</TableHead>
                  <TableHead className={TH}>Output, or what happened</TableHead>
                  <TableHead className={cn(TH, "text-right")}>Cost</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.items.map((row) => (
                  <RowLine key={row.row_id} onOpenCall={onOpenCall} row={row} />
                ))}
              </TableBody>
            </Table>
          </div>
          <div className="flex flex-wrap items-center gap-3 text-[12.5px] text-muted-foreground">
            <span>
              Showing {rows.items.length.toLocaleString("en-US")}
              {counts[state] !== undefined && !videoId
                ? ` of ${counts[state]?.toLocaleString("en-US")}`
                : ""}{" "}
              rows of step {step}. A failed row shows the facts of its call.
            </span>
            {rows.hasMore ? (
              <Button
                disabled={rows.loadingMore}
                onClick={rows.more}
                size="xs"
                variant="outline"
              >
                {rows.loadingMore ? "Reading…" : "Show more"}
              </Button>
            ) : null}
          </div>
        </>
      )}
    </div>
  );
}

const ROW_TONE: Record<StepRow["state"], StatusTone> = {
  dropped: "neutral",
  failed: "bad",
  ok: "good",
};

function RowLine({
  row,
  onOpenCall,
}: {
  row: StepRow;
  onOpenCall: (callId: string) => void;
}) {
  const call = [...row.calls].reverse().find((c) => c.kept);
  const open = useCallback(
    (e: MouseEvent<HTMLButtonElement>) => onOpenCall(e.currentTarget.value),
    [onOpenCall]
  );
  const facts = row.state === "ok" ? [] : rowFacts(row);
  return (
    <TableRow className="border-line hover:bg-wash">
      <TableCell className="py-3" title={row.moment_id ?? undefined}>
        <div className="font-ds-mono text-[12px]">{row.video_id}</div>
        {rowSpan(row) ? (
          <div className="mt-0.5 whitespace-nowrap font-ds-mono text-[11.5px] text-muted-foreground">
            {rowSpan(row)}
          </div>
        ) : null}
      </TableCell>
      <TableCell className="py-3">
        <StatusPill tone={ROW_TONE[row.state]}>{row.state}</StatusPill>
      </TableCell>
      <TableCell className="min-w-[240px] py-3">
        {row.state === "ok" ? (
          <p className="line-clamp-4 break-words font-ds-mono text-[12px] text-text-secondary">
            {outputText(row.output)}
          </p>
        ) : (
          <div className="flex flex-col gap-1.5">
            {facts.length ? (
              <p className="font-ds-mono text-[11.5px] text-bad [overflow-wrap:anywhere]">
                {facts.join(" · ")}
              </p>
            ) : null}
            {row.error ? (
              <p className="line-clamp-2 font-ds-mono text-[11.5px] text-muted-foreground [overflow-wrap:anywhere]">
                {row.error}
              </p>
            ) : null}
            {call ? (
              <button
                className="group inline-flex w-fit items-center gap-1 text-[12.5px] text-text-secondary underline-offset-[3px] hover:text-foreground hover:underline"
                onClick={open}
                type="button"
                value={call.call_id}
              >
                Open the call record
                <ArrowRightIcon className="size-3.5 transition-transform group-hover:translate-x-0.5" />
              </button>
            ) : null}
          </div>
        )}
      </TableCell>
      <TableCell className="whitespace-nowrap py-3 text-right font-ds-mono text-[12px] text-muted-foreground">
        {row.cost_usd ? fmtUsd(row.cost_usd) : ""}
      </TableCell>
    </TableRow>
  );
}

const ITEM_TONE: Record<string, StatusTone> = {
  done: "good",
  failed: "bad",
  pending: "neutral",
  running: "live",
};

const ITEM_LABEL: Record<string, string> = {
  done: "done",
  failed: "failed",
  pending: "waiting",
  running: "running",
};

export function VideosPane({
  run,
  onShowRows,
}: {
  run: RunSummary;
  onShowRows?: (videoId: string) => void;
}) {
  const showRows = useCallback(
    (e: MouseEvent<HTMLButtonElement>) => onShowRows?.(e.currentTarget.value),
    [onShowRows]
  );
  // Pages by position (the engine's last_position, passed as after).
  const items = usePages<ItemsPage, JobItem>(run, (index, previous) =>
    index === 0 || previous?.has_more
      ? jobsPath(`runs/${run.id}/items`, {
          after: previous?.last_position ?? -1,
          limit: ITEMS_PAGE,
        })
      : null
  );
  if (items.error) {
    return (
      <p className="font-ds-mono text-[12px] text-bad">{items.error.message}</p>
    );
  }
  if (items.loading) {
    return <Skeleton className="h-64 rounded-none" />;
  }
  if (items.items.length === 0) {
    return <EmptyNote>This run has no videos.</EmptyNote>;
  }
  return (
    <div className="flex flex-col gap-3">
      <div className="border border-line">
        <Table className="min-w-[560px]">
          <TableHeader>
            <TableRow className="border-line hover:bg-transparent">
              <TableHead className={TH}>Video</TableHead>
              <TableHead className={TH}>State</TableHead>
              <TableHead className={cn(TH, "text-right")}>Rows</TableHead>
              <TableHead className={cn(TH, "text-right")}>Took</TableHead>
              <TableHead className={cn(TH, "text-right")}>Cost</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {items.items.map((item) => (
              <TableRow
                className="border-line hover:bg-wash"
                key={item.item_id}
              >
                <TableCell className="py-3">
                  <div className="font-ds-mono text-[12px]">{item.item_id}</div>
                  {onShowRows ? (
                    <button
                      className="mt-1 text-[12px] text-muted-foreground underline-offset-[3px] hover:text-foreground hover:underline"
                      onClick={showRows}
                      type="button"
                      value={item.item_id}
                    >
                      Its rows
                    </button>
                  ) : null}
                </TableCell>
                <TableCell className="py-3">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <StatusPill tone={ITEM_TONE[item.state] ?? "neutral"}>
                      {ITEM_LABEL[item.state] ?? item.state}
                    </StatusPill>
                    {item.error_kind ? (
                      <span className="font-ds-mono text-[11.5px] text-bad">
                        {item.error_kind}
                      </span>
                    ) : null}
                    {item.reused_from ? <Chip dashed>reused</Chip> : null}
                  </div>
                  {item.attempts > 1 ? (
                    <div className="mt-1 text-[12px] text-muted-foreground">
                      {item.attempts} attempts
                    </div>
                  ) : null}
                </TableCell>
                <TableCell className="py-3 text-right tabular-nums">
                  {typeof item.output?.rows === "number"
                    ? item.output.rows
                    : ""}
                </TableCell>
                <TableCell className="whitespace-nowrap py-3 text-right font-ds-mono text-[12px] text-muted-foreground">
                  {item.seconds ? fmtDuration(item.seconds) : ""}
                </TableCell>
                <TableCell className="whitespace-nowrap py-3 text-right font-ds-mono text-[12px] text-muted-foreground">
                  {item.cost_usd ? fmtUsd(item.cost_usd) : ""}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
      <div className="flex flex-wrap items-center gap-3 text-[12.5px] text-muted-foreground">
        <span>
          Showing {items.items.length.toLocaleString("en-US")} of{" "}
          {run.total.toLocaleString("en-US")} videos, in the order the run takes
          them.
        </span>
        {items.hasMore ? (
          <Button
            disabled={items.loadingMore}
            onClick={items.more}
            size="xs"
            variant="outline"
          >
            {items.loadingMore ? "Reading…" : "Show more"}
          </Button>
        ) : null}
      </div>
    </div>
  );
}
