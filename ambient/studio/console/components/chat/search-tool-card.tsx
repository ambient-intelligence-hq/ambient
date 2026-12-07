"use client";

import { Loader2Icon } from "lucide-react";
import { Eyebrow } from "@/components/ds";
import { contentPath } from "@/components/search/clip";
import { parseSearchOutput } from "@/lib/ambient/evidence";
import { cn } from "@/lib/utils";
import { momentLabel, useMomentEvidence } from "./moment-evidence";

const SHOWN = 4;

// The agent's search_moments call, as the mockup draws it: the query, how many
// moments came back and the first few as frames; each opens on the stage.
export function SearchToolCard({
  input,
  output,
  state,
}: {
  input: unknown;
  output: unknown;
  state: string;
}) {
  const ctx = useMomentEvidence();
  const query = String((input as { query?: unknown })?.query ?? "");
  const text = typeof output === "string" ? output : "";
  const results = parseSearchOutput(text, query);
  const done = state === "output-available";
  const failed = state === "output-error";

  return (
    <div className="flex w-[min(100%,520px)] flex-col overflow-hidden rounded-md border border-line-strong bg-panel-raised text-[13px]">
      <div className="flex h-[34px] items-center gap-2 border-line-strong border-b bg-panel-top px-3">
        {done || failed ? null : (
          <Loader2Icon
            aria-hidden="true"
            className="size-3.5 shrink-0 animate-spin text-muted-foreground"
          />
        )}
        <Eyebrow>search_moments</Eyebrow>
        <Eyebrow
          className={cn(
            "ml-auto",
            failed ? "text-bad" : done ? "text-good" : ""
          )}
        >
          {failed
            ? "failed"
            : done
              ? results.length
                ? `${results.length} moments`
                : "nothing found"
              : "searching"}
        </Eyebrow>
      </div>
      <div className="flex flex-col gap-2 px-3 py-2.5">
        <span className="font-ds-mono text-[12.5px] text-text-secondary">
          <span aria-hidden="true" className="text-brand">
            &gt;
          </span>{" "}
          {query}
        </span>
        {results.length ? (
          <div className="grid grid-cols-5 gap-1">
            {results.slice(0, SHOWN).map((r) => (
              <button
                aria-label={`Open ${momentLabel(ctx?.evidence, r.videoId, r.start, r.end)}${r.label ? `: ${r.label}` : ""}`}
                className="relative h-10 overflow-hidden rounded-[3px] bg-media outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50"
                key={r.momentId}
                onClick={() => ctx?.openMoment(r.momentId)}
                title={`${r.label ?? ""} · ${momentLabel(ctx?.evidence, r.videoId, r.start, r.end)}`}
                type="button"
              >
                <video
                  aria-hidden="true"
                  className="size-full object-cover"
                  muted
                  playsInline
                  preload="metadata"
                  src={`${contentPath(r.videoId)}#t=${(r.start + Math.min(0.5, (r.end - r.start) / 2)).toFixed(2)}`}
                  tabIndex={-1}
                />
              </button>
            ))}
            {results.length > SHOWN ? (
              <span className="flex h-10 items-center justify-center rounded-[3px] border border-line font-ds-mono text-[11px] text-muted-foreground">
                +{results.length - SHOWN}
              </span>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}
