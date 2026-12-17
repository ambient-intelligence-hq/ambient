"use client";

import {
  type ChangeEvent,
  type FormEvent,
  type MouseEvent,
  useCallback,
  useId,
  useState,
} from "react";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import {
  type ActionKey,
  actionsFor,
  fmtUsd,
  parseBudget,
  plural,
} from "@/lib/jobs/shape";
import type { JobRunDetail, RunAction } from "@/lib/jobs/types";
import { cn } from "@/lib/utils";

export type OnRunAction = (
  run: JobRunDetail,
  action: RunAction,
  budgetUsd?: number
) => Promise<void>;

const LABELS: Record<ActionKey, string> = {
  cancel: "Cancel",
  pause: "Pause",
  raise_budget: "Raise budget and resume",
  resume: "Resume",
  retry: "Retry failed videos",
};

// The actions a run's state allows, the first one primary. Pause and resume act
// at once; cancelling, raising the budget and retrying (which spends) ask first,
// in a hairline panel under the buttons.
export function RunActions({
  run,
  maxBudgetUsd,
  onAction,
}: {
  run: JobRunDetail;
  maxBudgetUsd: number;
  onAction: OnRunAction;
}) {
  const actions = actionsFor(run);
  const [open, setOpen] = useState<ActionKey | null>(null);
  const [busy, setBusy] = useState<ActionKey | null>(null);
  const [error, setError] = useState<string | null>(null);

  const act = useCallback(
    async (key: ActionKey, action: RunAction, budget?: number) => {
      setBusy(key);
      setError(null);
      try {
        await onAction(run, action, budget);
        setOpen(null);
      } catch (e) {
        setError((e as Error).message);
      } finally {
        setBusy(null);
      }
    },
    [onAction, run]
  );
  const press = useCallback(
    (e: MouseEvent<HTMLButtonElement>) => {
      const key = e.currentTarget.value as ActionKey;
      setError(null);
      if (key === "pause" || key === "resume") {
        act(key, key);
        return;
      }
      setOpen((current) => (current === key ? null : key));
    },
    [act]
  );
  const close = useCallback(() => setOpen(null), []);
  const cancelRun = useCallback(() => act("cancel", "cancel"), [act]);
  const raise = useCallback(
    (value: number) => act("raise_budget", "resume", value),
    [act]
  );
  const retry = useCallback(
    (value: number) => act("retry", "retry", value),
    [act]
  );

  if (actions.length === 0) {
    return null;
  }

  return (
    <div className="mt-4 flex flex-col gap-3">
      <div className="flex flex-wrap gap-2">
        {actions.map((key, i) => (
          <Button
            aria-expanded={
              key === "pause" || key === "resume" ? undefined : open === key
            }
            disabled={busy !== null}
            key={key}
            onClick={press}
            size="sm"
            value={key}
            variant={i === 0 ? "default" : "outline"}
          >
            {busy === key ? <Spinner /> : null}
            {LABELS[key]}
          </Button>
        ))}
      </div>
      {open === "cancel" ? (
        <Panel>
          <p>
            Cancel this run? Videos in flight finish and nothing more starts.
            Rows recorded so far are kept. A cancelled run cannot be resumed.
          </p>
          <div className="mt-3 flex flex-wrap gap-2">
            <Button
              disabled={busy !== null}
              onClick={cancelRun}
              size="sm"
              variant="destructive"
            >
              {busy === "cancel" ? <Spinner /> : null}
              Cancel the run
            </Button>
            <Button onClick={close} size="sm" variant="ghost">
              Keep it
            </Button>
          </div>
        </Panel>
      ) : null}
      {open === "raise_budget" ? (
        <BudgetForm
          busy={busy === "raise_budget"}
          initial={suggestBudget(run, maxBudgetUsd)}
          label="New budget"
          max={maxBudgetUsd}
          onCancel={close}
          onSubmit={raise}
          spent={run.spent}
          verb="Resume"
        >
          Spent {fmtUsd(run.spent)} of {fmtUsd(run.budget_usd)}.
          {run.projected_remaining_usd
            ? ` The videos left are projected at about ${fmtUsd(run.projected_remaining_usd)} more.`
            : ""}{" "}
          At most {fmtUsd(maxBudgetUsd)} for one run.
        </BudgetForm>
      ) : null}
      {open === "retry" ? (
        <BudgetForm
          busy={busy === "retry"}
          initial={String(
            Math.min(run.budget_usd ?? maxBudgetUsd, maxBudgetUsd)
          )}
          label="Budget for the retry"
          max={maxBudgetUsd}
          onCancel={close}
          onSubmit={retry}
          spent={0}
          verb="Retry"
        >
          A new run of the same manifest version over the{" "}
          {plural(run.failed, "failed video")}. Rows already answered are
          reused; every failed or missing row runs once more and calls its
          model.
        </BudgetForm>
      ) : null}
      {error ? (
        <p className="font-ds-mono text-[12px] text-bad" role="alert">
          {error}
        </p>
      ) : null}
    </div>
  );
}

