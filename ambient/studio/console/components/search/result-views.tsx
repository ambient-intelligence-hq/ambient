"use client";

import {
  CheckIcon,
  LayoutGridIcon,
  ListIcon,
  PlayIcon,
  PlusIcon,
  RowsIcon,
} from "lucide-react";
import { memo, useCallback, useMemo, useRef, useState } from "react";
import useSWR from "swr";
import { Eyebrow, VideoThumb } from "@/components/ds";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { indexFetcher, indexPath } from "@/lib/ambient/index-client";
import type { IndexedSegment, Moment } from "@/lib/ambient/index-types";
import { cn } from "@/lib/utils";
import {
  contentPath,
  fmtSpan,
  fmtTime,
  uniqueLabel,
  useClipLoop,
  visibleMeta,
} from "./clip";

// How results are laid out. Grid: pictures first, for telling short clips
// apart. Video: one row per video with a strip of where the matches fall, for
// long recordings. List: caption first, for footage where the words matter.
export type ResultView = "grid" | "video" | "list";

export function isResultView(v: unknown): v is ResultView {
  return v === "grid" || v === "video" || v === "list";
}

// Ranking signals as a short line: which retrievers found it and where.
export function whyLine(m: Moment): string {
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

// What to call the video a moment is in: its episode, a name saved in its
// metadata, its file name, or failing those its id.
// `withCamera` is off when every result shares the camera, which the page
// then shows once.
export function videoName(m: Moment, withCamera = true): string {
  const md = m.metadata;
  if (md.episode_index !== undefined && md.episode_index !== null) {
    const camera = withCamera && md.camera ? ` · ${String(md.camera)}` : "";
    return `Episode ${String(md.episode_index)}${camera}`;
  }
  for (const key of ["title", "name", "filename"]) {
    const v = md[key];
    if (typeof v === "string" && v) {
      return v;
    }
  }
  if (typeof md.path === "string" && md.path) {
    return md.path.split("/").at(-1) || m.video_id;
  }
  return m.video_id;
}

// Metadata every result has in common, e.g. the one task of a dataset. Shown
// once above the results instead of on each of them.
export function sharedMeta(moments: Moment[]): [string, string][] {
  if (moments.length < 2) {
    return [];
  }
  return visibleMeta(moments[0].metadata)
    .filter(
      ([k, v]) =>
        k !== "episode_index" &&
        typeof v !== "object" &&
        moments.every((m) => String(m.metadata[k] ?? "") === String(v))
    )
    .map(([k, v]) => [k, String(v)]);
}

export function ViewSwitch({
  view,
  onChange,
}: {
  view: ResultView;
  onChange: (v: ResultView) => void;
}) {
  const handle = useCallback(
    (v: string) => {
      if (isResultView(v)) {
        onChange(v);
      }
    },
    [onChange]
  );
  return (
    <ToggleGroup
      aria-label="Result layout"
      onValueChange={handle}
      type="single"
      value={view}
    >
      <ToggleGroupItem value="grid">
        <LayoutGridIcon />
        Grid
      </ToggleGroupItem>
      <ToggleGroupItem value="video">
        <RowsIcon />
        By video
      </ToggleGroupItem>
      <ToggleGroupItem value="list">
        <ListIcon />
        List
      </ToggleGroupItem>
    </ToggleGroup>
  );
}

// The moment playing silently over its still while the pointer is on the tile.
function HoverClip({ moment: m }: { moment: Moment }) {
  const ref = useRef<HTMLVideoElement>(null);
  useClipLoop(ref, m.start, m.end);
  return (
    <video
      autoPlay
      className="absolute inset-0 size-full object-cover"
      muted
      playsInline
      ref={ref}
      src={`${contentPath(m.video_id)}#t=${m.start.toFixed(1)}`}
      tabIndex={-1}
    />
  );
}

type ItemProps = {
  moment: Moment;
  rank: number;
  open: boolean;
  selected: boolean;
  showRank: boolean;
  // Metadata keys every result shares; the page shows those once, above.
  sharedKeys: ReadonlySet<string>;
  collectionName?: string;
  onOpen: (m: Moment) => void;
  onToggleSelect: (m: Moment) => void;
};

function PureResultTile({
  moment: m,
  rank,
  open,
  selected,
  showRank,
  sharedKeys,
  collectionName,
  onOpen,
  onToggleSelect,
}: ItemProps) {
  const [hover, setHover] = useState(false);
  const enter = useCallback(() => setHover(true), []);
  const leave = useCallback(() => setHover(false), []);
  const handleOpen = useCallback(() => onOpen(m), [m, onOpen]);
  const handleSelect = useCallback(
    () => onToggleSelect(m),
    [m, onToggleSelect]
  );
  const label = uniqueLabel(m.label) || "Untitled moment";
  const where = [
    collectionName,
    videoName(m, !sharedKeys.has("camera")),
    `${(m.end - m.start).toFixed(0)} s`,
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    // A tile in the grid. The title button stretches over the whole tile, so a
    // click anywhere opens the preview; the select button sits above it.
    // The clip plays while the pointer or the keyboard focus is on it.
    <article className="relative flex min-w-0 cursor-pointer flex-col gap-1.5">
      <div
        aria-hidden="true"
        className={cn(
          "relative aspect-[4/3] overflow-hidden rounded-sm bg-media transition-shadow",
          open ? "shadow-[0_0_0_2px_var(--color-brand)]" : ""
        )}
      >
        <VideoThumb end={m.end} start={m.start} videoId={m.video_id} />
        {hover ? <HoverClip moment={m} /> : null}
        {showRank ? (
          <span className="dark absolute top-1.5 left-1.5 rounded-[3px] bg-media/70 px-1.5 py-px font-ds-mono text-[10.5px] text-foreground">
            #{rank}
          </span>
        ) : null}
        <span className="dark absolute bottom-1.5 left-1.5 flex items-center gap-1 rounded-[3px] bg-media/70 px-1.5 py-px font-ds-mono text-[10.5px] text-foreground">
          <PlayIcon className="size-2.5 fill-current" />
          {fmtSpan(m.start, m.end)}
        </span>
      </div>
      <Button
        aria-label={selected ? "Remove from selection" : "Add to selection"}
        aria-pressed={selected}
        className="absolute top-1.5 right-1.5 z-10 size-7"
        onClick={handleSelect}
        size="icon"
        variant={selected ? "default" : "outline"}
      >
        {selected ? <CheckIcon /> : <PlusIcon />}
      </Button>
      <h2 className="line-clamp-2 font-medium text-[13.5px] leading-snug tracking-[-0.01em]">
        <button
          aria-label={`Preview moment ${rank}: ${label}, ${fmtSpan(m.start, m.end)}`}
          className="text-left outline-none after:absolute after:inset-0 after:content-[''] hover:underline focus-visible:after:rounded-sm focus-visible:after:ring-[3px] focus-visible:after:ring-ring/50"
          onBlur={leave}
          onClick={handleOpen}
          onFocus={enter}
          onMouseEnter={enter}
          onMouseLeave={leave}
          type="button"
        >
          {label}
        </button>
      </h2>
      <p className="truncate text-muted-foreground text-xs" title={where}>
        {where}
      </p>
      {showRank ? (
        <Eyebrow className="text-[10.5px] leading-snug">{whyLine(m)}</Eyebrow>
      ) : null}
    </article>
  );
}

export const ResultTile = memo(PureResultTile);

type Hit = { moment: Moment; rank: number };

function StripMark({
  hit,
  duration,
  open,
  onOpen,
}: {
  hit: Hit;
  duration: number;
  open: boolean;
  onOpen: (m: Moment) => void;
}) {
  const m = hit.moment;
  const handleOpen = useCallback(() => onOpen(m), [m, onOpen]);
  return (
    <button
      aria-label={`Preview ${fmtSpan(m.start, m.end)}: ${uniqueLabel(m.label) || "untitled"}`}
      className={cn(
        "absolute inset-y-0 min-w-1.5 rounded-[2px] outline-none transition-colors focus-visible:ring-[3px] focus-visible:ring-ring/50",
        open ? "bg-brand" : "bg-brand/40 hover:bg-brand"
      )}
      onClick={handleOpen}
      style={{
        left: `${(100 * m.start) / duration}%`,
        width: `${(100 * (m.end - m.start)) / duration}%`,
      }}
      title={`${fmtSpan(m.start, m.end)} ${uniqueLabel(m.label)}`}
      type="button"
    />
  );
}

function HitRow({
  hit,
  open,
  selected,
  showRank,
  onOpen,
  onToggleSelect,
}: {
  hit: Hit;
  open: boolean;
  selected: boolean;
  showRank: boolean;
  onOpen: (m: Moment) => void;
  onToggleSelect: (m: Moment) => void;
}) {
  const m = hit.moment;
  const handleOpen = useCallback(() => onOpen(m), [m, onOpen]);
  const handleSelect = useCallback(
    () => onToggleSelect(m),
    [m, onToggleSelect]
  );
  return (
    <li
      className={cn(
        "flex min-h-9 items-center gap-2.5 rounded-sm px-2 text-[13px]",
        open ? "bg-wash" : "hover:bg-wash"
      )}
    >
      <Checkbox
        aria-label={`Select ${fmtSpan(m.start, m.end)}`}
        checked={selected}
        onCheckedChange={handleSelect}
      />
      <button
        className="flex min-w-0 flex-1 items-baseline gap-3 py-1.5 text-left outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50"
        onClick={handleOpen}
        type="button"
      >
        <span className="w-[124px] shrink-0 whitespace-nowrap font-ds-mono text-[12px] text-brand-text">
          {fmtSpan(m.start, m.end)}
        </span>
        <span className="min-w-0 flex-1 truncate">
          {uniqueLabel(m.label) || m.caption || "Untitled moment"}
        </span>
      </button>
      {showRank ? (
        <Eyebrow className="hidden shrink-0 text-[10.5px] xl:block">
          #{hit.rank} · {whyLine(m)}
        </Eyebrow>
      ) : null}
    </li>
  );
}

function VideoGroup({
  hits,
  openId,
  selected,
  showRank,
  sharedKeys,
  collectionName,
  onOpen,
  onToggleSelect,
}: {
  hits: Hit[];
  openId: string | null;
  selected: Map<string, Moment>;
  showRank: boolean;
  sharedKeys: ReadonlySet<string>;
  collectionName?: string;
  onOpen: (m: Moment) => void;
  onToggleSelect: (m: Moment) => void;
}) {
  const first = hits[0].moment;
  // The video's length is the end of its last segment. The preview panel asks
  // for the same list, so the two share one request.
  const { data } = useSWR<{ data: IndexedSegment[] }>(
    indexPath(`files/${encodeURIComponent(first.video_id)}/segments`, {
      level: 0,
    }),
    indexFetcher
  );
  const ordered = useMemo(
    () => [...hits].sort((a, b) => a.moment.start - b.moment.start),
    [hits]
  );
  const duration = Math.max(
    data?.data.at(-1)?.end ?? 0,
    ...hits.map((h) => h.moment.end),
    1
  );
  return (
    <section className="flex flex-col gap-3 border-line border-t p-3.5 first:border-t-0">
      <div className="flex items-center gap-3">
        <div
          aria-hidden="true"
          className="h-[60px] w-[90px] shrink-0 overflow-hidden rounded-sm bg-media"
        >
          <VideoThumb
            end={first.end}
            start={first.start}
            videoId={first.video_id}
          />
        </div>
        <div className="flex min-w-0 flex-col gap-1">
          <h2 className="truncate font-medium text-[15px] tracking-[-0.015em]">
            {videoName(first, !sharedKeys.has("camera"))}
          </h2>
          <Eyebrow>
            {collectionName ? `${collectionName} · ` : ""}
            {hits.length} {hits.length === 1 ? "match" : "matches"} ·{" "}
            {fmtTime(duration)} long
          </Eyebrow>
        </div>
      </div>
      <div>
        <div className="relative h-3 rounded-[2px] bg-muted">
          {ordered.map((h) => (
            <StripMark
              duration={duration}
              hit={h}
              key={h.moment.moment_id}
              onOpen={onOpen}
              open={openId === h.moment.moment_id}
            />
          ))}
        </div>
        <div
          aria-hidden="true"
          className="flex justify-between pt-1 font-ds-mono text-[10.5px] text-muted-foreground"
        >
          <span>0:00</span>
          <span>{fmtTime(duration / 2)}</span>
          <span>{fmtTime(duration)}</span>
        </div>
      </div>
      <ul className="flex flex-col">
        {ordered.map((h) => (
          <HitRow
            hit={h}
            key={h.moment.moment_id}
            onOpen={onOpen}
            onToggleSelect={onToggleSelect}
            open={openId === h.moment.moment_id}
            selected={selected.has(h.moment.moment_id)}
            showRank={showRank}
          />
        ))}
      </ul>
    </section>
  );
}

// Results grouped by the video they are in, best video first (the one holding
// the top-ranked moment), matches inside a video in time order.
export function VideoGroups({
  moments,
  openId,
  selected,
  showRank,
  sharedKeys,
  names,
  onOpen,
  onToggleSelect,
}: {
  moments: Moment[];
  openId: string | null;
  selected: Map<string, Moment>;
  showRank: boolean;
  sharedKeys: ReadonlySet<string>;
  names?: Map<string, string>;
  onOpen: (m: Moment) => void;
  onToggleSelect: (m: Moment) => void;
}) {
  const groups = useMemo(() => {
    const byVideo = new Map<string, Hit[]>();
    moments.forEach((moment, i) => {
      const hits = byVideo.get(moment.video_id) ?? [];
      hits.push({ moment, rank: i + 1 });
      byVideo.set(moment.video_id, hits);
    });
    return [...byVideo.entries()];
  }, [moments]);
  return (
    <>
      {groups.map(([videoId, hits]) => (
        <VideoGroup
          collectionName={names?.get(hits[0].moment.collection_id ?? "")}
          hits={hits}
          key={videoId}
          onOpen={onOpen}
          onToggleSelect={onToggleSelect}
          openId={openId}
          selected={selected}
          sharedKeys={sharedKeys}
          showRank={showRank}
        />
      ))}
    </>
  );
}
