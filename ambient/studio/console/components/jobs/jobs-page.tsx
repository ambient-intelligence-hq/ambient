"use client";

import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useCallback } from "react";
import { toast } from "sonner";
import useSWR, { SWRConfig, useSWRConfig } from "swr";
import type { EngineStatus } from "@/lib/engine-status";
import { jobsFetcher, jobsPath, runAction } from "@/lib/jobs/client";
import type { RunSummary, RunsPage } from "@/lib/jobs/types";
import { JobsView, useNow } from "./jobs-view";
import type { OnRunAction } from "./run-actions";

// The list is read this often while something runs, and less often otherwise
// (a coding agent may start a run at any time).
const LIST_POLL_RUNNING_MS = 5000;
const LIST_POLL_IDLE_MS = 30_000;

const statusFetcher = (url: string) =>
  fetch(url, { cache: "no-store" }).then((r) => (r.ok ? r.json() : null));

// Jobs: the manifest runs coding agents started, for admins. The selected run
// is in the address (?run=), so a run can be linked.
export function JobsPage() {
  return (
    <SWRConfig value={{ fetcher: jobsFetcher }}>
      <Jobs />
    </SWRConfig>
  );
}

function Jobs() {
  const router = useRouter();
  const pathname = usePathname();
  const params = useSearchParams();
  const selected = params.get("run");
  const now = useNow();
  const { mutate } = useSWRConfig();

  const list = useSWR<RunsPage>(jobsPath("runs"), {
    refreshInterval: (latest) =>
      latest?.data.some((r) => r.status === "running")
        ? LIST_POLL_RUNNING_MS
        : LIST_POLL_IDLE_MS,
  });
  const status = useSWR<{ engine?: EngineStatus } | null>(
    "/api/status",
    statusFetcher,
    {
      refreshInterval: 30_000,
    }
  );
  const inList = list.data?.data.some((r) => r.id === selected) ?? true;
  const extra = useSWR<RunSummary>(
    selected && !inList ? jobsPath(`runs/${selected}`) : null
  );

  const onSelect = useCallback(
    (id: string) => {
      const next = new URLSearchParams(params.toString());
      next.set("run", id);
      router.replace(`${pathname}?${next}`, { scroll: false });
    },
    [params, pathname, router]
  );

  const onAction: OnRunAction = useCallback(
    async (run, action, budgetUsd) => {
      const result = await runAction(run.id, action, budgetUsd);
      await Promise.all([
        mutate(jobsPath("runs")),
        mutate(jobsPath(`runs/${run.id}`)),
        // Steps, rows and items of the run: read again, keeping what is shown.
        mutate(
          (key) =>
            typeof key === "string" &&
            key.startsWith(jobsPath(`runs/${run.id}/`))
        ),
      ]);
      if (action === "retry" && result?.id) {
        toast.success(`Started ${result.id} on the failed videos.`);
        onSelect(result.id);
      } else {
        toast.success(
          action === "pause"
            ? "Paused. Videos in flight finish."
            : action === "cancel"
              ? "Cancelled."
              : "Resumed."
        );
      }
    },
    [mutate, onSelect]
  );

  return (
    <JobsView
      engine={status.data?.engine ?? null}
      error={list.error ? (list.error as Error).message : undefined}
      extraRun={extra.data ?? null}
      maxBudgetUsd={list.data?.max_budget_usd ?? 5}
      now={now}
      onAction={onAction}
      onSelect={onSelect}
      runs={list.data?.data}
      selected={selected}
    />
  );
}
