"use client";

import { PlayIcon } from "lucide-react";
import Link from "next/link";
import { memo, useCallback, useRef, useState } from "react";
import { Chip, Eyebrow, VideoThumb } from "@/components/ds";
import { PageHeader } from "@/components/library/page-header";
import { contentPath, fmtSpan, useClipLoop } from "@/components/search/clip";
import {
  momentCount,
  type ResultContent,
  type ResultMoment,
} from "@/lib/mcp/results";
import type { Visibility } from "@/lib/results/visibility";
import { cn } from "@/lib/utils";
import { AgentFrame } from "./agent-frame";
import { VisibilityControl } from "./visibility-control";

// The moment playing in place of its still image, as a loop.
function Player({ moment: m }: { moment: ResultMoment }) {
  const ref = useRef<HTMLVideoElement>(null);
  useClipLoop(ref, m.start, m.end);
  return (
    <video
      autoPlay
      className="size-full bg-media object-contain"
      controls
      muted
      playsInline
      preload="metadata"
      ref={ref}
      src={contentPath(m.videoId)}
    />
  );
}

function PureMomentCard({
  moment: m,
  playing,
  slot,
  onPlay,
}: {
  moment: ResultMoment;
  playing: boolean;
  slot: string;
  onPlay: (slot: string) => void;
}) {
  const play = useCallback(() => onPlay(slot), [onPlay, slot]);
  const span = fmtSpan(m.start, m.end);
  const name = m.label || "Moment";
  return (
    <li className="flex min-w-0 flex-col gap-2.5">
      <div
        className={cn(
          "relative aspect-video overflow-hidden rounded-sm border bg-media",
          playing ? "border-brand" : "border-line"
        )}
      >
        {playing ? (
          <Player moment={m} />
        ) : (
          <button
            aria-label={`Play ${name}, ${span}`}
            className="group absolute inset-0 cursor-pointer focus-visible:outline-2 focus-visible:outline-brand"
            onClick={play}
            type="button"
          >
            <VideoThumb end={m.end} start={m.start} videoId={m.videoId} />
            <span className="absolute inset-0 flex items-center justify-center bg-foreground/0 transition-colors group-hover:bg-foreground/15">
              <span className="flex size-10 items-center justify-center rounded-full bg-background/90 text-foreground opacity-0 shadow-[var(--shadow-float)] transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100">
                <PlayIcon className="size-4 translate-x-px" />
              </span>
            </span>
          </button>
        )}
      </div>
      <div className="flex min-w-0 flex-col gap-1.5">
        <div className="flex items-baseline justify-between gap-3">
          <span className="truncate font-medium text-sm">{name}</span>
          <span className="shrink-0 font-ds-mono text-[11px] text-muted-foreground">
            {span}
          </span>
        </div>
        {m.note ? (
          <p className="whitespace-pre-line text-foreground text-sm leading-relaxed">
            {m.note}
          </p>
        ) : null}
        {m.caption ? (
          <p className="line-clamp-3 text-[13px] text-text-secondary leading-relaxed">
            {m.caption}
          </p>
        ) : null}
        <span
          className="truncate font-ds-mono text-[11px] text-muted-foreground"
          title={m.momentId}
        >
          {m.momentId}
        </span>
      </div>
    </li>
  );
}
const MomentCard = memo(PureMomentCard);

