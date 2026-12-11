// A short-lived key for a page's frame. The frame is sealed, so it is asked
// for without the viewer's sign-in; when a page is not open to everyone, the
// Studio page (which did check the viewer) hands the frame this key instead.

import { createHmac, timingSafeEqual } from "node:crypto";

const LIFE_MS = 10 * 60 * 1000;

const sign = (pageId: string, until: number, secret: string): string =>
  createHmac("sha256", secret)
    .update(`results-frame:${pageId}:${until}`)
    .digest("base64url");

export function frameKey(
  pageId: string,
  secret: string,
  now: number = Date.now()
): string {
  const until = now + LIFE_MS;
  return `${until}.${sign(pageId, until, secret)}`;
}

export function frameKeyOk(
  pageId: string,
  key: string | null,
  secret: string,
  now: number = Date.now()
): boolean {
  const [untilText, mac] = (key ?? "").split(".");
  const until = Number(untilText);
  if (!(secret && mac && Number.isFinite(until)) || until < now) {
    return false;
  }
  const want = Buffer.from(sign(pageId, until, secret));
  const got = Buffer.from(mac);
  return want.length === got.length && timingSafeEqual(want, got);
}
