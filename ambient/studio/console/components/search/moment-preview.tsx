"use client";

import { ExternalLinkIcon, RepeatIcon } from "lucide-react";
import { useMemo, useRef } from "react";
import useSWR from "swr";
import { CornerBox, Eyebrow } from "@/components/ds";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { indexFetcher, indexPath } from "@/lib/ambient/index-client";
import {
  type IndexedSegment,
  type Moment,
  parseMomentId,
} from "@/lib/ambient/index-types";
import { cn } from "@/lib/utils";
import {
  contentPath,
  fmtSpan,
  fmtTime,
  uniqueLabel,
  useClipLoop,
  visibleMeta,
} from "./clip";

// The right-hand panel: the open moment playing as a loop, where it sits among
// the video's segments, its neighbours, its metadata, and the same event from
// other camera views when search folded them.
export function MomentPreview({
  moment: m,
  onOpenMoment,
  embedded = false,
}: {
  moment: Moment;
  onOpenMoment: (momentId: string) => void;
  // Inside another panel (the search page): no box of its own.
  embedded?: boolean;
}) {
  const ref = useRef<HTMLVideoElement>(null);
  useClipLoop(ref, m.start, m.end);
  const { data } = useSWR<{ data: IndexedSegment[] }>(
    indexPath(`files/${encodeURIComponent(m.video_id)}/segments`, { level: 0 }),
    indexFetcher
  );
  const segments = data?.data ?? [];
  const duration = segments.at(-1)?.end ?? m.end;
  const overlaps = (s: IndexedSegment) =>
    s.end > m.start + 0.05 && s.start < m.end - 0.05;
  const neighbours = useMemo(() => {
    const first = segments.findIndex(
      (s) => s.end > m.start + 0.05 && s.start < m.end - 0.05
    );
    if (first < 0) {
      return [];
    }
    let last = first;
    while (
      last + 1 < segments.length &&
      segments[last + 1].start < m.end - 0.05
    ) {
      last += 1;
    }
    return segments.slice(Math.max(0, first - 1), last + 2);
  }, [segments, m.start, m.end]);
  const also = m.why.also ?? [];
  const md = m.metadata;
  const Box = embedded ? "div" : CornerBox;

  return (
    <Box
      aria-label="Selected moment"
      className={cn(
        "flex flex-col gap-4 p-3.5",
        embedded ? "" : "border-line-strong"
      )}
      role="complementary"
      {...(embedded ? {} : { ticks: "top" as const })}
    >
      <video
        className="aspect-[4/3] w-full rounded-sm bg-media object-contain"
        controls
        key={m.moment_id}
        muted
        playsInline
        preload="metadata"
        ref={ref}
        src={contentPath(m.video_id)}
      >
        <track kind="captions" />
      </video>

      <div>
        <h2 className="font-medium text-base leading-snug tracking-[-0.015em]">
          {uniqueLabel(m.label) || "Untitled moment"}
        </h2>
        <p className="mt-0.5 flex items-center gap-1.5 text-muted-foreground text-xs">
          <RepeatIcon aria-hidden="true" className="size-3" />
          {[
            md.episode_index === undefined
              ? null
              : `Episode ${String(md.episode_index)}`,
            md.camera ? String(md.camera) : null,
            `${fmtTime(m.start)} to ${fmtTime(m.end)} of ${fmtTime(duration)}`,
          ]
            .filter(Boolean)
            .join(" · ")}
        </p>
      </div>

      <div className="flex flex-col gap-1.5">
        <Eyebrow>Segments in this video · match in orange</Eyebrow>
        {data ? (
          <div aria-hidden="true" className="flex h-3.5 gap-0.5">
            {segments.map((s) => (
              <div
                className={cn(
                  "rounded-[2px]",
                  overlaps(s) ? "bg-brand" : "bg-panel-top"
                )}
                key={s.id}
                style={{ flex: Math.max(0.2, s.end - s.start) }}
                title={`${fmtSpan(s.start, s.end)} ${s.label ?? ""}`}
              />
            ))}
          </div>
        ) : (
          <Skeleton className="h-3.5 rounded-none" />
        )}
      </div>

      {neighbours.length > 0 ? (
        <ol className="flex flex-col text-[13px]">
          {neighbours.map((s) => {
            const inMoment = overlaps(s);
            return (
              <li className="border-line border-t" key={s.id}>
                <button
                  className={cn(
                    "flex w-full gap-3 py-2 text-left transition-colors hover:text-foreground",
                    inMoment ? "text-foreground" : "text-muted-foreground"
                  )}
                  onClick={() => onOpenMoment(s.moment_id)}
                  type="button"
                >
                  <span
                    className={cn(
                      "w-[76px] shrink-0 font-ds-mono text-[11.5px] leading-5",
                      inMoment && "text-brand-text"
                    )}
                  >
                    {fmtSpan(s.start, s.end)}
                  </span>
                  <span className="min-w-0">
                    {inMoment ? (
                      <>
                        <span className="font-medium">{s.label}</span>
                        {s.caption ? ` ${s.caption}` : ""}
                      </>
                    ) : (
                      s.label || s.caption
                    )}
                  </span>
                </button>
              </li>
            );
          })}
        </ol>
      ) : null}

      {visibleMeta(md).length > 0 ? (
        <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 border-line border-t pt-3 text-[12.5px]">
          {visibleMeta(md).map(([k, v]) => (
            <div className="contents" key={k}>
              <dt className="font-ds-mono text-[11px] text-muted-foreground leading-5">
                {k}
              </dt>
              <dd
                className="line-clamp-2 break-words text-text-secondary leading-5"
                title={String(v)}
              >
                {String(v)}
              </dd>
            </div>
          ))}
        </dl>
      ) : null}

      <div className="flex flex-wrap gap-2">
        {also.map((id) => {
          const p = parseMomentId(id);
          return (
            <Button
              className="flex-1"
              key={id}
              onClick={() => onOpenMoment(id)}
              variant="outline"
            >
              Other view{p ? ` · ${fmtSpan(p.start, p.end)}` : ""}
            </Button>
          );
        })}
        <Button asChild className="flex-1" variant="outline">
          <a href={contentPath(m.video_id)} rel="noreferrer" target="_blank">
            <ExternalLinkIcon />
            Open full video
          </a>
        </Button>
      </div>
    </Box>
  );
}
