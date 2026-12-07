"use client";

import { CheckIcon, PlayIcon, PlusIcon } from "lucide-react";
import { memo, useCallback } from "react";
import { Button } from "@/components/ui/button";
import type { Moment } from "@/lib/ambient/index-types";
import { cn } from "@/lib/utils";
import { contentPath, fmtSpan } from "./clip";

// Ranking signals as a short line: which retrievers found it and where.
function whyLine(m: Moment): string {
  const parts: string[] = [];
  if (typeof m.why.bm25_rank === "number") {
    parts.push(`keywords #${m.why.bm25_rank}`);
  }
  if (typeof m.why.joint_rank === "number") {
    parts.push(`meaning #${m.why.joint_rank}`);
  }
  if (typeof m.why.frames_rank === "number") {
    parts.push(`frames #${m.why.frames_rank}`);
  }
  if (typeof m.why.rerank_score === "number") {
    parts.push(`rerank ${(m.why.rerank_score as number).toFixed(2)}`);
  }
  parts.push(`score ${m.score.toFixed(4)}`);
  return parts.join(" · ");
}

// The thumbnail frame: just inside the moment, since many recordings open on a
// black frame at exactly 0:00.
const thumbTime = (m: Moment) =>
  (m.start + Math.min(0.5, (m.end - m.start) / 2)).toFixed(2);

function PureResultCard({
  moment: m,
  rank,
  open,
  selected,
  collectionName,
  onOpen,
  onToggleSelect,
}: {
  moment: Moment;
  rank: number;
  open: boolean;
  selected: boolean;
  collectionName?: string;
  onOpen: (m: Moment) => void;
  onToggleSelect: (m: Moment) => void;
}) {
  const md = m.metadata;
  const also = m.why.also ?? [];
  const handleOpen = useCallback(() => onOpen(m), [m, onOpen]);
  const handleSelect = useCallback(
    () => onToggleSelect(m),
    [m, onToggleSelect]
  );

  return (
    // The title button stretches over the whole card (its ::after covers it),
    // so a click anywhere opens the preview; the Select button sits above it.
    <article
      className={cn(
        "relative flex cursor-pointer flex-wrap gap-4 rounded-2xl border bg-card p-3 shadow-[var(--shadow-card)] transition-colors",
        open
          ? "border-foreground ring-1 ring-foreground"
          : "hover:border-foreground/30"
      )}
    >
      <div
        aria-hidden="true"
        className="relative h-[132px] w-44 shrink-0 overflow-hidden rounded-xl bg-neutral-900"
      >
        <video
          className="size-full object-cover"
          muted
          playsInline
          preload="metadata"
          src={`${contentPath(m.video_id)}#t=${thumbTime(m)}`}
          tabIndex={-1}
        />
        <span className="absolute top-2 left-2 rounded-md bg-black/65 px-1.5 py-0.5 font-mono text-[11px] text-white">
          #{rank}
          {md.camera ? ` · ${String(md.camera)}` : ""}
        </span>
        <span className="absolute bottom-2 left-2 flex items-center gap-1 rounded-md bg-black/65 px-1.5 py-0.5 font-mono text-[11px] text-white">
          <PlayIcon className="size-3 fill-current" />
          {fmtSpan(m.start, m.end)}
        </span>
      </div>

      <div className="flex min-w-0 flex-[1_1_220px] flex-col gap-1.5">
        <div className="flex items-start gap-2">
          <h2 className="min-w-0 flex-1 font-semibold text-[15px] leading-snug">
            <button
              aria-label={`Preview moment ${rank}: ${m.label ?? "untitled"}, ${fmtSpan(m.start, m.end)}`}
              className="text-left outline-none after:absolute after:inset-0 after:rounded-2xl after:content-[''] hover:underline focus-visible:after:ring-[3px] focus-visible:after:ring-ring/50"
              onClick={handleOpen}
              type="button"
            >
              {m.label || "Untitled moment"}
            </button>
          </h2>
          <Button
            aria-pressed={selected}
            className="relative z-10 h-8 rounded-lg px-2.5 text-xs"
            onClick={handleSelect}
            size="sm"
            variant={selected ? "default" : "outline"}
          >
            {selected ? <CheckIcon /> : <PlusIcon />}
            {selected ? "Selected" : "Select"}
          </Button>
        </div>
        {m.caption ? (
          <p className="text-[13px] text-foreground/80 leading-relaxed">
            {m.caption}
          </p>
        ) : null}
        {m.transcript_snippet ? (
          <p className="text-[13px] text-muted-foreground">
            <span className="font-medium">Speech:</span> {m.transcript_snippet}
          </p>
        ) : null}
        <div className="flex flex-wrap gap-1.5 pt-0.5">
          {collectionName ? <Chip>{collectionName}</Chip> : null}
          {md.episode_index === undefined ? null : (
            <Chip>episode {String(md.episode_index)}</Chip>
          )}
          {md.task ? <Chip>{String(md.task)}</Chip> : null}
          <Chip>{(m.end - m.start).toFixed(0)} s</Chip>
          {also.length > 0 ? (
            <Chip dashed>
              also in {also.length} other view{also.length > 1 ? "s" : ""}
            </Chip>
          ) : null}
        </div>
        <p className="font-mono text-[11.5px] text-muted-foreground">
          {whyLine(m)}
        </p>
      </div>
    </article>
  );
}

function Chip({
  children,
  dashed,
}: {
  children: React.ReactNode;
  dashed?: boolean;
}) {
  return (
    <span
      className={cn(
        "rounded-md px-2 py-0.5 text-muted-foreground text-xs",
        dashed ? "border border-dashed border-foreground/25" : "bg-muted"
      )}
    >
      {children}
    </span>
  );
}

export const ResultCard = memo(PureResultCard);
