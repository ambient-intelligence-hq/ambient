import assert from "node:assert/strict";
import { test } from "node:test";
import { mediaKey, mediaKeyScope, mediaKeys } from "./media-key";

const SECRET = "test-secret";
const HOUR = 60 * 60 * 1000;

test("a key opens its own video, with the scope it was made with", () => {
  const t0 = 1_000_000;
  const admin = mediaKey("vid_a", undefined, SECRET, t0);
  assert.deepEqual(mediaKeyScope("vid_a", admin, SECRET, t0 + HOUR), {
    scope: undefined,
  });
  const member = mediaKey("vid_a", { member: "user.1:x" }, SECRET, t0);
  assert.deepEqual(mediaKeyScope("vid_a", member, SECRET, t0), {
    scope: { member: "user.1:x" },
  });
  const visitor = mediaKey("vid_a", "public", SECRET, t0);
  assert.deepEqual(mediaKeyScope("vid_a", visitor, SECRET, t0), {
    scope: "public",
  });
});

test("it lasts hours, long enough to seek, and then stops", () => {
  const key = mediaKey("vid_a", "public", SECRET, 0);
  assert.ok(mediaKeyScope("vid_a", key, SECRET, 5 * HOUR));
  assert.equal(mediaKeyScope("vid_a", key, SECRET, 7 * HOUR), null);
});

test("no key, another video's key, a changed key or scope, or no secret: nothing", () => {
  const key = mediaKey("vid_a", { member: "u1" }, SECRET, 0);
  assert.equal(mediaKeyScope("vid_a", null, SECRET, 0), null);
  assert.equal(mediaKeyScope("vid_a", "", SECRET, 0), null);
  assert.equal(mediaKeyScope("vid_b", key, SECRET, 0), null);
  assert.equal(mediaKeyScope("vid_a", key, "another-secret", 0), null);
  assert.equal(mediaKeyScope("vid_a", key, "", 0), null);
  const [until, , mac] = key.split(".");
  // The same signature with the scope swapped for an admin's is refused.
  const asAdmin = `${until}.${Buffer.from("full").toString("base64url")}.${mac}`;
  assert.equal(mediaKeyScope("vid_a", asAdmin, SECRET, 0), null);
  // So is a later expiry under the old signature.
  const longer = key.replace(/^\d+/, String(Number(until) + 10 * HOUR));
  assert.equal(mediaKeyScope("vid_a", longer, SECRET, 0), null);
  assert.equal(mediaKeyScope("vid_a", "1.2", SECRET, 0), null);
});

test("a page gets one key per video, and none without a secret", () => {
  const keys = mediaKeys(["vid_a", "vid_b", "vid_a"], "public", SECRET, 0);
  assert.deepEqual(Object.keys(keys).sort(), ["vid_a", "vid_b"]);
  assert.ok(mediaKeyScope("vid_b", keys.vid_b, SECRET, 0));
  assert.equal(mediaKeyScope("vid_b", keys.vid_a, SECRET, 0), null);
  assert.deepEqual(mediaKeys(["vid_a"], "public", "", 0), {});
});
