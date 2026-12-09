// Limits on one access token's use of the MCP endpoint. Rules only (no
// database), so they can be unit tested; lib/mcp/server.ts counts.
//
// Each is an environment variable read on every call; 0 turns one off. Unlike
// the question quotas (lib/quota.ts) these apply to every token, an admin's
// too: they are there to stop an agent that is stuck in a loop.

import { untilText } from "../quota";

export type McpLimit =
  | "callsPerMinute"
  | "callsPerDay"
  | "framesPerCall"
  | "framesPerDay";

const RULES: Record<McpLimit, { env: string; fallback: number }> = {
  callsPerDay: { env: "MCP_CALLS_PER_DAY", fallback: 2000 },
  callsPerMinute: { env: "MCP_CALLS_PER_MINUTE", fallback: 60 },
  framesPerCall: { env: "MCP_FRAMES_PER_CALL", fallback: 8 },
  framesPerDay: { env: "MCP_FRAMES_PER_DAY", fallback: 400 },
};

export function mcpLimit(name: McpLimit): number {
  const rule = RULES[name];
  const raw = process.env[rule.env];
  if (raw === undefined || raw.trim() === "") {
    return rule.fallback;
  }
  const n = Number(raw);
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : 0;
}

export const mcpLimits = (): Record<McpLimit, number> => ({
  callsPerDay: mcpLimit("callsPerDay"),
  callsPerMinute: mcpLimit("callsPerMinute"),
  framesPerCall: mcpLimit("framesPerCall"),
  framesPerDay: mcpLimit("framesPerDay"),
});

const MINUTE = 60_000;
const DAY = 24 * 60 * MINUTE;

// The fixed UTC window `now` falls in: a name to count under and when it ends.
export function mcpWindow(
  period: "minute" | "day",
  now: Date = new Date()
): { name: string; resetsAt: Date } {
  const size = period === "minute" ? MINUTE : DAY;
  const start = Math.floor(now.getTime() / size) * size;
  return {
    name: new Date(start).toISOString().slice(0, period === "minute" ? 16 : 10),
    resetsAt: new Date(start + size),
  };
}

export type Refusal = { message: string; retryAfter: number };

// What to tell an agent that has run out. It says when to try again, so the
// agent can wait or stop instead of retrying at once.
export function refusal(
  what: "calls this minute" | "calls today" | "frames today",
  limit: number,
  resetsAt: Date,
  now: Date = new Date()
): Refusal {
  const ms = Math.max(0, resetsAt.getTime() - now.getTime());
  const unit = what === "frames today" ? "frames" : "tool calls";
  const span = what === "calls this minute" ? "a minute" : "a day";
  return {
    message: `Rate limit: this access token may make ${limit} ${unit} ${span} and has used them all. Try again ${untilText(ms)}. Do not retry before then.`,
    retryAfter: Math.max(1, Math.ceil(ms / 1000)),
  };
}

// How many frames one get_frames call may return: what was asked for, held to
// the per-call cap.
export function framesAllowed(asked: unknown): number {
  const n = Number.isFinite(Number(asked)) ? Math.floor(Number(asked)) : 4;
  const cap = mcpLimit("framesPerCall");
  return Math.max(1, cap > 0 ? Math.min(n, cap) : Math.min(n, 32));
}
