"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { cn } from "@/lib/utils";

const base = process.env.NEXT_PUBLIC_BASE_PATH ?? "";
const filePath = (videoId: string) =>
  `${base}/api/ambient/files/${encodeURIComponent(videoId)}`;

// The frame shown for a moment: just inside it, since many recordings open on
// a black frame at exactly 0:00. Leave the span out for the video's poster.
export function thumbTime(start: number, end: number): string {
  return (start + Math.min(0.5, Math.max(0, end - start) / 2)).toFixed(1);
}

export function thumbPath(videoId: string, start?: number, end?: number) {
  const t =
    start === undefined ? "" : `?t=${thumbTime(start, end ?? start + 1)}`;
  return `${filePath(videoId)}/thumbnail${t}`;
}

// A still image of a video or of a moment in it. It loads a small image the
// engine made at index time, not the video. If there is no image (the engine
// could not make one), it falls back to the video's own frame.
export function VideoThumb({
  videoId,
  start,
  end,
  className,
}: {
  videoId: string;
  start?: number;
  end?: number;
  className?: string;
}) {
  const [failed, setFailed] = useState(false);
  const onError = useCallback(() => setFailed(true), []);
  // An image that failed before the page became interactive never fires
  // onError, so look once after mounting.
  const img = useRef<HTMLImageElement>(null);
  useEffect(() => {
    const el = img.current;
    if (el?.complete && el.naturalWidth === 0) {
      setFailed(true);
    }
  }, []);
  if (failed) {
    const t = start === undefined ? "1" : thumbTime(start, end ?? start + 1);
    return (
      <video
        aria-hidden="true"
        className={cn("size-full object-cover", className)}
        muted
        playsInline
        preload="metadata"
        src={`${filePath(videoId)}/content#t=${t}`}
        tabIndex={-1}
      />
    );
  }
  return (
    // biome-ignore lint/performance/noImgElement: served by the engine or object storage, not a static asset
    <img
      alt=""
      aria-hidden="true"
      className={cn("size-full object-cover", className)}
      decoding="async"
      height={270}
      loading="lazy"
      onError={onError}
      ref={img}
      src={thumbPath(videoId, start, end)}
      width={480}
    />
  );
}
