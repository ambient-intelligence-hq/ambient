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

test("a CSV saved by Excel, with a byte-order mark, still finds its file column", () => {
  const sheet = parseMetadata("excel.csv", "﻿filename,site\r\na.mp4,Plant 1\r\n");
  assert.deepEqual(sheet.problems, []);
  assert.deepEqual(metadataFor(sheet, "a.mp4"), { site: "Plant 1" });
  const lines = parseMetadata("m.jsonl", '﻿{"file": "b.mp4", "lab": "B"}');
  assert.deepEqual(metadataFor(lines, "b.mp4"), { lab: "B" });
});

test("CSV IDs written with leading zeros stay as written", () => {
  const sheet = parseMetadata(
    "ids.csv",
    "file,worker,episode,zero,half,neg\na.mp4,001,0042,0,0.5,-01\n"
  );
  assert.deepEqual(metadataFor(sheet, "a.mp4"), {
    episode: "0042",
    half: 0.5,
    neg: "-01",
    worker: "001",
    zero: 0,
  });
});

test("two files with one name in different folders: neither record is used", () => {
  const sheet = parseMetadata(
    "m.jsonl",
    [
      '{"file": "taskA/episode_1.mp4", "task": "A"}',
      '{"file": "taskB/episode_1.mp4", "task": "B"}',
      '{"file": "taskC/episode_1.mp4", "task": "C"}',
      '{"file": "copy/episode_2.mp4", "task": "D"}',
      '{"file": "episode_2.mp4", "task": "D"}',
    ].join("\n")
  );
  assert.equal(metadataFor(sheet, "episode_1.mp4"), null);
  assert.deepEqual(sheet.problems, [
    "taskA/episode_1.mp4 and taskB/episode_1.mp4 are both named episode_1.mp4, with different fields: neither is used",
  ]);
  // The same fields under two names is no conflict.
  assert.deepEqual(metadataFor(sheet, "episode_2.mp4"), { task: "D" });
  assert.deepEqual(sheet.fields, ["task"]);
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
