import { type PillTone, StatusPill } from "@/components/library/status-pill";
import {
  type CollectionVideo,
  INDEX_STAGES,
  type IndexStage,
} from "@/lib/ambient/index-types";

const STAGE_NAMES: Record<IndexStage, string> = {
  caption: "Caption",
  embed: "Embed",
  rollup: "Summary",
  segment: "Segment",
  transcribe: "Transcribe",
};

type Shown = { label: string; tone: PillTone };

// One stage as a pill. A failed video can still carry "processing" for a stage
// that was running when another failed (rows written before the engine marked
// those "cancelled"), so on a failed video that reads as stopped.
function shown(v: CollectionVideo, stage: IndexStage): Shown {
  const name = STAGE_NAMES[stage];
  const st = v.index_stages?.[stage];
  const failedVideo = v.index_status === "failed";
  switch (st) {
    case "ready":
      return { label: name, tone: "success" };
    case "partial":
      return { label: `${name} partial`, tone: "warning" };
    case "failed":
      return { label: `${name} failed`, tone: "warning" };
    case "skipped":
      return { label: `${name} skipped`, tone: "neutral" };
    case "cancelled":
      return { label: `${name} stopped`, tone: "neutral" };
    case "processing":
      return failedVideo
        ? { label: `${name} stopped`, tone: "neutral" }
        : { label: `${name} running…`, tone: "info" };
    default:
      return {
        label: failedVideo || v.index_status === "ready" ? `${name} —` : name,
        tone: "neutral",
      };
  }
}

export function StageChips({ video }: { video: CollectionVideo }) {
  // Videos indexed before stages were recorded have none: show the overall state.
  if (!video.index_stages || Object.keys(video.index_stages).length === 0) {
    return null;
  }
  return (
    <div className="flex flex-wrap gap-1">
      {INDEX_STAGES.map((stage) => {
        const s = shown(video, stage);
        return (
          <StatusPill className="font-normal" key={stage} tone={s.tone}>
            {s.label}
          </StatusPill>
        );
      })}
    </div>
  );
}

export function VideoStatusPill({ video }: { video: CollectionVideo }) {
  switch (video.index_status) {
    case "ready":
      return (
        <StatusPill tone={video.index_warnings?.length ? "warning" : "success"}>
          {video.index_warnings?.length ? "Indexed with warnings" : "Indexed"}
        </StatusPill>
      );
    case "processing":
      return <StatusPill tone="info">Indexing</StatusPill>;
    case "pending":
      return <StatusPill tone="neutral">Queued</StatusPill>;
    case "failed":
      return <StatusPill tone="warning">Failed</StatusPill>;
    default:
      return <StatusPill tone="neutral">Not indexed</StatusPill>;
  }
}

// The error to show for a failed video, or a plain note when none was kept.
export function errorText(video: CollectionVideo): string {
  return (
    video.index_error?.trim() ||
    "No error message was recorded. This video failed before the engine kept error details; retrying will record one if it fails again."
  );
}
