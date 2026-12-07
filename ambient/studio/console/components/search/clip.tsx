"use client";

import { type RefObject, useEffect } from "react";

export const contentPath = (videoId: string) =>
  `${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}/api/ambient/files/${encodeURIComponent(videoId)}/content`;

// "1:48" / "1:02:05" for a time in seconds.
export function fmtTime(t: number): string {
  const s = Math.max(0, Math.floor(t));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${m}:${sec}`;
}

export const fmtSpan = (start: number, end: number) =>
  `${fmtTime(start)}–${fmtTime(end)}`;

// Keeps a <video> inside [start, end]: it opens at start, and playing past the
// end jumps back to start, so a moment plays as a loop.
export function useClipLoop(
  ref: RefObject<HTMLVideoElement | null>,
  start: number,
  end: number
) {
  useEffect(() => {
    const v = ref.current;
    if (!v) {
      return;
    }
    const toStart = () => {
      v.currentTime = start;
    };
    const onTime = () => {
      if (v.currentTime >= end || v.currentTime < start - 0.25) {
        v.currentTime = start;
      }
    };
    if (v.readyState >= 1) {
      toStart();
    } else {
      v.addEventListener("loadedmetadata", toStart, { once: true });
    }
    v.addEventListener("timeupdate", onTime);
    return () => {
      v.removeEventListener("loadedmetadata", toStart);
      v.removeEventListener("timeupdate", onTime);
    };
  }, [ref, start, end]);
}

// Metadata worth showing on a result, without the storage path.
export function visibleMeta(meta: Record<string, unknown>) {
  return Object.entries(meta).filter(
    ([k, v]) => k !== "path" && v !== null && v !== undefined && v !== ""
  );
}

// A moment spanning several segments gets their labels joined with "; " by the
// engine, often the same one repeated ("Close the bag; Close the bag").
export function uniqueLabel(label: string | null | undefined): string {
  const parts = (label ?? "")
    .split(";")
    .map((x) => x.trim())
    .filter(Boolean);
  return [...new Set(parts)].join("; ");
}
