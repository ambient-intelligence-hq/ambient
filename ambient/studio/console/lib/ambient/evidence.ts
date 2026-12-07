// What a multi-video chat's agent looked at, read from the conversation: the
// moments its searches returned, the clips it actually watched (focus_clip,
// grab_frames, search_clip), and the moment ids its answers cite. Drives the
// evidence stage and the citation chips ("watched" vs "caption only").

import type { ChatMessage } from "@/lib/types";
import { formatMomentId } from "./index-types";

export type FoundMoment = {
  momentId: string;
  videoId: string;
  start: number;
  end: number;
  label: string | null;
  caption: string | null;
  metadata: Record<string, string>;
  query: string;
};

export type Evidence = {
  // Every moment a search returned, in order found (first occurrence wins).
  found: FoundMoment[];
  // Spans the agent inspected with a media tool.
  watched: { videoId: string; start: number; end: number }[];
  // Moment ids cited in assistant text, in order, deduplicated.
  cited: string[];
  // Metadata per video, from search results (episode, camera, task…).
  videoMeta: Map<string, Record<string, string>>;
  searches: { query: string; count: number; toolCallId: string }[];
};

// <video_id>@<start>-<end>, also as agents loosely write it:
// "vid_ce2f18c3686cce22 @ 258–295 s" (spaces round @ and the dash, an en or em
// dash, a trailing "s"). Ids are 6+ word characters or dashes. Normalise a
// match with momentIdFromMatch.
export const MOMENT_TEXT_RE =
  /\b([A-Za-z0-9_-]{6,}) ?@ ?(\d+(?:\.\d+)?) ?[-–—] ?(\d+(?:\.\d+)?)(?: ?s\b)?/g;

export const momentIdFromMatch = (m: RegExpMatchArray | string[]) =>
  formatMomentId(m[1], Number(m[2]), Number(m[3]));

const WATCH_TOOLS = new Set(["focus_clip", "grab_frames", "search_clip"]);

// A search_moments result, line by line:
//   1. vid_x@711.7-732.4  [task=Roll bandage, camera=cam_high, …]
//      Close the zip bag: The left arm closes the bag.
export function parseSearchOutput(text: string, query = ""): FoundMoment[] {
  const out: FoundMoment[] = [];
  const lines = text.split("\n");
  for (let i = 0; i < lines.length; i++) {
    const m =
      /^\s*\d+\.\s+(\S+)@(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)\s*(?:\[(.*)\])?/.exec(
        lines[i]
      );
    if (!m) {
      continue;
    }
    const metadata: Record<string, string> = {};
    for (const pair of (m[4] ?? "").split(/,\s*/)) {
      const eq = pair.indexOf("=");
      if (eq > 0) {
        metadata[pair.slice(0, eq).trim()] = pair.slice(eq + 1).trim();
      }
    }
    const next = lines[i + 1]?.trim() ?? "";
    const colon = next.indexOf(": ");
    const isDetail =
      next && !/^\d+\.\s/.test(next) && !next.startsWith("speech:");
    const start = Number(m[2]);
    const end = Number(m[3]);
    out.push({
      caption: isDetail && colon >= 0 ? next.slice(colon + 2) || null : null,
      end,
      label: isDetail
        ? (colon >= 0 ? next.slice(0, colon) : next) || null
        : null,
      metadata,
      momentId: formatMomentId(m[1], start, end),
      query,
      start,
      videoId: m[1],
    });
  }
  return out;
}

const num = (v: unknown) => (typeof v === "number" ? v : Number(v));

export function collectEvidence(messages: ChatMessage[]): Evidence {
  const found: FoundMoment[] = [];
  const seen = new Set<string>();
  const watched: Evidence["watched"] = [];
  const cited: string[] = [];
  const citedSeen = new Set<string>();
  const videoMeta = new Map<string, Record<string, string>>();
  const searches: Evidence["searches"] = [];

  for (const msg of messages) {
    if (msg.role !== "assistant") {
      continue;
    }
    for (const part of msg.parts ?? []) {
      if (part.type === "dynamic-tool") {
        const input = (part.input ?? {}) as Record<string, unknown>;
        if (
          part.toolName === "search_moments" &&
          part.state === "output-available"
        ) {
          const query = String(input.query ?? "");
          const text = typeof part.output === "string" ? part.output : "";
          const results = parseSearchOutput(text, query);
          searches.push({
            count: results.length,
            query,
            toolCallId: part.toolCallId,
          });
          for (const r of results) {
            if (Object.keys(r.metadata).length && !videoMeta.has(r.videoId)) {
              videoMeta.set(r.videoId, r.metadata);
            }
            if (!seen.has(r.momentId)) {
              seen.add(r.momentId);
              found.push(r);
            }
          }
        } else if (WATCH_TOOLS.has(part.toolName) && input.video_id) {
          const start = num(input.start_time);
          const end = num(input.end_time);
          if (Number.isFinite(start) && Number.isFinite(end)) {
            watched.push({
              end,
              start,
              videoId: String(input.video_id).split("@")[0],
            });
          }
        }
      } else if (part.type === "text") {
        for (const m of part.text.matchAll(MOMENT_TEXT_RE)) {
          const id = momentIdFromMatch(m);
          if (!citedSeen.has(id)) {
            citedSeen.add(id);
            cited.push(id);
          }
        }
      }
    }
  }
  return { cited, found, searches, videoMeta, watched };
}

// Did the agent inspect any part of this moment with a media tool?
export function wasWatched(
  evidence: Pick<Evidence, "watched">,
  videoId: string,
  start: number,
  end: number
): boolean {
  return evidence.watched.some(
    (w) => w.videoId === videoId && w.end > start && w.start < end
  );
}
