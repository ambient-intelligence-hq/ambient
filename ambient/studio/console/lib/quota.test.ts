// Unit tests for the quota rules.
// Run: pnpm exec tsx --test lib/quota.test.ts
import assert from "node:assert/strict";
import { afterEach, describe, it } from "node:test";
import {
  bucketForQuestion,
  clientIp,
  exhaustedMessage,
  isLimited,
  limitFor,
  quotaState,
  quotaSubject,
  retryAfterSeconds,
  untilText,
  windowFor,
} from "./quota";

const KEYS = [
  "STUDIO_ACCESS",
  "QUOTA_FAST_PER_DAY",
  "QUOTA_DEEP_PER_WEEK",
  "QUOTA_COLLECTION_PER_DAY",
  "QUOTA_SEARCH_PER_MINUTE",
  "QUOTA_IP_HEADER",
  "QUOTA_TRUSTED_PROXIES",
];
const env = process.env as Record<string, string | undefined>;
afterEach(() => {
  for (const k of KEYS) {
    Reflect.deleteProperty(env, k);
  }
});

describe("limits", () => {
  it("has defaults on a GitHub install", () => {
    env.STUDIO_ACCESS = "github";
    assert.equal(limitFor("fast"), 10);
    assert.equal(limitFor("collection"), 2);
    assert.equal(limitFor("deep"), 2);
    assert.equal(limitFor("search"), 30);
  });

  it("is off on open and closed installs unless set", () => {
    assert.equal(limitFor("fast"), 0);
    env.STUDIO_ACCESS = "closed";
    assert.equal(limitFor("search"), 0);
    env.QUOTA_FAST_PER_DAY = "5";
    assert.equal(limitFor("fast"), 5);
  });

  it("reads each limit from its variable; 0 or junk turns it off", () => {
    env.STUDIO_ACCESS = "github";
    env.QUOTA_FAST_PER_DAY = "3";
    env.QUOTA_DEEP_PER_WEEK = "0";
    env.QUOTA_SEARCH_PER_MINUTE = "lots";
    assert.equal(limitFor("fast"), 3);
    assert.equal(limitFor("deep"), 0);
    assert.equal(limitFor("search"), 0);
  });

  it("never limits admins", () => {
    assert.equal(isLimited("admin"), false);
    assert.equal(isLimited("member"), true);
    assert.equal(isLimited(undefined), true);
  });
});

describe("buckets", () => {
  it("puts a question in exactly one", () => {
    assert.equal(bucketForQuestion("video", "fast"), "fast");
    assert.equal(bucketForQuestion("video", "agent"), "deep");
    assert.equal(bucketForQuestion("collection", "agent"), "collection");
    assert.equal(bucketForQuestion("videos", "fast"), "collection");
  });
});

describe("windows", () => {
  // A Wednesday.
  const now = new Date("2026-12-09T15:30:20Z");

  it("counts searches by the minute", () => {
    const w = windowFor("search", now);
    assert.equal(w.name, "2026-12-09T15:30");
    assert.equal(w.resetsAt.toISOString(), "2026-12-09T15:31:00.000Z");
    assert.equal(retryAfterSeconds("search", now), 40);
  });

  it("counts Fast and collection questions by the UTC day", () => {
    const w = windowFor("fast", now);
    assert.equal(w.name, "2026-12-09");
    assert.equal(w.resetsAt.toISOString(), "2026-12-10T00:00:00.000Z");
    assert.equal(windowFor("collection", now).name, "2026-12-09");
  });

  it("counts Agent questions by the week, from Monday", () => {
    const w = windowFor("deep", now);
    assert.equal(w.name, "w2026-12-07");
    assert.equal(w.resetsAt.toISOString(), "2026-12-14T00:00:00.000Z");
    // Sunday belongs to the week that started six days before.
    assert.equal(
      windowFor("deep", new Date("2026-12-13T23:59:59Z")).name,
      "w2026-12-07"
    );
    assert.equal(
      windowFor("deep", new Date("2026-12-14T00:00:00Z")).name,
      "w2026-12-14"
    );
  });
});

describe("messages", () => {
  it("says which limit ran out and when it resets", () => {
    env.STUDIO_ACCESS = "github";
    assert.equal(
      exhaustedMessage("fast", new Date("2026-12-09T19:00:00Z")),
      "You've used all 10 Fast-mode questions for today. They reset in 5 hours."
    );
    assert.equal(
      exhaustedMessage("deep", new Date("2026-12-09T00:00:00Z")),
      "You've used all 2 Agent-mode questions for this week. They reset in 5 days."
    );
  });

  it("words the wait", () => {
    assert.equal(untilText(20_000), "in under a minute");
    assert.equal(untilText(10 * 60_000), "in 10 minutes");
    assert.equal(untilText(60 * 60_000), "in 1 hour");
  });

  it("reports what is left, never below zero", () => {
    env.STUDIO_ACCESS = "github";
    assert.equal(quotaState("fast", 4).remaining, 6);
    assert.equal(quotaState("fast", 14).remaining, 0);
  });
});

describe("who is counted", () => {
  it("uses the account when signed in, else the address", () => {
    assert.equal(quotaSubject("u1", "1.2.3.4"), "user:u1");
    assert.equal(quotaSubject(null, "1.2.3.4"), "ip:1.2.3.4");
    assert.equal(quotaSubject(undefined, null), "ip:unknown");
  });

  it("reads the client address from the configured header", () => {
    const h = new Headers({
      "cf-connecting-ip": "9.9.9.9",
      "x-forwarded-for": "1.2.3.4, 10.0.0.1",
    });
    // The last entry is the one the proxy added; earlier ones the caller sent.
    assert.equal(clientIp(h), "10.0.0.1");
    env.QUOTA_TRUSTED_PROXIES = "2";
    assert.equal(clientIp(h), "1.2.3.4");
    env.QUOTA_TRUSTED_PROXIES = "5";
    assert.equal(clientIp(h), "1.2.3.4");
    Reflect.deleteProperty(env, "QUOTA_TRUSTED_PROXIES");
    env.QUOTA_IP_HEADER = "CF-Connecting-IP";
    assert.equal(clientIp(h), "9.9.9.9");
    assert.equal(clientIp(new Headers()), null);
  });
});
