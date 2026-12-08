"use client";

import { useEffect } from "react";
import useSWR from "swr";
import type { QuotaState } from "@/lib/quota";
import { cn } from "@/lib/utils";

const fetcher = (url: string) =>
  fetch(url).then((r) => (r.ok ? r.json() : { data: [] }));

const SHORT: Record<string, string> = {
  collection: "Collection",
  deep: "Agent",
  fast: "Fast",
};
const WHEN: Record<string, string> = {
  collection: "today",
  deep: "this week",
  fast: "today",
};

// Under the composer: how many questions the signed-in member has left in
// each kind. Shows nothing for admins and on installs without limits.
// Refreshes when an answer finishes (`busy` goes false).
export function QuotaNote({ busy }: { busy: boolean }) {
  const { data, mutate } = useSWR<{ data: QuotaState[] }>(
    `${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}/api/quota`,
    fetcher,
    { revalidateOnFocus: false }
  );
  useEffect(() => {
    if (!busy) {
      mutate();
    }
  }, [busy, mutate]);

  const questions = (data?.data ?? []).filter((q) => q.bucket !== "search");
  if (questions.length === 0) {
    return null;
  }
  return (
    <p className="flex flex-wrap justify-center gap-x-3 gap-y-0.5 px-2 font-ds-mono text-[11px] text-muted-foreground">
      <span className="uppercase tracking-[0.08em]">Questions left</span>
      {questions.map((q) => (
        <span
          className={cn(q.remaining === 0 && "text-bad")}
          key={q.bucket}
          title={`Resets ${new Date(q.resetsAt).toLocaleString()}`}
        >
          {SHORT[q.bucket]} {q.remaining}/{q.limit} {WHEN[q.bucket]}
        </span>
      ))}
    </p>
  );
}
