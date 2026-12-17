"use client";

import { type ReactNode, useCallback } from "react";
import useSWR from "swr";
import { Chip, Eyebrow, StatusPill } from "@/components/ds";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { Skeleton } from "@/components/ui/skeleton";
import { jobsPath } from "@/lib/jobs/client";
import { fmtUsd } from "@/lib/jobs/shape";
import type { JobCall } from "@/lib/jobs/types";
import { Facts } from "./parts";

// One model call as the engine recorded it: what was sent, what came back and
// which checks it passed. Shown as it is; the page adds no reading of its own.
export function CallRecordSheet({
  callId,
  onClose,
}: {
  callId: string | null;
  onClose: () => void;
}) {
  const change = useCallback(
    (open: boolean) => {
      if (!open) {
        onClose();
      }
    },
    [onClose]
  );
  return (
    <Sheet onOpenChange={change} open={callId !== null}>
      <SheetContent className="w-full gap-0 overflow-y-auto border-line bg-panel data-[side=right]:w-full data-[side=right]:sm:max-w-2xl">
        <SheetHeader className="sr-only">
          <SheetTitle>Call record</SheetTitle>
          <SheetDescription>
            One model call as the engine recorded it.
          </SheetDescription>
        </SheetHeader>
        {callId ? <CallRecord callId={callId} /> : null}
      </SheetContent>
    </Sheet>
  );
}

const num = (v: unknown) =>
  typeof v === "number" ? v.toLocaleString("en-US") : null;

export function CallRecord({ callId }: { callId: string }) {
  const { data, error } = useSWR<JobCall>(jobsPath(`calls/${callId}`));
  const usage = (data?.response?.usage ?? {}) as Record<string, any>;
  const settings = data?.request?.settings ?? {};
  const agent = data?.request?.kind === "agent";
  const tokensIn = usage.prompt_tokens ?? usage.input_tokens;
  const tokensOut = usage.completion_tokens ?? usage.output_tokens;
  const reasoning = usage.completion_tokens_details?.reasoning_tokens;
  const maxTokens = (settings as Record<string, unknown>).max_tokens;
  return (
    <>
      <header className="flex flex-col gap-2 border-line border-b p-6 pr-12">
        <Eyebrow>Call record</Eyebrow>
        <h2 className="font-medium text-[19px] tracking-[-0.015em]">
          {data ? `${data.step} · ${data.video_id}` : "Loading the call"}
        </h2>
        <p className="font-ds-mono text-[12px] text-muted-foreground">
          {callId}
        </p>
        {data ? (
          <div className="flex flex-wrap gap-1.5 pt-1">
            {data.model ? <Chip dashed>{data.model}</Chip> : null}
            {agent ? <Chip>agent session</Chip> : null}
            <Chip>{fmtUsd(data.cost_usd)}</Chip>
            {typeof data.response?.seconds === "number" ? (
              <Chip>{data.response.seconds.toFixed(1)} s</Chip>
            ) : null}
          </div>
        ) : null}
      </header>
      <div className="flex flex-col gap-6 p-6">
        {error ? (
          <p className="font-ds-mono text-[12px] text-bad">
            {(error as Error).message}
          </p>
        ) : data ? (
          <>
            <Facts
              items={[
                {
                  k: agent ? "Session ended" : "Finish reason",
                  v: data.response?.finish_reason ?? "none recorded",
                },
                {
                  hidden: tokensOut === undefined,
                  k: "Tokens out",
                  v: `${num(tokensOut)}${typeof maxTokens === "number" ? ` of ${num(maxTokens)}` : ""}${
                    typeof reasoning === "number"
                      ? ` (${num(reasoning)} thinking)`
                      : ""
                  }`,
                },
                {
                  hidden: tokensIn === undefined,
                  k: "Tokens in",
                  v: num(tokensIn),
                },
                {
                  hidden: !data.request?.frames,
                  k: "Frames",
                  v: `${num(data.request?.frames?.sent)} sent of ${num(data.request?.frames?.taken)} taken`,
                },
                {
                  hidden: typeof data.response?.model_requests !== "number",
                  k: "Model requests",
                  v: num(data.response?.model_requests),
                },
                {
                  hidden: typeof data.response?.tool_calls !== "number",
                  k: "Tool calls",
                  v: num(data.response?.tool_calls),
                },
                {
                  hidden: !data.row_ids?.length,
                  k: "Rows in call",
                  v: num(data.row_ids?.length),
                },
                {
                  hidden: !data.error,
                  k: "Error",
                  v: (
                    <span className="font-ds-mono text-[12px] text-bad">
                      {data.error?.kind}
                      {data.error?.message &&
                      !data.checks?.some(
                        (c) => c.message === data.error?.message
                      )
                        ? `: ${data.error.message}`
                        : ""}
                    </span>
                  ),
                },
              ]}
            />
            {data.checks?.length ? (
              <Section title="Checks the engine ran">
                <ul className="border border-line">
                  {data.checks.map((c, i) => (
                    <li
                      className="flex flex-col gap-1 border-line border-b px-3 py-2.5 last:border-b-0"
                      // biome-ignore lint/suspicious/noArrayIndexKey: checks repeat per row and keep their order
                      key={`${c.check}-${i}`}
                    >
                      <div className="flex items-center gap-2">
                        <StatusPill tone={c.ok ? "good" : "bad"}>
                          {c.ok ? "passed" : "failed"}
                        </StatusPill>
                        <span className="font-ds-mono text-[12px]">
                          {c.check}
                        </span>
                      </div>
                      {c.message ? (
                        <p className="font-ds-mono text-[12px] text-text-secondary [overflow-wrap:anywhere]">
                          {c.message}
                        </p>
                      ) : null}
                    </li>
                  ))}
                </ul>
              </Section>
            ) : null}
            <Clip open title="Answer" value={data.response?.answer} />
            <Clip title="Thinking" value={data.response?.thinking} />
            <Clip title="Prompt as sent" value={data.request?.prompt} />
            {data.request?.system ? (
              <Clip
                title="System prompt"
                value={{ text: data.request.system }}
              />
            ) : null}
            <Details title="Settings">
              <Pre>{JSON.stringify(settings, null, 2)}</Pre>
            </Details>
            <Details title="The whole record">
              <Pre>{JSON.stringify(data, null, 2)}</Pre>
            </Details>
          </>
        ) : (
          <Skeleton className="h-64 rounded-none" />
        )}
      </div>
    </>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="flex flex-col gap-2">
      <Eyebrow>{title}</Eyebrow>
      {children}
    </section>
  );
}

