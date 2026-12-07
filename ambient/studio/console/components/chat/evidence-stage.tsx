"use client";

import { LibraryIcon, SearchIcon } from "lucide-react";
import Link from "next/link";
import { useMemo, useState } from "react";
import useSWR from "swr";
import { contentPath } from "@/components/search/clip";
import { MomentPreview } from "@/components/search/moment-preview";
import { Skeleton } from "@/components/ui/skeleton";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { useActiveVideo } from "@/hooks/use-active-chat";
import { wasWatched } from "@/lib/ambient/evidence";
import { indexFetcher, indexPath } from "@/lib/ambient/index-client";
import {
  type Collection,
  type CollectionVideosPage,
  formatMomentId,
  type Moment,
  type MomentDetail,
  parseMomentId,
} from "@/lib/ambient/index-types";
import { cn } from "@/lib/utils";
import { momentLabel, useMomentEvidence } from "./moment-evidence";

// The left side of a chat about a collection or several videos: the moment
// on stage (playing as a loop, with its segments and other camera views) and
// every moment behind the answer, marked by whether the agent watched it or
// relied on the index caption.
export function EvidenceStage() {
  const { collectionId, scopeVideoIds } = useActiveVideo();
  const ctx = useMomentEvidence();
  const { data: collection } = useSWR<Collection>(
    collectionId
      ? indexPath(`collections/${encodeURIComponent(collectionId)}`)
      : null,
    indexFetcher
  );

  return (
    <div className="mx-auto flex w-full max-w-3xl shrink-0 flex-col gap-4">
      <div className="flex flex-wrap items-center gap-2">
        <span className="inline-flex h-9 items-center gap-2 rounded-full border bg-card px-3.5 text-[13px]">
          <LibraryIcon className="size-3.5 text-muted-foreground" />
          {collectionId ? (
            <>
              <b className="font-semibold">
                {collection?.name ?? "Collection"}
              </b>
              {collection ? (
                <span className="text-muted-foreground">
                  {collection.counts.indexed.toLocaleString()} videos
                </span>
              ) : null}
            </>
          ) : (
            <b className="font-semibold">
              {scopeVideoIds?.length ?? 0} chosen video
              {(scopeVideoIds?.length ?? 0) === 1 ? "" : "s"}
            </b>
          )}
        </span>
        {collectionId ? (
          <Link
            className="ml-auto inline-flex h-9 items-center gap-1.5 rounded-lg border bg-card px-3 font-medium text-[13px] hover:bg-muted"
            href={`/search?collection=${encodeURIComponent(collectionId)}`}
          >
            <SearchIcon className="size-3.5" />
            Open in Search
          </Link>
        ) : null}
      </div>

      {ctx?.currentId ? (
        <StagedMoment collectionId={collectionId} momentId={ctx.currentId} />
      ) : (
        <div className="flex aspect-video w-full flex-col items-center justify-center gap-2 rounded-3xl border border-dashed bg-card/50 p-8 text-center">
          <p className="font-medium">
            Ask about{" "}
            {collectionId
              ? (collection?.name ?? "this collection")
              : "these videos"}
          </p>
          <p className="max-w-md text-muted-foreground text-sm">
            The agent searches the index, watches the moments that matter and
            cites them. Each one shows up here, ready to play.
          </p>
        </div>
      )}

      <MomentStrip />
    </div>
  );
}

// The moment on stage, as a search-style preview: label and caption from the
// agent's search results when known, else from the index. Other camera views
// of the same episode come from the collection's videos.
function StagedMoment({
  momentId,
  collectionId,
}: {
  momentId: string;
  collectionId: string | null;
}) {
  const ctx = useMomentEvidence();
  const found = ctx?.evidence.found.find((f) => f.momentId === momentId);
  const { data: detail } = useSWR<MomentDetail>(
    found ? null : indexPath("moments", { id: momentId }),
    indexFetcher
  );
  const p = parseMomentId(momentId);
  const meta: Record<string, unknown> =
    found?.metadata ??
    detail?.metadata ??
    (p ? ctx?.evidence.videoMeta.get(p.videoId) : undefined) ??
    {};
  const episode = meta.episode_index;
  const { data: views } = useSWR<CollectionVideosPage>(
    collectionId && episode !== undefined && episode !== null
      ? indexPath(`collections/${encodeURIComponent(collectionId)}/videos`, {
          "meta.episode_index": String(episode),
        })
      : null,
    indexFetcher
  );
  const moment: Moment | null = (() => {
    if (!p) {
      return null;
    }
    const also = (views?.data ?? [])
      .filter((v) => v.video_id !== p.videoId && v.index_status === "ready")
      .map((v) => formatMomentId(v.video_id, p.start, p.end));
    return {
      caption: found?.caption ?? detail?.caption ?? null,
      collection_id: collectionId,
      end: p.end,
      label: found?.label ?? detail?.label ?? null,
      metadata: meta,
      moment_id: momentId,
      score: 0,
      start: p.start,
      transcript_snippet: null,
      type: "moment",
      video_id: p.videoId,
      why: also.length ? { also } : {},
    };
  })();

  if (!moment) {
    return null;
  }
  if (!found && !detail) {
    return <Skeleton className="aspect-[4/3] w-full rounded-2xl" />;
  }
  return (
    <MomentPreview moment={moment} onOpenMoment={(id) => ctx?.openMoment(id)} />
  );
}

