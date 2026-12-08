import assert from "node:assert/strict";
import { test } from "node:test";
import { robotsRules, sitemapEntries } from "./site";

test("a Studio that needs sign-in tells crawlers to stay out", () => {
  assert.deepEqual(robotsRules(false, ""), {
    rules: [{ disallow: "/", userAgent: "*" }],
  });
});

test("an open Studio lists the browsing pages and keeps the rest out", () => {
  const r = robotsRules(true, "https://studio.example");
  assert.equal(r.sitemap, "https://studio.example/sitemap.xml");
  assert.deepEqual(r.rules[0].allow, ["/library", "/search"]);
  assert.ok(r.rules[0].disallow?.includes("/api/"));
});

test("the sitemap has one entry per public collection", () => {
  const entries = sitemapEntries("https://studio.example", [
    { id: "col 1", updated_at: "2026-12-01T00:00:00Z" },
    { id: "col_2" },
  ]);
  assert.deepEqual(
    entries.map((e) => e.url),
    [
      "https://studio.example/library",
      "https://studio.example/search",
      "https://studio.example/library/col%201",
      "https://studio.example/library/col_2",
    ]
  );
});
