"use client";

import { ExternalLinkIcon, RepeatIcon } from "lucide-react";
import { useMemo, useRef } from "react";
import useSWR from "swr";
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
}: {
  moment: Moment;
  onOpenMoment: (momentId: string) => void;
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

  return (
    <aside
      aria-label="Selected moment"
      className="flex flex-col gap-4 rounded-2xl border bg-card p-4 shadow-[var(--shadow-float)]"
    >
      <video
        className="aspect-[4/3] w-full rounded-xl bg-neutral-900 object-contain"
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
        <h2 className="font-semibold text-base leading-snug">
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
        <p className="text-muted-foreground text-xs">
          Segments in this video. The match is dark.
        </p>
        {data ? (
          <div aria-hidden="true" className="flex h-5 gap-0.5">
            {segments.map((s) => (
              <div
                className={cn(
                  "rounded-[3px]",
                  overlaps(s) ? "bg-foreground" : "bg-muted-foreground/25"
                )}
                key={s.id}
                style={{ flex: Math.max(0.2, s.end - s.start) }}
                title={`${fmtSpan(s.start, s.end)} ${s.label ?? ""}`}
              />
            ))}
          </div>
        ) : (
          <Skeleton className="h-5 rounded-md" />
        )}
      </div>

      {neighbours.length > 0 ? (
        <ol className="flex flex-col text-[13px]">
          {neighbours.map((s) => {
            const inMoment = overlaps(s);
            return (
              <li className="border-t first:border-t-0" key={s.id}>
                <button
                  className={cn(
                    "flex w-full gap-3 py-2 text-left transition-colors hover:text-foreground",
                    inMoment ? "text-foreground" : "text-muted-foreground"
                  )}
                  onClick={() => onOpenMoment(s.moment_id)}
                  type="button"
                >
                  <span className="w-[76px] shrink-0 font-mono text-xs tabular-nums leading-5">
                    {fmtSpan(s.start, s.end)}
                  </span>
                  <span className="min-w-0">
                    {inMoment ? (
                      <>
                        <span className="font-semibold">{s.label}</span>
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

      <div className="flex flex-wrap gap-1.5">
        {visibleMeta(md).map(([k, v]) => (
          <span
            className="rounded-md bg-muted px-2 py-0.5 font-mono text-[11.5px] text-muted-foreground"
            key={k}
          >
            {k}: {String(v)}
          </span>
        ))}
      </div>

      <div className="flex flex-wrap gap-2">
        {also.map((id) => {
          const p = parseMomentId(id);
          return (
            <Button
              className="h-10 flex-1 rounded-xl"
              key={id}
              onClick={() => onOpenMoment(id)}
              variant="outline"
            >
              Other view{p ? ` · ${fmtSpan(p.start, p.end)}` : ""}
            </Button>
          );
        })}
        <Button asChild className="h-10 flex-1 rounded-xl" variant="outline">
          <a href={contentPath(m.video_id)} rel="noreferrer" target="_blank">
            <ExternalLinkIcon />
            Open full video
          </a>
        </Button>
      </div>
    </aside>
  );
}
