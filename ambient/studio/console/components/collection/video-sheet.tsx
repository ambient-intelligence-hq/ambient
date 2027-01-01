"use client";

import { AlertTriangleIcon, RotateCcwIcon, Trash2Icon } from "lucide-react";
import { useCallback, useRef, useState } from "react";
import useSWR from "swr";
import { Eyebrow } from "@/components/ds";
import { formatDuration } from "@/components/library/labels";
import { contentPath, fmtSpan, visibleMeta } from "@/components/search/clip";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { Skeleton } from "@/components/ui/skeleton";
import { indexFetcher, indexPath } from "@/lib/ambient/index-client";
import type {
  CollectionVideo,
  IndexedSegment,
} from "@/lib/ambient/index-types";
import { errorText, StageChips, VideoStatusPill } from "./stages";

// One video of a collection: the player, its index state and errors, and its
// indexed timeline (summary first, then every segment; click one to play it).
export function VideoSheet({
  video,
  onClose,
  onRetry,
  onRemove,
  retrying,
}: {
  video: CollectionVideo | null;
  onClose: () => void;
  onRetry?: (v: CollectionVideo) => void;
  // Admins only: remove the video from the library for good.
  onRemove?: (v: CollectionVideo) => Promise<void>;
  retrying: boolean;
}) {
  const ref = useRef<HTMLVideoElement>(null);
  const [confirming, setConfirming] = useState(false);
  const [removing, setRemoving] = useState(false);
  const remove = useCallback(async () => {
    if (!(video && onRemove)) {
      return;
    }
    setRemoving(true);
    try {
      await onRemove(video);
    } finally {
      setRemoving(false);
      setConfirming(false);
    }
  }, [video, onRemove]);
  const { data, isLoading } = useSWR<{ data: IndexedSegment[] }>(
    video
      ? indexPath(`files/${encodeURIComponent(video.video_id)}/segments`)
      : null,
    indexFetcher
  );
  const segments = (data?.data ?? []).filter((s) => s.level === 0);
  const summary = (data?.data ?? []).find((s) => s.level === 2);
  const seek = useCallback((t: number) => {
    const v = ref.current;
    if (v) {
      v.currentTime = t;
      v.play().catch(() => undefined);
    }
  }, []);

  return (
    <Sheet
      onOpenChange={(open) => (open ? null : onClose())}
      open={video !== null}
    >
      <SheetContent className="w-full gap-0 overflow-y-auto p-0 data-[side=right]:sm:max-w-xl">
        {video ? (
          <>
            <SheetHeader className="gap-1 p-5 pb-3">
              <SheetTitle className="pr-8 font-medium text-base tracking-[-0.015em]">
                {video.filename ?? video.video_id}
              </SheetTitle>
              <SheetDescription>
                {formatDuration(video.duration_s)} · {video.segments_count ?? 0}{" "}
                segments
                {video.index_seconds
                  ? ` · indexed in ${formatDuration(video.index_seconds)}`
                  : ""}
              </SheetDescription>
            </SheetHeader>

            <div className="flex flex-col gap-5 px-5 pb-6">
              <video
                className="aspect-video w-full rounded-md bg-media"
                controls
                key={video.video_id}
                preload="metadata"
                ref={ref}
                src={`${contentPath(video.video_id)}#t=0.5`}
              >
                <track kind="captions" />
              </video>

              <div className="flex flex-col gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  <VideoStatusPill video={video} />
                  {onRetry &&
                  (video.index_status === "failed" ||
                    video.index_warnings?.length) ? (
                    <Button
                      className="ml-auto"
                      disabled={retrying}
                      onClick={() => onRetry(video)}
                      size="sm"
                      variant="outline"
                    >
                      <RotateCcwIcon />
                      Index again
                    </Button>
                  ) : null}
                </div>
                <StageChips video={video} />
                {video.index_status === "failed" ? (
                  <Notice>{errorText(video)}</Notice>
                ) : null}
                {(video.index_warnings ?? []).map((w) => (
                  <Notice key={w}>{w}</Notice>
                ))}
              </div>

              <div className="flex flex-wrap gap-1.5">
                {visibleMeta(video.metadata).map(([k, v]) => (
                  <span
                    className="inline-flex h-6 items-center rounded-sm border border-line-strong bg-panel px-2 font-ds-mono text-[11px] text-text-secondary"
                    key={k}
                  >
                    {k}: {String(v)}
                  </span>
                ))}
              </div>

              {summary?.caption ? (
                <section className="flex flex-col gap-1">
                  <Eyebrow>Summary</Eyebrow>
                  <p className="text-[13px] text-foreground/80 leading-relaxed">
                    {summary.caption}
                  </p>
                </section>
              ) : null}

              <section className="flex flex-col gap-1">
                <Eyebrow>Segments</Eyebrow>
                {isLoading ? (
                  <Skeleton className="h-40 rounded-none" />
                ) : segments.length === 0 ? (
                  <p className="text-muted-foreground text-sm">
                    Nothing is indexed for this video yet.
                  </p>
                ) : (
                  <ol className="flex flex-col">
                    {segments.map((s) => (
                      <li className="border-t first:border-t-0" key={s.id}>
                        <button
                          className="flex w-full gap-3 py-2.5 text-left text-[13px] transition-colors hover:bg-wash"
                          onClick={() => seek(s.start)}
                          type="button"
                        >
                          <span className="w-[84px] shrink-0 font-ds-mono text-muted-foreground text-xs tabular-nums leading-5">
                            {fmtSpan(s.start, s.end)}
                          </span>
                          <span className="min-w-0">
                            {s.label ? (
                              <span className="font-medium">{s.label}</span>
                            ) : s.extra?.gap ? (
                              // The segmenter found no step here (camera
                              // moving, walking, start or end of recording).
                              <span className="text-muted-foreground">
                                No step
                              </span>
                            ) : (
                              <span className="font-medium">Untitled</span>
                            )}
                            {s.caption ? (
                              <span className="text-foreground/75">
                                {" "}
                                {s.caption}
                              </span>
                            ) : s.extra?.caption_error ? (
                              <span className="text-muted-foreground">
                                {" "}
                                (no caption: {String(s.extra.caption_error)})
                              </span>
                            ) : null}
                            {s.transcript ? (
                              <span className="mt-0.5 block text-muted-foreground">
                                “{s.transcript}”
                              </span>
                            ) : null}
                          </span>
                        </button>
                      </li>
                    ))}
                  </ol>
                )}
              </section>
              {onRemove ? (
                <div className="flex items-center justify-between gap-4 border-line border-t pt-4">
                  <p className="text-muted-foreground text-xs leading-relaxed">
                    Removes the video, its index entries and stored copies.
                    Search and the agent stop returning it.
                  </p>
                  <Button
                    className="shrink-0"
                    disabled={removing}
                    onClick={() => setConfirming(true)}
                    size="sm"
                    variant="outline"
                  >
                    <Trash2Icon />
                    Remove video
                  </Button>
                </div>
              ) : null}
            </div>
            <AlertDialog onOpenChange={setConfirming} open={confirming}>
              <AlertDialogContent>
                <AlertDialogHeader>
                  <AlertDialogTitle>Remove this video?</AlertDialogTitle>
                  <AlertDialogDescription>
                    {video.filename ?? video.video_id} will be removed from
                    the library for everyone, with its index entries and
                    stored copies. This can't be undone. Existing chats about
                    it will stop working.
                  </AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                  <AlertDialogCancel disabled={removing}>Cancel</AlertDialogCancel>
                  <AlertDialogAction disabled={removing} onClick={remove}>
                    Remove video
                  </AlertDialogAction>
                </AlertDialogFooter>
              </AlertDialogContent>
            </AlertDialog>
          </>
        ) : null}
      </SheetContent>
    </Sheet>
  );
}

function Notice({ children }: { children: React.ReactNode }) {
  return (
    <p className="flex gap-2 rounded-md border border-line bg-panel-raised px-3 py-2 font-ds-mono text-[12px] text-bad">
      <AlertTriangleIcon className="mt-0.5 size-3.5 shrink-0" />
      <span className="min-w-0 break-words">{children}</span>
    </p>
  );
}