// /r/<id>: moments an agent picked for someone, under the groups it named.
// Every word the agent wrote is shown as plain text.
export function ResultsPage({
  pageId,
  title,
  content,
  updatedAt,
  visibility,
  isOwner = false,
  frameKey,
  mediaKeys,
}: {
  pageId: string;
  visibility: Visibility;
  // Whether the viewer is the person whose agent saved the page.
  isOwner?: boolean;
  // For the agent's own frame, when the page is not open to everyone.
  frameKey?: string;
  // For the frame's videos and stills: a key per video id (lib/results/media-key).
  mediaKeys?: Record<string, string>;
  title: string;
  content: ResultContent;
  updatedAt: string;
}) {
  // One moment plays at a time: "<group index>:<moment index>".
  const [playing, setPlaying] = useState<string | null>(null);
  const total = momentCount(content.groups);
  return (
    <div className="mx-auto flex w-full max-w-6xl flex-col gap-10 px-4 pt-8 pb-16 md:px-10">
      <PageHeader
        actions={
          isOwner ? (
            <VisibilityControl pageId={pageId} visibility={visibility} />
          ) : undefined
        }
        breadcrumb="Results"
        // The sharing control sits at the top right, level with the eyebrow.
        className={isOwner ? "items-start" : undefined}
        description={
          content.summary ? (
            <span className="whitespace-pre-line">{content.summary}</span>
          ) : undefined
        }
        title={title}
      />
      <div className="flex flex-wrap items-center gap-2">
        <Chip>
          {total} {total === 1 ? "moment" : "moments"}
        </Chip>
        <Chip>
          {content.groups.length}{" "}
          {content.groups.length === 1 ? "group" : "groups"}
        </Chip>
        <Chip dashed>
          {content.page ? "Designed by an AI agent" : "Picked by an AI agent"}
        </Chip>
        <span className="text-muted-foreground text-xs">
          Updated {updatedAt.slice(0, 10)}. Notes and captions are written by
          models and can be wrong: play a moment to check it.
        </span>
      </div>

      {content.page ? (
        <section className="flex flex-col gap-3 border-line border-t pt-6">
          <p className="max-w-2xl text-text-secondary text-xs leading-relaxed">
            The part inside the dashed line was written by an AI agent. It runs
            sealed off: it cannot see your account or send anything anywhere.
          </p>
          <AgentFrame
            content={content}
            frameKey={frameKey}
            mediaKeys={mediaKeys}
            pageId={pageId}
          />
        </section>
      ) : (
        content.groups.map((g, gi) => (
          <section
            className="flex flex-col gap-5 border-line border-t pt-6"
            // biome-ignore lint/suspicious/noArrayIndexKey: groups have no id and never reorder on this page
            key={gi}
          >
            <div className="flex flex-col gap-1.5">
              <div className="flex flex-wrap items-baseline gap-3">
                <h2 className="font-medium text-xl tracking-[-0.02em]">
                  {g.name}
                </h2>
                <Eyebrow>
                  {g.moments.length}{" "}
                  {g.moments.length === 1 ? "moment" : "moments"}
                </Eyebrow>
              </div>
              {g.note ? (
                <p className="max-w-2xl whitespace-pre-line text-sm text-text-secondary leading-relaxed">
                  {g.note}
                </p>
              ) : null}
            </div>
            <ul className="grid gap-x-5 gap-y-8 sm:grid-cols-2 lg:grid-cols-3">
              {g.moments.map((m, mi) => {
                const slot = `${gi}:${mi}`;
                return (
                  <MomentCard
                    key={slot}
                    moment={m}
                    onPlay={setPlaying}
                    playing={playing === slot}
                    slot={slot}
                  />
                );
              })}
            </ul>
          </section>
        ))
      )}

      {content.sources.length ? (
        <footer className="flex flex-col gap-3 border-line border-t pt-6">
          <Eyebrow>Where these videos come from</Eyebrow>
          <ul className="flex flex-col gap-2">
            {content.sources.map((s) => (
              <li className="text-sm text-text-secondary" key={s.id}>
                <Link
                  className="font-medium text-brand-text hover:underline"
                  href={`/library/${encodeURIComponent(s.id)}`}
                >
                  {s.name}
                </Link>
                {s.licence ? ` · ${s.licence}` : ""}
                {s.attribution ? ` · ${s.attribution}` : ""}
              </li>
            ))}
          </ul>
        </footer>
      ) : null}
    </div>
  );
}