// Enough for what is projected to be left, at least double the old budget,
// within the most one run may be given.
function suggestBudget(run: JobRunDetail, max: number): string {
  const old = run.budget_usd ?? 0;
  const projected = run.spent + (run.projected_remaining_usd ?? 0);
  const want = Math.max(old * 2, projected * 1.2, run.spent + 0.05);
  return String(Math.min(max, Math.ceil(want * 100) / 100));
}

function Panel({
  children,
  className,
}: {
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn(
        "rounded-md border border-line-strong border-dashed bg-panel-raised px-3.5 py-3 text-[13px] text-text-secondary",
        className
      )}
    >
      {children}
    </div>
  );
}

function BudgetForm({
  label,
  initial,
  spent,
  max,
  busy,
  verb,
  onSubmit,
  onCancel,
  children,
}: {
  label: string;
  initial: string;
  spent: number;
  max: number;
  busy: boolean;
  // "Resume" or "Retry": the button says it with the amount.
  verb: string;
  onSubmit: (value: number) => void;
  onCancel: () => void;
  children: React.ReactNode;
}) {
  const id = useId();
  const [value, setValue] = useState(initial);
  const parsed = parseBudget(value, spent, max);
  const submit = useCallback(
    (e: FormEvent) => {
      e.preventDefault();
      const checked = parseBudget(value, spent, max);
      if (checked.ok) {
        onSubmit(checked.value);
      }
    },
    [max, onSubmit, spent, value]
  );
  const type = useCallback(
    (e: ChangeEvent<HTMLInputElement>) => setValue(e.target.value),
    []
  );
  return (
    <Panel>
      <form onSubmit={submit}>
        <p>{children}</p>
        <div className="mt-3 flex flex-wrap items-end gap-2">
          <label className="flex flex-col gap-1" htmlFor={id}>
            <span className="font-ds-mono text-[11px] text-muted-foreground uppercase tracking-[0.08em]">
              {label}
            </span>
            <span className="flex h-8 items-center gap-1 rounded-md border border-line-strong bg-panel px-2.5 focus-within:ring-[3px] focus-within:ring-ring/30">
              <span className="font-ds-mono text-[12px] text-muted-foreground">
                $
              </span>
              <input
                aria-invalid={!parsed.ok}
                className="w-20 bg-transparent font-ds-mono text-[13px] text-foreground tabular-nums outline-none"
                id={id}
                inputMode="decimal"
                onChange={type}
                value={value}
              />
            </span>
          </label>
          <Button disabled={!parsed.ok || busy} size="sm" type="submit">
            {busy ? <Spinner /> : null}
            {parsed.ok
              ? `${verb} with ${fmtUsd(parsed.value)}`
              : "Enter a budget"}
          </Button>
          <Button onClick={onCancel} size="sm" type="button" variant="ghost">
            Not now
          </Button>
        </div>
        {parsed.ok ? null : (
          <p className="mt-2 font-ds-mono text-[12px] text-bad">
            {parsed.message}
          </p>
        )}
      </form>
    </Panel>
  );
}
