"use client";

import { CheckIcon, PlayIcon, PlusIcon } from "lucide-react";
import { memo, useCallback } from "react";
import { Chip, Eyebrow } from "@/components/ds";
import { Button } from "@/components/ui/button";
import type { Moment } from "@/lib/ambient/index-types";
import { cn } from "@/lib/utils";
import { contentPath, fmtSpan, uniqueLabel } from "./clip";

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
    // A row in the results list. The title button stretches over the whole row
    // (its ::after covers it), so a click anywhere opens the preview; the
    // Select button sits above it. The open row gets a wash and an orange edge.
    <article
      className={cn(
        "relative flex cursor-pointer flex-wrap gap-4 border-line border-t p-3.5 transition-colors first:border-t-0",
        open
          ? "bg-wash shadow-[inset_2px_0_0_var(--color-brand)]"
          : "hover:bg-wash"
      )}
    >
      <div
        aria-hidden="true"
        className="relative h-[112px] w-[168px] shrink-0 overflow-hidden rounded-sm bg-media"
      >
        <video
          className="size-full object-cover"
          muted
          playsInline
          preload="metadata"
          src={`${contentPath(m.video_id)}#t=${thumbTime(m)}`}
          tabIndex={-1}
        />
        <span className="dark absolute top-1.5 left-1.5 rounded-[3px] bg-media/70 px-1.5 py-px font-ds-mono text-[10.5px] text-foreground">
          #{rank}
          {md.camera ? ` · ${String(md.camera)}` : ""}
        </span>
        <span className="dark absolute bottom-1.5 left-1.5 flex items-center gap-1 rounded-[3px] bg-media/70 px-1.5 py-px font-ds-mono text-[10.5px] text-foreground">
          <PlayIcon className="size-2.5 fill-current" />
          {fmtSpan(m.start, m.end)}
        </span>
      </div>

      <div className="flex min-w-0 flex-[1_1_220px] flex-col gap-1.5">
        <div className="flex items-start gap-2.5">
          <h2 className="min-w-0 flex-1 font-medium text-[15px] leading-snug tracking-[-0.015em]">
            <button
              aria-label={`Preview moment ${rank}: ${m.label ?? "untitled"}, ${fmtSpan(m.start, m.end)}`}
              className="text-left outline-none after:absolute after:inset-0 after:content-[''] hover:underline focus-visible:after:ring-[3px] focus-visible:after:ring-ring/50 focus-visible:after:ring-inset"
              onClick={handleOpen}
              type="button"
            >
              {uniqueLabel(m.label) || "Untitled moment"}
            </button>
          </h2>
          <Button
            aria-pressed={selected}
            className="relative z-10 h-7 px-2.5 text-xs"
            onClick={handleSelect}
            size="sm"
            variant={selected ? "default" : "outline"}
          >
            {selected ? <CheckIcon /> : <PlusIcon />}
            {selected ? "Selected" : "Select"}
          </Button>
        </div>
        {m.caption ? (
          <p className="text-[13px] text-text-secondary leading-relaxed">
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
            <Chip>ep {String(md.episode_index)}</Chip>
          )}
          {md.task ? <Chip>{String(md.task).toLowerCase()}</Chip> : null}
          <Chip>{(m.end - m.start).toFixed(0)} s</Chip>
          {also.length > 0 ? (
            <Chip dashed>
              +{also.length} view{also.length > 1 ? "s" : ""}
            </Chip>
          ) : null}
        </div>
        <Eyebrow className="text-[10.5px]">{whyLine(m)}</Eyebrow>
      </div>
    </article>
  );
}

export const ResultCard = memo(PureResultCard);
