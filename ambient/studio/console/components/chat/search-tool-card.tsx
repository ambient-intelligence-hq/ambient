"use client";

import { Loader2Icon, SearchIcon } from "lucide-react";
import { contentPath } from "@/components/search/clip";
import { parseSearchOutput } from "@/lib/ambient/evidence";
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
    <div className="flex w-[min(100%,520px)] flex-col gap-2 rounded-xl border bg-card px-3 py-2.5 text-[13px]">
      <div className="flex items-center gap-2">
        {done || failed ? (
          <SearchIcon
            aria-hidden="true"
            className="size-3.5 shrink-0 text-muted-foreground"
          />
        ) : (
          <Loader2Icon
            aria-hidden="true"
            className="size-3.5 shrink-0 animate-spin text-muted-foreground"
          />
        )}
        <span className="min-w-0 truncate">
          <b className="font-semibold">
            {done ? "Searched" : failed ? "Search failed" : "Searching"}
          </b>{" "}
          “{query}”
        </span>
        {done ? (
          <span className="ml-auto shrink-0 text-muted-foreground">
            {results.length ? `${results.length} moments` : "nothing found"}
          </span>
        ) : null}
      </div>
      {results.length ? (
        <div className="grid grid-cols-5 gap-1">
          {results.slice(0, SHOWN).map((r) => (
            <button
              aria-label={`Open ${momentLabel(ctx?.evidence, r.videoId, r.start, r.end)}${r.label ? `: ${r.label}` : ""}`}
              className="relative h-11 overflow-hidden rounded-md bg-neutral-900 outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50"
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
            <span className="flex h-11 items-center justify-center rounded-md bg-muted text-muted-foreground text-xs">
              +{results.length - SHOWN}
            </span>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
