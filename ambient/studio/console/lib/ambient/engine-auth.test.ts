import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { afterEach, beforeEach, describe, it } from "node:test";
import { engineAuthHeaders, engineScopeFor, memberKey, memberKeyConfigError } from "./engine-auth";

const SECRET = "test-member-secret-0123456789abcdef0123456789";
const saved: Record<string, string | undefined> = {};
const KEYS = ["ENGINE_API_KEY", "ENGINE_API_KEY_READ", "MEMBER_KEY_SECRET"];

function env(values: Record<string, string | undefined>) {
  for (const [k, v] of Object.entries(values)) {
    if (v === undefined) {
      delete process.env[k];
    } else {
      process.env[k] = v;
    }
  }
}

describe("engine keys for a caller", () => {
  beforeEach(() => {
    for (const k of KEYS) {
      saved[k] = process.env[k];
    }
    env({ ENGINE_API_KEY: "full-key", ENGINE_API_KEY_READ: "read-key", MEMBER_KEY_SECRET: SECRET });
  });
  afterEach(() => env(saved));

  it("gives a member their own key, the engine's HMAC of their id", () => {
    const headers = engineAuthHeaders({ member: "7a380702-3b22-4a81-9841-9e10731d977d" });
    const expected = createHmac("sha256", SECRET).update("7a380702-3b22-4a81-9841-9e10731d977d").digest("hex");
    assert.deepEqual(headers, {
      "x-api-key": expected,
      "x-ambient-owner": "7a380702-3b22-4a81-9841-9e10731d977d",
    });
    assert.notEqual(memberKey("a"), memberKey("b"));
  });

  it("never puts the full key on a member's or a visitor's call", () => {
    for (const scope of [{ member: "user-1" }, "public" as const]) {
      assert.notEqual(engineAuthHeaders(scope)["x-api-key"], "full-key");
    }
    assert.deepEqual(engineAuthHeaders(undefined), { "x-api-key": "full-key" });
    assert.deepEqual(engineAuthHeaders("public"), { "x-api-key": "read-key" });
  });

  it("refuses an id the engine would refuse instead of widening the key", () => {
    assert.throws(() => engineAuthHeaders({ member: "has space" }));
    assert.throws(() => engineAuthHeaders({ member: "" }));
  });

  it("falls back to the public scope while member keys are off", () => {
    env({ MEMBER_KEY_SECRET: undefined });
    assert.deepEqual(engineAuthHeaders({ member: "user-1" }), { "x-api-key": "read-key" });
    env({ ENGINE_API_KEY_READ: undefined });
    assert.deepEqual(engineAuthHeaders({ member: "user-1" }), {
      "x-api-key": "full-key",
      "x-ambient-scope": "public",
    });
    assert.throws(() => memberKey("user-1"));
  });

  it("checks the secret at start", () => {
    assert.equal(memberKeyConfigError(), null);
    env({ MEMBER_KEY_SECRET: "short" });
    assert.match(memberKeyConfigError() ?? "", /at least 32/);
    env({ MEMBER_KEY_SECRET: "full-key".repeat(5), ENGINE_API_KEY: "full-key".repeat(5) });
    assert.match(memberKeyConfigError() ?? "", /must differ/);
  });
});

describe("who the signed-in user is to the engine", () => {
  it("is an admin, a member, or no one in particular", () => {
    assert.equal(engineScopeFor({ id: "a1", role: "admin", type: "regular" }), undefined);
    assert.deepEqual(engineScopeFor({ id: "u1", role: "member", type: "regular" }), { member: "u1" });
    assert.equal(engineScopeFor({ id: "g1", role: "member", type: "guest" }), "public");
    assert.equal(engineScopeFor({ role: "member" }), "public");
  });
});
