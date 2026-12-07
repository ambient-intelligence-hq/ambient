"use client";

import { PlayIcon } from "lucide-react";
import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useMemo,
  useState,
} from "react";
import { fmtSpan } from "@/components/search/clip";
import {
  collectEvidence,
  type Evidence,
  wasWatched,
} from "@/lib/ambient/evidence";
import { parseMomentId } from "@/lib/ambient/index-types";
import type { ChatMessage } from "@/lib/types";
import { cn } from "@/lib/utils";

// Shared by the evidence stage (left) and the conversation (right) of a
// multi-video chat: what the agent found, watched and cited, and which moment
// is on the stage. A citation chip in an answer opens its moment there.
type MomentEvidenceValue = {
  evidence: Evidence;
  currentId: string | null;
  openMoment: (id: string) => void;
};

const MomentEvidenceContext = createContext<MomentEvidenceValue | null>(null);

export function MomentEvidenceProvider({
  messages,
  children,
}: {
  messages: ChatMessage[];
  children: ReactNode;
}) {
  const evidence = useMemo(() => collectEvidence(messages), [messages]);
  const [picked, setPicked] = useState<string | null>(null);
  // Until someone picks one: the latest cited moment, else the first found.
  const currentId =
    picked ?? evidence.cited.at(-1) ?? evidence.found[0]?.momentId ?? null;
  const value = useMemo(
    () => ({ currentId, evidence, openMoment: setPicked }),
    [currentId, evidence]
  );
  return (
    <MomentEvidenceContext.Provider value={value}>
      {children}
    </MomentEvidenceContext.Provider>
  );
}

export function useMomentEvidence() {
  return useContext(MomentEvidenceContext);
}

// "ep 21297 · cam_high · 0:12–0:24" when the video's metadata is known.
export function momentLabel(
  evidence: Evidence | undefined,
  videoId: string,
  start: number,
  end: number
): string {
  const meta = evidence?.videoMeta.get(videoId);
  return [
    meta?.episode_index ? `ep ${meta.episode_index}` : null,
    meta?.camera ?? null,
    fmtSpan(start, end),
  ]
    .filter(Boolean)
    .join(" · ");
}

// A cited moment in an answer. Solid when the agent watched it, dashed when the
// claim rests on the index caption only. Outside a multi-video chat (no
// provider) it still renders, as a plain chip.
export function MomentChip({ id }: { id: string }) {
  const ctx = useMomentEvidence();
  const p = parseMomentId(id);
  const open = useCallback(() => ctx?.openMoment(id), [ctx, id]);
  if (!p) {
    return <span>{id}</span>;
  }
  const watched = ctx
    ? wasWatched(ctx.evidence, p.videoId, p.start, p.end)
    : true;
  const active = ctx?.currentId === id;
  return (
    <button
      className={cn(
        "mx-0.5 inline-flex items-center gap-1 rounded-full border px-2 py-px align-baseline font-ds-mono text-[11.5px] no-underline transition-colors",
        watched
          ? "border-primary bg-primary text-primary-foreground hover:bg-primary/85"
          : "border-line-strong border-dashed bg-transparent text-text-secondary hover:bg-wash",
        active && "ring-1 ring-brand ring-offset-2 ring-offset-background"
      )}
      onClick={open}
      title={`${watched ? "Watched by the agent" : "From the index caption only"} · ${id}`}
      type="button"
    >
      <PlayIcon className="size-2.5 fill-current" />
      {momentLabel(ctx?.evidence, p.videoId, p.start, p.end)}
    </button>
  );
}
