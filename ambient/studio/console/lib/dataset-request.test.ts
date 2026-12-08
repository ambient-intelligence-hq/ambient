import assert from "node:assert/strict";
import { test } from "node:test";
import { parseDatasetRequest } from "./dataset-request";

test("a name is enough; text is trimmed", () => {
  assert.deepEqual(parseDatasetRequest({ name: "  Ego4D " }), {
    ok: true,
    value: { name: "Ego4D", reason: "", url: "" },
  });
});

test("refuses a missing name, a long field and a link that is not http(s)", () => {
  assert.equal(parseDatasetRequest({ name: " " }).ok, false);
  assert.equal(parseDatasetRequest(null).ok, false);
  assert.equal(parseDatasetRequest({ name: "x".repeat(121) }).ok, false);
  assert.equal(
    parseDatasetRequest({ name: "a", reason: "r".repeat(1001) }).ok,
    false
  );
  assert.equal(
    parseDatasetRequest({ name: "a", url: "javascript:alert(1)" }).ok,
    false
  );
  assert.equal(
    parseDatasetRequest({ name: "a", url: "https://example.org/data" }).ok,
    true
  );
});
