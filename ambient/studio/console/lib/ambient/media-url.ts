import { type EngineScope, getFileUrl, type MediaUrl } from "./engine";

// A video's storage URL is asked for on every seek (each one is a new request
// for the same <video src>), so keep the answer for a few minutes: well inside
// a signed URL's life, and short enough that a collection made private stops
// being handed out soon after.
const KEEP_MS = 5 * 60 * 1000;
const SAFETY_MS = 2 * 60 * 1000;
const MAX_ENTRIES = 5000;

type Entry = { until: number; url: string | null };
const cache = new Map<string, Entry>();

// How long an engine answer may be reused, in ms from `now`.
export function reuseFor(media: MediaUrl, now: number): number {
  if (!media.url) {
    return KEEP_MS;
  }
  if (!media.expires_at) {
    return KEEP_MS;
  }
  const left = Date.parse(media.expires_at) - now - SAFETY_MS;
  return Math.max(0, Math.min(KEEP_MS, Number.isFinite(left) ? left : 0));
}

// The URL to send the browser to, or null to stream the bytes through the
// Studio (the engine has no object-storage copy, or could not be asked).
export async function mediaUrlFor(
  id: string,
  scope: EngineScope,
  fetchUrl: typeof getFileUrl = getFileUrl,
  now: () => number = Date.now
): Promise<string | null> {
  // Every caller but an admin sees the same thing (public data), so one entry
  // serves members and visitors alike.
  const key = `${scope === undefined ? "full" : "public"}:${id}`;
  const hit = cache.get(key);
  if (hit && hit.until > now()) {
    return hit.url;
  }
  let media: MediaUrl;
  try {
    media = await fetchUrl(id, scope);
  } catch {
    return null;
  }
  const keep = reuseFor(media, now());
  if (keep > 0) {
    if (cache.size >= MAX_ENTRIES) {
      cache.clear();
    }
    cache.set(key, { until: now() + keep, url: media.url });
  }
  return media.url;
}

export const clearMediaUrlCache = () => cache.clear();
