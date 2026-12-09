// Usage quotas for people who are not admins: how many questions and searches
// each may make in a window. This file is the rules only (no database), so it
// can be unit tested; lib/db/queries.ts counts, and the routes enforce.
//
// Every limit is an environment variable, read on each request, so changing
// one needs a restart and no release. 0 turns a limit off.

import { accessMode, type Role } from "./access";

export type Bucket = "fast" | "collection" | "deep" | "search";
type Period = "minute" | "day" | "week";

type Rule = { env: string; fallback: number; period: Period; label: string };

// A question counts against exactly one bucket:
//   collection: about a whole collection or several videos
//   deep:       about one video, in Agent mode (many model calls)
//   fast:       about one video, in Fast mode (one model call)
export const RULES: Record<Bucket, Rule> = {
  collection: {
    env: "QUOTA_COLLECTION_PER_DAY",
    fallback: 2,
    label: "collection questions",
    period: "day",
  },
  deep: {
    env: "QUOTA_DEEP_PER_WEEK",
    fallback: 2,
    label: "Agent-mode questions",
    period: "week",
  },
  fast: {
    env: "QUOTA_FAST_PER_DAY",
    fallback: 10,
    label: "Fast-mode questions",
    period: "day",
  },
  search: {
    env: "QUOTA_SEARCH_PER_MINUTE",
    fallback: 30,
    label: "searches",
    period: "minute",
  },
};

// The limit for a bucket, or 0 for none. The built-in defaults apply only on a
// GitHub install, where the people asking are not the people paying. Open and
// closed installs are unlimited unless a limit is set by hand.
export function limitFor(bucket: Bucket): number {
  const rule = RULES[bucket];
  const raw = process.env[rule.env];
  if (raw === undefined || raw.trim() === "") {
    return accessMode() === "github" ? rule.fallback : 0;
  }
  const n = Number(raw);
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : 0;
}

// Admins run the install and are never limited.
export const isLimited = (role: Role | undefined): boolean => role !== "admin";

export function bucketForQuestion(
  scope: "video" | "collection" | "videos",
  mode: "agent" | "fast"
): Bucket {
  if (scope !== "video") {
    return "collection";
  }
  return mode === "agent" ? "deep" : "fast";
}

const MINUTE = 60_000;
const DAY = 24 * 60 * MINUTE;

// The fixed window `now` falls in: a name to count under, and when it ends.
// Days and weeks are UTC; weeks start on Monday.
export function windowFor(
  bucket: Bucket,
  now: Date = new Date()
): { name: string; resetsAt: Date } {
  const { period } = RULES[bucket];
  const t = now.getTime();
  if (period === "minute") {
    const start = Math.floor(t / MINUTE) * MINUTE;
    return {
      name: new Date(start).toISOString().slice(0, 16),
      resetsAt: new Date(start + MINUTE),
    };
  }
  const dayStart = Math.floor(t / DAY) * DAY;
  if (period === "day") {
    return {
      name: new Date(dayStart).toISOString().slice(0, 10),
      resetsAt: new Date(dayStart + DAY),
    };
  }
  // getUTCDay: Sunday is 0. Days since Monday:
  const sinceMonday = (new Date(dayStart).getUTCDay() + 6) % 7;
  const weekStart = dayStart - sinceMonday * DAY;
  return {
    name: `w${new Date(weekStart).toISOString().slice(0, 10)}`,
    resetsAt: new Date(weekStart + 7 * DAY),
  };
}

// Who a count belongs to: the account when signed in, otherwise the address.
export function quotaSubject(
  userId: string | undefined | null,
  ip: string | null
): string {
  return userId ? `user:${userId}` : `ip:${ip ?? "unknown"}`;
}

// The caller's address as the proxy in front of the Studio reports it.
// QUOTA_IP_HEADER names the header (default x-forwarded-for; behind Cloudflare
// use cf-connecting-ip). Each proxy adds the address it saw to the end of the
// list, and anything before that is whatever the caller chose to send, so the
// entry read is the one the outermost trusted proxy added: the last, or with
// QUOTA_TRUSTED_PROXIES=n proxies in front, the nth from the end.
export function clientIp(headers: Headers): string | null {
  const name = (process.env.QUOTA_IP_HEADER || "x-forwarded-for").toLowerCase();
  const entries = (headers.get(name) ?? "")
    .split(",")
    .map((e) => e.trim())
    .filter(Boolean);
  const proxies = Math.floor(Number(process.env.QUOTA_TRUSTED_PROXIES)) || 1;
  return entries.at(-Math.max(1, proxies)) ?? entries[0] ?? null;
}

export type QuotaState = {
  bucket: Bucket;
  label: string;
  limit: number;
  remaining: number;
  resetsAt: string;
  used: number;
};

export function quotaState(
  bucket: Bucket,
  used: number,
  now: Date = new Date()
): QuotaState {
  const limit = limitFor(bucket);
  return {
    bucket,
    label: RULES[bucket].label,
    limit,
    remaining: Math.max(0, limit - used),
    resetsAt: windowFor(bucket, now).resetsAt.toISOString(),
    used,
  };
}

const UNIT: Record<Period, string> = {
  day: "today",
  minute: "this minute",
  week: "this week",
};

// What to tell someone who has run out, e.g.
// "You've used all 10 Fast-mode questions for today. They reset in 5 hours."
export function exhaustedMessage(
  bucket: Bucket,
  now: Date = new Date()
): string {
  const rule = RULES[bucket];
  const limit = limitFor(bucket);
  const ms = windowFor(bucket, now).resetsAt.getTime() - now.getTime();
  return `You've used all ${limit} ${rule.label} for ${UNIT[rule.period]}. They reset ${untilText(ms)}.`;
}

export function untilText(ms: number): string {
  const minutes = Math.ceil(ms / MINUTE);
  if (minutes <= 1) {
    return "in under a minute";
  }
  if (minutes < 60) {
    return `in ${minutes} minutes`;
  }
  const hours = Math.ceil(minutes / 60);
  if (hours <= 48) {
    return `in ${hours} ${hours === 1 ? "hour" : "hours"}`;
  }
  return `in ${Math.ceil(hours / 24)} days`;
}

export const retryAfterSeconds = (bucket: Bucket, now: Date = new Date()) =>
  Math.max(
    1,
    Math.ceil(
      (windowFor(bucket, now).resetsAt.getTime() - now.getTime()) / 1000
    )
  );
