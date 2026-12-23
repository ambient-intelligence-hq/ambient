// A key for one video's bytes and still images, for a results page's frame.
//
// The frame is sealed (no origin of its own), so the browser sends no sign-in
// cookie with what it loads, and /api/ambient/files/<id>/content and
// /thumbnail would answer 401 on an install that needs sign-in. The results
// page, which did check the viewer, gives the frame one key per video on the
// page. A key opens only that video's content and thumbnail, only for GET,
// only for a few hours (a player asks for the content again on each seek),
// and only with the scope the viewer had when the page was opened: it never
// shows anyone more than they could see signed in.

import { createHmac, timingSafeEqual } from "node:crypto";
import type { EngineScope } from "@/lib/ambient/engine-auth";

const LIFE_MS = 6 * 60 * 60 * 1000;

// The scope a key carries, as text: "full" (an admin), "public", or
// "m:<user id>" (a member).
function scopeTag(scope: EngineScope): string {
  if (scope === undefined) {
    return "full";
  }
  if (scope === "public") {
    return "public";
  }
  return `m:${scope.member}`;
}

function scopeOf(tag: string): EngineScope | null {
  if (tag === "full") {
    return; // undefined: an admin's scope (lib/ambient/engine-auth.ts)
  }
  if (tag === "public") {
    return "public";
  }
  if (tag.startsWith("m:") && tag.length > 2) {
    return { member: tag.slice(2) };
  }
  return null;
}

const sign = (videoId: string, tag: string, until: number, secret: string) =>
  createHmac("sha256", secret)
    .update(`results-media:${videoId}:${tag}:${until}`)
    .digest("base64url");

export function mediaKey(
  videoId: string,
  scope: EngineScope,
  secret: string,
  now: number = Date.now()
): string {
  const until = now + LIFE_MS;
  const tag = scopeTag(scope);
  return `${until}.${Buffer.from(tag).toString("base64url")}.${sign(videoId, tag, until, secret)}`;
}

// The scope a valid key for this video grants, or null for no key, a key for
// another video, an expired or altered key, or no secret to check it with.
export function mediaKeyScope(
  videoId: string,
  key: string | null,
  secret: string,
  now: number = Date.now()
): { scope: EngineScope } | null {
  const parts = (key ?? "").split(".");
  if (!secret || parts.length !== 3) {
    return null;
  }
  const [untilText, tagText, mac] = parts;
  const until = Number(untilText);
  if (!(mac && Number.isFinite(until)) || until < now) {
    return null;
  }
  const tag = Buffer.from(tagText, "base64url").toString();
  const scope = scopeOf(tag);
  if (scope === null) {
    return null;
  }
  const want = Buffer.from(sign(videoId, tag, until, secret));
  const got = Buffer.from(mac);
  if (want.length !== got.length || !timingSafeEqual(want, got)) {
    return null;
  }
  return { scope };
}

// One key per video on a page, for the frame's media URLs.
export function mediaKeys(
  videoIds: Iterable<string>,
  scope: EngineScope,
  secret: string,
  now: number = Date.now()
): Record<string, string> {
  const out: Record<string, string> = {};
  if (!secret) {
    return out;
  }
  for (const id of videoIds) {
    out[id] ??= mediaKey(id, scope, secret, now);
  }
  return out;
}