type StripItem = {
  id: string;
  videoId: string;
  start: number;
  end: number;
  cited: boolean;
};

function MomentStrip() {
  const ctx = useMomentEvidence();
  const [show, setShow] = useState<"cited" | "all">("cited");
  const items = useMemo<StripItem[]>(() => {
    if (!ctx) {
      return [];
    }
    const out: StripItem[] = [];
    const seen = new Set<string>();
    const add = (id: string, cited: boolean) => {
      const p = parseMomentId(id);
      if (!p || seen.has(id)) {
        return;
      }
      seen.add(id);
      out.push({ cited, end: p.end, id, start: p.start, videoId: p.videoId });
    };
    for (const id of ctx.evidence.cited) {
      add(id, true);
    }
    for (const f of ctx.evidence.found) {
      add(f.momentId, false);
    }
    return out;
  }, [ctx]);
  if (!ctx || items.length === 0) {
    return null;
  }
  const { evidence } = ctx;
  const citedCount = evidence.cited.length;
  const watchedCount = items.filter((i) =>
    wasWatched(evidence, i.videoId, i.start, i.end)
  ).length;
  const shown =
    show === "cited" && citedCount ? items.filter((i) => i.cited) : items;

  return (
    <section
      aria-labelledby="moments-heading"
      className="flex flex-col gap-2.5"
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <h2 className="font-semibold text-[15px]" id="moments-heading">
          Moments in this answer
        </h2>
        <span className="text-muted-foreground text-[13px]">
          {evidence.found.length} found by search · {watchedCount} watched ·{" "}
          {citedCount} cited
        </span>
        {citedCount ? (
          <ToggleGroup
            aria-label="Show"
            className="ml-auto"
            onValueChange={(v) => (v ? setShow(v as "cited" | "all") : null)}
            type="single"
            value={show}
          >
            <ToggleGroupItem className="h-7 text-xs" value="cited">
              Cited
            </ToggleGroupItem>
            <ToggleGroupItem className="h-7 text-xs" value="all">
              All {items.length}
            </ToggleGroupItem>
          </ToggleGroup>
        ) : null}
      </div>
      <div className="grid grid-cols-[repeat(auto-fill,minmax(150px,1fr))] gap-2.5">
        {shown.map((it) => {
          const watched = wasWatched(evidence, it.videoId, it.start, it.end);
          const active = ctx.currentId === it.id;
          return (
            <button
              className={cn(
                "flex min-w-0 flex-col gap-1.5 rounded-xl border bg-card p-2 text-left transition-colors",
                active
                  ? "border-foreground ring-1 ring-foreground"
                  : "hover:border-foreground/30"
              )}
              key={it.id}
              onClick={() => ctx.openMoment(it.id)}
              type="button"
            >
              <span className="relative block h-[72px] overflow-hidden rounded-lg bg-neutral-900">
                <video
                  aria-hidden="true"
                  className="size-full object-cover"
                  muted
                  playsInline
                  preload="metadata"
                  src={`${contentPath(it.videoId)}#t=${(it.start + Math.min(0.5, (it.end - it.start) / 2)).toFixed(2)}`}
                  tabIndex={-1}
                />
              </span>
              <span className="truncate font-medium text-xs">
                {momentLabel(evidence, it.videoId, it.start, it.end)}
              </span>
              <span
                className={cn(
                  "self-start rounded-full px-2 py-px text-[11px]",
                  watched
                    ? "bg-foreground text-background"
                    : it.cited
                      ? "border border-foreground/40 border-dashed"
                      : "bg-muted text-muted-foreground"
                )}
              >
                {watched ? "Watched" : it.cited ? "Caption only" : "Found"}
              </span>
            </button>
          );
        })}
      </div>
    </section>
  );
}
