import { untilText } from "@/lib/quota";

// What the engine reports about paid work (GET /v1/admin/status).
export interface EngineStatus {
  cap_reached: boolean;
  cap_resets_at: string | null;
  daily_spend_cap_usd: number | null;
  imports_allowed: boolean;
  pause_reason: string | null;
  paused: boolean;
  paused_at: string | null;
  runs_allowed: boolean;
  spend_today_usd: number;
}

export type Refusal = { kind: "paused" | "cap"; message: string };

// Why a question can't start right now, in words for the person asking.
// null when questions are allowed.
export function runRefusal(
  status: EngineStatus | null | undefined,
  now: Date = new Date()
): Refusal | null {
  if (!status || status.runs_allowed) {
    return null;
  }
  if (status.paused) {
    const reason = status.pause_reason ? ` (${status.pause_reason})` : "";
    return {
      kind: "paused",
      message: `Questions are paused on this server${reason}. Browsing and search still work.`,
    };
  }
  const resets = status.cap_resets_at
    ? Date.parse(status.cap_resets_at)
    : Number.NaN;
  const when = Number.isNaN(resets)
    ? "tomorrow"
    : untilText(Math.max(0, resets - now.getTime()));
  return {
    kind: "cap",
    message: `This server has reached its daily limit for questions. They start again ${when}. Browsing and search still work.`,
  };
}

// Seconds until questions may start again, for Retry-After. Unknown for a pause.
export function refusalRetryAfter(
  status: EngineStatus,
  now: Date = new Date()
): number | null {
  if (status.paused || !status.cap_resets_at) {
    return null;
  }
  const resets = Date.parse(status.cap_resets_at);
  return Number.isNaN(resets)
    ? null
    : Math.max(1, Math.ceil((resets - now.getTime()) / 1000));
}
