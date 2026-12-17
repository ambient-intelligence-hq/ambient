import type { ReactNode } from "react";
import { StatusPill } from "@/components/ds";
import { runView } from "@/lib/jobs/shape";
import type { JobRunDetail } from "@/lib/jobs/types";
import { cn } from "@/lib/utils";

export const TH =
  "font-ds-mono font-normal text-[11px] uppercase tracking-[0.08em]";

export function RunPill({ run }: { run: JobRunDetail }) {
  const view = runView(run);
  return <StatusPill tone={view.tone}>{view.label}</StatusPill>;
}

// Videos done (ink) and failed (bad) of the total, on one hairline track.
export function ProgressBar({
  done,
  failed,
  total,
  className,
}: {
  done: number;
  failed: number;
  total: number;
  className?: string;
}) {
  const pct = (n: number) => (total > 0 ? `${(n / total) * 100}%` : "0%");
  return (
    <div
      aria-label={`${done} of ${total} videos done${failed ? `, ${failed} failed` : ""}`}
      aria-valuemax={total}
      aria-valuemin={0}
      aria-valuenow={done + failed}
      className={cn(
        "flex h-1 overflow-hidden rounded-full bg-panel-top",
        className
      )}
      role="progressbar"
    >
      <span className="h-full bg-foreground" style={{ width: pct(done) }} />
      <span className="h-full bg-bad" style={{ width: pct(failed) }} />
    </div>
  );
}

export function videosLine(run: JobRunDetail): string {
  return `${run.done.toLocaleString("en-US")} of ${run.total.toLocaleString("en-US")} videos${
    run.failed ? `, ${run.failed.toLocaleString("en-US")} failed` : ""
  }`;
}

// Key / value facts with the keys as eyebrows, for the run's overview.
export function Facts({
  items,
}: {
  items: { k: string; v: ReactNode; hidden?: boolean }[];
}) {
  return (
    <dl className="grid grid-cols-[minmax(0,1fr)] gap-x-5 gap-y-2.5 sm:grid-cols-[132px_minmax(0,1fr)]">
      {items
        .filter((item) => !item.hidden)
        .map(({ k, v }) => (
          <div className="contents" key={k}>
            <dt className="pt-[3px] font-ds-mono text-[11px] text-muted-foreground uppercase tracking-[0.08em]">
              {k}
            </dt>
            <dd className="min-w-0 text-[13.5px] [overflow-wrap:anywhere]">
              {v}
            </dd>
          </div>
        ))}
    </dl>
  );
}

export function EmptyNote({ children }: { children: ReactNode }) {
  return (
    <div className="px-4 py-8 text-center text-[13px] text-muted-foreground">
      {children}
    </div>
  );
}
