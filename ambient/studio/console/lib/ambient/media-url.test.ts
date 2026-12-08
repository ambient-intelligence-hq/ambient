import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import type { MediaUrl } from "./engine";
import { clearMediaUrlCache, mediaUrlFor, reuseFor } from "./media-url";

const signed = (url: string, expiresInMs: number, now = 0): MediaUrl => ({
  expires_at: new Date(now + expiresInMs).toISOString(),
  kind: "signed",
  url,
});

beforeEach(() => clearMediaUrlCache());

test("a signed URL is reused, but not close to its expiry", () => {
  assert.equal(reuseFor(signed("u", 60 * 60 * 1000), 0), 5 * 60 * 1000);
  assert.equal(reuseFor(signed("u", 3 * 60 * 1000), 0), 60 * 1000);
  assert.equal(reuseFor(signed("u", 60 * 1000), 0), 0);
});

test("the engine is asked once per video and scope while the answer is fresh", async () => {
  let calls = 0;
  let t = 0;
  const fetchUrl = (id: string) => {
    calls += 1;
    return Promise.resolve(
      signed(`https://store/${id}?sig=${calls}`, 3_600_000, t)
    );
  };
  const now = () => t;
  assert.equal(
    await mediaUrlFor("v1", undefined, fetchUrl, now),
    "https://store/v1?sig=1"
  );
  assert.equal(
    await mediaUrlFor("v1", undefined, fetchUrl, now),
    "https://store/v1?sig=1"
  );
  assert.equal(
    await mediaUrlFor("v1", "public", fetchUrl, now),
    "https://store/v1?sig=2"
  );
  t = 6 * 60 * 1000;
  assert.equal(
    await mediaUrlFor("v1", undefined, fetchUrl, now),
    "https://store/v1?sig=3"
  );
});

test("no storage copy, or an engine that cannot answer, means stream through the Studio", async () => {
  const none = () =>
    Promise.resolve<MediaUrl>({ expires_at: null, kind: "content", url: null });
  assert.equal(await mediaUrlFor("v2", undefined, none), null);
  const down = () => Promise.reject(new Error("engine down"));
  assert.equal(await mediaUrlFor("v3", undefined, down), null);
});
