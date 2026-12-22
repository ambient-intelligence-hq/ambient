import assert from "node:assert/strict";
import { test } from "node:test";
import {
  isMetadataFile,
  metadataFor,
  parseMetadata,
} from "./upload-metadata";

test("JSON Lines: each line names its video; nested values are left out", () => {
  const sheet = parseMetadata(
    "metadata.jsonl",
    [
      '{"file": "ego_a.mp4", "factory_id": "factory_001", "worker_id": "worker_002", "window_s": 180.0, "seconds": {"encode": 3}}',
      "",
      '{"file": "clips/ego_b.mp4", "factory_id": "factory_004", "reviewed": false}',
      "not json",
    ].join("\n")
  );
  assert.deepEqual(metadataFor(sheet, "ego_a.mp4"), {
    factory_id: "factory_001",
    window_s: 180,
    worker_id: "worker_002",
  });
  assert.deepEqual(metadataFor(sheet, "ego_b.mp4"), {
    factory_id: "factory_004",
    reviewed: false,
  });
  assert.deepEqual(sheet.fields, [
    "factory_id",
    "worker_id",
    "window_s",
    "reviewed",
  ]);
  assert.deepEqual(sheet.problems, ["line 4: not valid JSON"]);
});

test("CSV: a header row, quoted cells, numbers and booleans kept as such", () => {
  const sheet = parseMetadata(
    "videos.csv",
    'filename,site,shift,note,ok\r\n"a.mp4","Plant 1, east",2,"said ""hi""",true\nb.mov,Plant 2,3,,FALSE\n'
  );
  assert.deepEqual(metadataFor(sheet, "a.mp4"), {
    note: 'said "hi"',
    ok: true,
    shift: 2,
    site: "Plant 1, east",
  });
  assert.deepEqual(metadataFor(sheet, "b.mov"), {
    ok: false,
    shift: 3,
    site: "Plant 2",
  });
});

test("JSON: an array, or an object keyed by file name", () => {
  const arr = parseMetadata("m.json", '[{"name": "x.mp4", "lab": "A"}]');
  assert.deepEqual(metadataFor(arr, "x.mp4"), { lab: "A" });
  const obj = parseMetadata("m.json", '{"y.mp4": {"lab": "B"}}');
  assert.deepEqual(metadataFor(obj, "y.mp4"), { lab: "B" });
});

test("a video matches by name, or by name without its extension", () => {
  const sheet = parseMetadata("m.jsonl", '{"file": "Clip_01.MOV", "lab": "A"}');
  assert.deepEqual(metadataFor(sheet, "clip_01.mp4"), { lab: "A" });
  assert.equal(metadataFor(sheet, "clip_02.mp4"), null);
  assert.equal(metadataFor(null, "clip_01.mp4"), null);
});

test("records with no file column are reported, not guessed", () => {
  const sheet = parseMetadata("m.jsonl", '{"lab": "A"}');
  assert.equal(sheet.byFile.size, 0);
  assert.match(sheet.problems[0], /no file or filename column/);
});

test("which picked files are metadata", () => {
  for (const n of ["metadata.jsonl", "a.ndjson", "b.JSON", "c.csv"]) {
    assert.ok(isMetadataFile(n), n);
  }
  assert.ok(!isMetadataFile("clip.mp4"));
});
