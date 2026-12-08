"use client";

import useSWR from "swr";
import { StatusPill } from "@/components/ds";
import type { Refusal } from "@/lib/engine-status";

const fetcher = (url: string) =>
  fetch(url).then((r) => (r.ok ? r.json() : { refusal: null }));

export const STATUS_URL = `${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}/api/status`;

// Above the composer while the server isn't taking questions: an admin paused
// it, or it reached its daily spend cap. Nothing otherwise.
export function EngineStatusNote() {
  const { data } = useSWR<{ refusal: Refusal | null }>(STATUS_URL, fetcher, {
    refreshInterval: 60_000,
  });
  const refusal = data?.refusal;
  if (!refusal) {
    return null;
  }
  return (
    <div
      className="flex items-start gap-3 rounded-sm border border-line-strong bg-panel px-3 py-2 text-sm"
      role="status"
    >
      <StatusPill className="mt-px shrink-0" tone="bad">
        {refusal.kind === "paused" ? "Paused" : "Daily limit"}
      </StatusPill>
      <p className="text-foreground">{refusal.message}</p>
    </div>
  );
}
