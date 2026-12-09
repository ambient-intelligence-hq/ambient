import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { isLegalPage, legalLinksOn, operator } from "./legal";

const KEYS = [
  "STUDIO_ACCESS",
  "STUDIO_LEGAL_PAGES",
  "STUDIO_OPERATOR_NAME",
  "STUDIO_CONTACT_EMAIL",
];
const saved = Object.fromEntries(KEYS.map((k) => [k, process.env[k]]));
afterEach(() => {
  for (const k of KEYS) {
    if (saved[k] === undefined) {
      delete process.env[k];
    } else {
      process.env[k] = saved[k];
    }
  }
});

test("only the three pages are open to everyone", () => {
  for (const p of ["/terms", "/privacy", "/attributions"]) {
    assert.ok(isLegalPage(p), p);
  }
  for (const p of ["/", "/terms/x", "/settings", "/privacy.txt"]) {
    assert.ok(!isLegalPage(p), p);
  }
});

test("links show on a GitHub install, not a private one, unless overridden", () => {
  delete process.env.STUDIO_LEGAL_PAGES;
  process.env.STUDIO_ACCESS = "github";
  assert.equal(legalLinksOn(), true);
  process.env.STUDIO_ACCESS = "open";
  assert.equal(legalLinksOn(), false);
  process.env.STUDIO_LEGAL_PAGES = "1";
  assert.equal(legalLinksOn(), true);
  process.env.STUDIO_ACCESS = "github";
  process.env.STUDIO_LEGAL_PAGES = "0";
  assert.equal(legalLinksOn(), false);
});

test("the operator falls back to plain words and drops a bad address", () => {
  delete process.env.STUDIO_OPERATOR_NAME;
  process.env.STUDIO_CONTACT_EMAIL = "not an address";
  assert.deepEqual(operator(), {
    contact: null,
    name: "the operator of this site",
  });
  process.env.STUDIO_OPERATOR_NAME = "Example Labs";
  process.env.STUDIO_CONTACT_EMAIL = "abuse@example.org";
  assert.deepEqual(operator(), {
    contact: "abuse@example.org",
    name: "Example Labs",
  });
});