function Pre({ children }: { children: ReactNode }) {
  return (
    <pre className="max-h-[420px] overflow-auto whitespace-pre-wrap rounded-md border border-line bg-panel-raised p-3 font-ds-mono text-[12px] text-text-secondary leading-[1.55] [overflow-wrap:anywhere]">
      {children}
    </pre>
  );
}

function Details({
  title,
  open = false,
  children,
}: {
  title: ReactNode;
  open?: boolean;
  children: ReactNode;
}) {
  return (
    <details className="group flex flex-col gap-2" open={open}>
      <summary className="flex cursor-pointer list-none items-center gap-2 font-ds-mono text-[11px] text-muted-foreground uppercase tracking-[0.08em] hover:text-foreground [&::-webkit-details-marker]:hidden">
        <span
          aria-hidden="true"
          className="transition-transform group-open:rotate-90"
        >
          ›
        </span>
        {title}
      </summary>
      <div className="mt-2">{children}</div>
    </details>
  );
}

function Clip({
  title,
  value,
  open = false,
}: {
  title: string;
  value?: { text?: string | null; cut?: boolean; chars?: number } | null;
  open?: boolean;
}) {
  if (!value?.text) {
    return (
      <Section title={title}>
        <p className="text-[13px] text-muted-foreground">None recorded.</p>
      </Section>
    );
  }
  return (
    <Details
      open={open}
      title={
        <>
          {title}
          {value.cut && value.chars ? (
            <span className="normal-case tracking-normal">
              · kept {num(value.text.length)} of {num(value.chars)} characters
            </span>
          ) : null}
        </>
      }
    >
      <Pre>{value.text}</Pre>
    </Details>
  );
}
