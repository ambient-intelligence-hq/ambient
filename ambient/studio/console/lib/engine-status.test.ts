import assert from "node:assert/strict";
import { test } from "node:test";
import {
  type EngineStatus,
  refusalRetryAfter,
  runRefusal,
} from "./engine-status";

const OK: EngineStatus = {
  cap_reached: false,
  cap_resets_at: null,
  daily_spend_cap_usd: 50,
  imports_allowed: true,
  pause_reason: null,
  paused: false,
  paused_at: null,
  runs_allowed: true,
  spend_today_usd: 1.25,
};
const NOW = new Date("2026-12-08T10:00:00Z");

test("no refusal while questions are allowed, or when the status is unknown", () => {
  assert.equal(runRefusal(OK, NOW), null);
  assert.equal(runRefusal(null, NOW), null);
});

test("a pause says so, with the admin's reason", () => {
  const paused = { ...OK, paused: true, runs_allowed: false };
  assert.deepEqual(runRefusal(paused, NOW), {
    kind: "paused",
    message:
      "Questions are paused on this server. Browsing and search still work.",
  });
  assert.match(
    runRefusal({ ...paused, pause_reason: "maintenance" }, NOW)?.message ?? "",
    /paused on this server \(maintenance\)\./
  );
  assert.equal(refusalRetryAfter(paused, NOW), null);
});

test("the daily cap says when questions start again", () => {
  const capped = {
    ...OK,
    cap_reached: true,
    cap_resets_at: "2026-12-09T00:00:00Z",
    runs_allowed: false,
  };
  const refusal = runRefusal(capped, NOW);
  assert.equal(refusal?.kind, "cap");
  assert.match(refusal?.message ?? "", /start again in 14 hours\./);
  assert.equal(refusalRetryAfter(capped, NOW), 14 * 3600);
});

test("a pause wins over the cap", () => {
  const both = {
    ...OK,
    cap_reached: true,
    cap_resets_at: "2026-12-09T00:00:00Z",
    paused: true,
    runs_allowed: false,
  };
  assert.equal(runRefusal(both, NOW)?.kind, "paused");
});
