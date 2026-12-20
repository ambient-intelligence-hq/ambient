"use client";

import { ArrowRightIcon } from "lucide-react";
import {
  type MouseEvent,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import useSWR, { useSWRConfig } from "swr";
import { Chip, CornerBox, Eyebrow } from "@/components/ds";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { jobsPath } from "@/lib/jobs/client";
import {
  fmtAgo,
  fmtDuration,
  fmtUsd,
  fmtWhen,
  manifestFiles,
  retryOf,
  runView,
  sourceLabel,
  timeLeftSeconds,
} from "@/lib/jobs/shape";
import type {
  JobRecipe,
  JobStep,
  RunSummary,
  StepsPage,
} from "@/lib/jobs/types";
import { cn } from "@/lib/utils";
import { CallRecordSheet } from "./call-record";
import { EmptyNote, Facts, RunPill, videosLine } from "./parts";
import { type OnRunAction, RunActions } from "./run-actions";
import { RowsPane, VideosPane } from "./run-tables";

export type DetailTab = "overview" | "rows" | "videos" | "manifest";

// A running run is read again this often.
export const RUN_POLL_MS = 3000;

// The selected run, in the screen's one CornerBox: its state, what can be done
// to it, and four tabs. While it runs it is read every few seconds.
export function RunDetail({
  run: listed,
  now,
  maxBudgetUsd,
  onAction,
  onSelectRun,
  initialTab = "overview",
}: {
  run: RunSummary;
  now: Date;
  maxBudgetUsd: number;
  onAction: OnRunAction;
  onSelectRun: (id: string) => void;
  // For stories and links: the tab to open on.
  initialTab?: DetailTab;
}) {
  const live = useSWR<RunSummary>(jobsPath(`runs/${listed.id}`), {
    fallbackData: listed,
    refreshInterval: (latest) =>
      (latest ?? listed).status === "running" ? RUN_POLL_MS : 0,
  });
  const run = live.data ?? listed;
  const running = run.status === "running";
  const steps = useSWR<StepsPage>(
    run.manifest ? jobsPath(`runs/${run.id}/steps`) : null,
    { refreshInterval: running ? RUN_POLL_MS : 0 }
  );
  const { mutate } = useSWRConfig();

  // The list is read on its own clock. When it sees the run change (an agent
  // resumed or cancelled it), read the run again: a run that is not running
  // is not polled here.
  const reread = live.mutate;
  useEffect(() => {
    if (listed.status !== undefined && listed.updated_at !== undefined) {
      reread();
    }
  }, [listed.status, listed.updated_at, reread]);

  // When the run's state changes, its steps, rows and videos change one last
  // time after polling stops: read them once more.
  const lastStatus = useRef(run.status);
  useEffect(() => {
    if (lastStatus.current === run.status) {
      return;
    }
    lastStatus.current = run.status;
    const prefix = jobsPath(`runs/${run.id}/`);
    mutate((key) => typeof key === "string" && key.startsWith(prefix));
  }, [mutate, run.id, run.status]);
  const [tab, setTab] = useState<DetailTab>(initialTab);
  const [videoFilter, setVideoFilter] = useState<string | null>(null);
  const [callId, setCallId] = useState<string | null>(null);
  const view = runView(run);

  const showVideoRows = useCallback((videoId: string) => {
    setVideoFilter(videoId);
    setTab("rows");
  }, []);
  const pickTab = useCallback(
    (value: string) => setTab(value as DetailTab),
    []
  );
  const clearVideo = useCallback(() => setVideoFilter(null), []);
  const closeCall = useCallback(() => setCallId(null), []);

  return (
    <CornerBox aria-label={`Run ${run.id}`} role="region">
      <div className="border-line border-b px-5 pt-5 pb-4">
        <div className="flex flex-wrap items-center gap-2">
          <RunPill run={run} />
          <Chip>{run.kind}</Chip>
          {retryOf(run) ? <Chip dashed>retry</Chip> : null}
        </div>
        <h2 className="mt-2.5 font-medium text-[21px] leading-tight tracking-[-0.015em]">
          {run.recipe_name}{" "}
          <span className="font-normal text-muted-foreground">
            v{run.recipe_version}
          </span>
        </h2>
        <p className="mt-1 text-[13px] text-muted-foreground tabular-nums">
          {sourceLabel(run)} · {videosLine(run)} · {fmtUsd(run.spent)}
          {run.budget_usd ? ` of ${fmtUsd(run.budget_usd)}` : ""}
        </p>
        {view.notice ? (
          <p className="mt-3 rounded-md border border-line-strong border-dashed bg-panel-raised px-3.5 py-2.5 text-[13px] text-text-secondary">
            {view.notice}
          </p>
        ) : null}
        <RunActions
          key={run.id}
          maxBudgetUsd={maxBudgetUsd}
          onAction={onAction}
          run={run}
        />
      </div>
      <Tabs className="gap-0" onValueChange={pickTab} value={tab}>
        <div className="border-line border-b px-5 py-3">
          <TabsList aria-label="Run detail">
            <TabsTrigger value="overview">Overview</TabsTrigger>
            <TabsTrigger disabled={!run.manifest} value="rows">
              Rows
            </TabsTrigger>
            <TabsTrigger value="videos">Videos</TabsTrigger>
            <TabsTrigger value="manifest">
              {run.manifest ? "Manifest" : "Recipe"}
            </TabsTrigger>
          </TabsList>
        </div>
        <TabsContent className="px-5 pt-5 pb-6" value="overview">
          <Overview
            now={now}
            onSelectRun={onSelectRun}
            onViewTab={pickTab}
            run={run}
            steps={steps.data?.data}
            stepsError={steps.error as Error | undefined}
          />
        </TabsContent>
        <TabsContent className="px-5 pt-5 pb-6" value="rows">
          {run.manifest ? (
            <RowsPane
              onClearVideo={clearVideo}
              onOpenCall={setCallId}
              run={run}
              steps={steps.data?.data}
              videoId={videoFilter}
            />
          ) : null}
        </TabsContent>
        <TabsContent className="px-5 pt-5 pb-6" value="videos">
          <VideosPane
            onShowRows={run.manifest ? showVideoRows : undefined}
            run={run}
          />
        </TabsContent>
        <TabsContent className="px-5 pt-5 pb-6" value="manifest">
          <ManifestPane run={run} />
        </TabsContent>
      </Tabs>
      <CallRecordSheet callId={callId} onClose={closeCall} />
    </CornerBox>
  );
}

// A text link with a trailing arrow that hands its value to onPress.
function TextButton({
  value,
  onPress,
  children,
}: {
  value: string;
  onPress: (value: string) => void;
  children: React.ReactNode;
}) {
  const click = useCallback(
    (e: MouseEvent<HTMLButtonElement>) => onPress(e.currentTarget.value),
    [onPress]
  );
  return (
    <button
      className="group inline-flex items-center gap-1 text-[13px] text-text-secondary underline-offset-[3px] hover:text-foreground hover:underline"
      onClick={click}
      type="button"
      value={value}
    >
      {children}
      <ArrowRightIcon className="size-3.5 transition-transform group-hover:translate-x-0.5" />
    </button>
  );
}

function Overview({
  run,
  steps,
  stepsError,
  now,
  onViewTab,
  onSelectRun,
}: {
  run: RunSummary;
  steps: JobStep[] | undefined;
  stepsError?: Error;
  now: Date;
  onViewTab: (tab: string) => void;
  onSelectRun: (id: string) => void;
}) {
  const left = timeLeftSeconds(run);
  const from = retryOf(run);
  const publishes = (steps ?? [])
    .filter((s) => s.publish)
    .map((s) => s.publish);
  return (
    <div className="flex flex-col gap-6">
      <Facts
        items={[
          {
            k: "Started",
            v: (
              <>
                {fmtWhen(run.created_at)}{" "}
                <span className="text-muted-foreground">
                  ({fmtAgo(run.created_at, now)})
                </span>
              </>
            ),
          },
          {
            k: "Dataset",
            v: `${sourceLabel(run)}, ${run.total.toLocaleString("en-US")} ${run.total === 1 ? "video" : "videos"}`,
          },
          {
            hidden: !from,
            k: "Retry of",
            v: from ? (
              <TextButton onPress={onSelectRun} value={from}>
                <span className="font-ds-mono text-[12px]">{from}</span>
              </TextButton>
            ) : null,
          },
          {
            k: run.manifest ? "Manifest" : "Recipe",
            v: (
              <span className="inline-flex flex-wrap items-center gap-2">
                {run.recipe_name} <Chip>v{run.recipe_version}</Chip>
                <TextButton onPress={onViewTab} value="manifest">
                  view
                </TextButton>
              </span>
            ),
          },
          {
            k: "Kind",
            v:
              run.kind === "trial"
                ? "Trial: rows are kept for review, nothing is published"
                : publishes.length
                  ? `Full: publishes ${publishes.join(", ")}`
                  : "Full: every video; no step publishes a layer",
          },
          {
            k: "Spend",
            v: (
              <>
                {fmtUsd(run.spent)}
                {run.budget_usd ? ` of a ${fmtUsd(run.budget_usd)} budget` : ""}
                {run.cost_per_item ? (
                  <span className="text-muted-foreground">
                    {" "}
                    · {fmtUsd(run.cost_per_item)} a video
                  </span>
                ) : null}
                {run.status === "running" && run.projected_remaining_usd ? (
                  <span className="text-muted-foreground">
                    {" "}
                    · about {fmtUsd(run.projected_remaining_usd)} more to finish
                  </span>
                ) : null}
              </>
            ),
          },
          {
            hidden: left === null,
            k: "Time left",
            v:
              left === null
                ? null
                : `About ${fmtDuration(left)} (${fmtDuration(run.seconds_per_item ?? 0)} a video, ${run.current_limit || run.concurrency} at once)`,
          },
          {
            hidden: left !== null || !run.seconds_per_item,
            k: "Speed",
            v: `${fmtDuration(run.seconds_per_item ?? 0)} a video`,
          },
          {
            k: "At once",
            v:
              run.current_limit && run.current_limit < run.concurrency
                ? `${run.current_limit} of ${run.concurrency} videos (lowered after a rate limit)`
                : `${run.concurrency} ${run.concurrency === 1 ? "video" : "videos"}`,
          },
          {
            k: "Attempts",
            v: `Up to ${run.max_attempts} per video, for rows that got no answer`,
          },
          {
            k: "Run id",
            v: <span className="font-ds-mono text-[12px]">{run.id}</span>,
          },
        ]}
      />
      <p className="text-[12.5px] text-muted-foreground">
        Not shown yet: who started the run and from which agent, which model key
        it runs on, and how long its rows are kept.
      </p>
      {run.manifest ? (
        <section
          aria-labelledby={`steps-${run.id}`}
          className="flex flex-col gap-2.5"
        >
          <Eyebrow id={`steps-${run.id}`}>Steps, in the order they run</Eyebrow>
          {stepsError ? (
            <p className="font-ds-mono text-[12px] text-bad">
              {stepsError.message}
            </p>
          ) : steps ? (
            <StepList steps={steps} />
          ) : (
            <Skeleton className="h-24 rounded-none" />
          )}
        </section>
      ) : null}
    </div>
  );
}

export function stepModel(step: JobStep): string | null {
  const model = step.call?.model ?? step.model;
  return typeof model === "string" && model ? model : null;
}

function StepList({ steps }: { steps: JobStep[] }) {
  if (steps.length === 0) {
    return (
      <div className="border border-line">
        <EmptyNote>This manifest has no steps.</EmptyNote>
      </div>
    );
  }
  return (
    <ol className="border border-line">
      {steps.map((step) => {
        const model = stepModel(step);
        return (
          <li
            className="grid grid-cols-[minmax(0,1fr)_auto] gap-3 border-line border-b px-3.5 py-3 last:border-b-0"
            key={step.id}
          >
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="mr-1 font-medium">{step.id}</span>
                <Chip>{step.uses}</Chip>
                {model ? <Chip dashed>{model}</Chip> : null}
                {step.publish ? <Chip>publishes {step.publish}</Chip> : null}
              </div>
              <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-1 text-[12.5px] text-muted-foreground tabular-nums">
                <span>
                  <b className="font-medium text-foreground">
                    {step.ok.toLocaleString("en-US")}
                  </b>{" "}
                  ok
                </span>
                <span className={step.failed ? "text-bad" : undefined}>
                  <b
                    className={cn(
                      "font-medium",
                      step.failed ? "text-bad" : "text-foreground"
                    )}
                  >
                    {step.failed.toLocaleString("en-US")}
                  </b>{" "}
                  failed
                </span>
                <span>
                  <b className="font-medium text-foreground">
                    {step.dropped.toLocaleString("en-US")}
                  </b>{" "}
                  dropped
                </span>
                {step.reused ? (
                  <span>
                    {(step.new ?? 0).toLocaleString("en-US")} new,{" "}
                    {step.reused.toLocaleString("en-US")} reused
                  </span>
                ) : null}
              </div>
            </div>
            <div className="whitespace-nowrap text-right font-ds-mono text-[12px] text-muted-foreground">
              <div>{fmtUsd(step.cost_usd)}</div>
              {step.reused_cost_usd ? (
                <div className="text-[11px]">
                  {fmtUsd(step.reused_cost_usd)} earlier
                </div>
              ) : null}
            </div>
          </li>
        );
      })}
    </ol>
  );
}

function ManifestPane({ run }: { run: RunSummary }) {
  // Read through the run: with owners, the recipe is in its owner's space.
  const { data, error } = useSWR<JobRecipe>(jobsPath(`runs/${run.id}/recipe`), {
    revalidateOnFocus: false,
  });
  const files = data?.spec.manifest ?? null;
  const names = files ? manifestFiles(files) : [];
  const [picked, setPicked] = useState<string | null>(null);
  const pickFile = useCallback(
    (e: MouseEvent<HTMLButtonElement>) => setPicked(e.currentTarget.value),
    []
  );
  const current =
    picked && files?.[picked] !== undefined ? picked : (names[0] ?? null);

  if (error) {
    return (
      <p className="font-ds-mono text-[12px] text-bad">
        {(error as Error).message}
      </p>
    );
  }
  if (!data) {
    return <Skeleton className="h-64 rounded-none" />;
  }
  return (
    <div className="flex flex-col gap-3">
      {files ? (
        <div
          aria-label="Manifest files"
          className="flex flex-wrap gap-1.5"
          role="tablist"
        >
          {names.map((name) => (
            <button
              aria-selected={name === current}
              className={cn(
                "inline-flex h-6 items-center rounded-sm border px-2 font-ds-mono text-[11px] transition-colors",
                name === current
                  ? "border-brand bg-panel text-foreground"
                  : "border-line-strong border-dashed text-text-secondary hover:text-foreground"
              )}
              key={name}
              onClick={pickFile}
              role="tab"
              type="button"
              value={name}
            >
              {name}
            </button>
          ))}
        </div>
      ) : null}
      <pre className="max-h-[560px] overflow-auto rounded-md border border-line bg-panel-raised p-3.5 font-ds-mono text-[12px] text-text-secondary leading-[1.55]">
        {files && current ? files[current] : JSON.stringify(data.spec, null, 2)}
      </pre>
      <p className="text-[12.5px] text-muted-foreground">
        Version {data.version} of {data.name}, saved {fmtWhen(data.created_at)}.
        A version never changes; saving a changed manifest makes the next one.
      </p>
    </div>
  );
}
